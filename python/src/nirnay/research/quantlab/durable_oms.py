"""SQLite-backed event-sourced OMS store with a transactional outbox.

This module is the durable single-node reference implementation. It improves
on a JSONL journal by committing order acceptance, event history and outbox
commands in one SQLite transaction. It is not a distributed consensus system.
Live dispatch is fail-closed; the dispatcher is intended for deterministic
paper adapters and conformance testing until operational certification exists.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import sqlite3
import stat
import time
import uuid
from collections.abc import Mapping
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from decimal import Decimal
from pathlib import Path
from types import MappingProxyType
from typing import Any, Protocol

from ...contracts.canonical_json import strict_json_loads
from .market import canonical_bytes
from .oms import BrokerOrderIntent, IdempotencyConflict, OmsError
from .oms_projection import compare_projection, rebuild_projection
from .oms_schema import CURRENT_SCHEMA_VERSION, migrate_oms_schema


def _freeze_snapshot(value: Any) -> Any:
    if isinstance(value, Mapping):
        return MappingProxyType(
            {key: _freeze_snapshot(child) for key, child in value.items()}
        )
    if isinstance(value, list):
        return tuple(_freeze_snapshot(child) for child in value)
    return value


def _thaw_snapshot(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {key: _thaw_snapshot(child) for key, child in value.items()}
    if isinstance(value, tuple):
        return [_thaw_snapshot(child) for child in value]
    return value


class OutboxError(OmsError):
    pass


@dataclass(frozen=True, slots=True)
class OutboxCommand:
    outbox_id: str
    client_order_id: str
    broker: str
    command_type: str
    payload: Mapping[str, Any]
    state: str
    attempts: int
    lease_owner: str | None
    lease_until_ns: int | None
    dispatch_context: Mapping[str, Any] | None = None


@dataclass(frozen=True, slots=True)
class DurableOrder:
    client_order_id: str
    broker: str
    status: str
    broker_order_id: str | None
    quantity: int
    filled_quantity: int
    average_fill_price: str | None
    intent: Mapping[str, Any]


class DurableOMSStore:
    """SQLite WAL store with FULL synchronous durability and tamper-evident events."""

    def __init__(self, path: str | Path) -> None:
        if os.name != "posix":
            raise OmsError("the authoritative OMS store requires POSIX filesystem semantics")
        requested = Path(os.path.abspath(os.fspath(path)))
        if requested.name in {"", ".", ".."}:
            raise OmsError("OMS database filename is required")
        requested.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.path = requested
        self._closed = False
        flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
        self._dir_fd = os.open(requested.parent, flags)
        try:
            directory = os.fstat(self._dir_fd)
            if (
                not stat.S_ISDIR(directory.st_mode)
                or directory.st_uid != os.getuid()
                or directory.st_mode & 0o077
            ):
                raise OmsError("OMS state directory must be owned by the caller and mode 0700")
            self._lock_fd = self._secure_file(".writer.lock", create=True)[0]
            try:
                fcntl.flock(self._lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise OmsError("OMS state already has an active single-writer owner") from exc
            descriptor, identity = self._secure_file(requested.name, create=True)
            os.close(descriptor)
            self._database_identity = identity
            self._sqlite_path = (
                Path(f"/proc/self/fd/{self._dir_fd}/{requested.name}")
                if os.uname().sysname == "Linux"
                else self.path
            )
            self._migration_report = self._initialize()
        except Exception:
            self.close()
            raise

    def _secure_file(self, name: str, *, create: bool) -> tuple[int, tuple[int, int]]:
        flags = os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
        if create:
            flags |= os.O_CREAT
        descriptor = os.open(name, flags, 0o600, dir_fd=self._dir_fd)
        try:
            info = os.fstat(descriptor)
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_uid != os.getuid()
                or info.st_nlink != 1
            ):
                raise OmsError("OMS state files must be singly linked regular files owned by the caller")
            os.fchmod(descriptor, 0o600)
            return descriptor, (info.st_dev, info.st_ino)
        except Exception:
            os.close(descriptor)
            raise

    def _validate_database(self) -> None:
        descriptor, identity = self._secure_file(self.path.name, create=False)
        os.close(descriptor)
        if identity != self._database_identity:
            raise OmsError("OMS database file identity changed after the trusted open")
        for suffix in ("-wal", "-shm"):
            try:
                sidecar, _ = self._secure_file(self.path.name + suffix, create=False)
            except FileNotFoundError:
                continue
            os.close(sidecar)

    def close(self) -> None:
        if getattr(self, "_closed", True):
            return
        self._closed = True
        for name in ("_lock_fd", "_dir_fd"):
            descriptor = getattr(self, name, None)
            if descriptor is not None:
                try:
                    if name == "_lock_fd":
                        fcntl.flock(descriptor, fcntl.LOCK_UN)
                    os.close(descriptor)
                except OSError:
                    pass
                setattr(self, name, None)

    def __enter__(self) -> DurableOMSStore:
        return self

    def __exit__(self, *_: Any) -> None:
        self.close()

    def __del__(self) -> None:
        self.close()

    @property
    def migration_report(self) -> dict[str, Any]:
        return dict(self._migration_report)

    def _connect(self) -> sqlite3.Connection:
        if self._closed:
            raise OmsError("OMS store is closed")
        self._validate_database()
        db: sqlite3.Connection | None = None
        try:
            db = sqlite3.connect(self._sqlite_path, timeout=15.0, isolation_level=None)
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA foreign_keys=ON")
            db.execute("PRAGMA busy_timeout=15000")
            db.execute("PRAGMA synchronous=FULL")
            db.execute("PRAGMA trusted_schema=OFF")
            db.execute("PRAGMA secure_delete=ON")
            db.execute("PRAGMA wal_autocheckpoint=1000")
            self._validate_database()
            return db
        except Exception:
            if db is not None:
                db.close()
            raise

    @contextmanager
    def _db(self) -> Any:
        db = self._connect()
        try:
            yield db
        finally:
            db.close()

    def _backup_before_migration(self, target_version: int) -> str:
        self._validate_database()
        name = (
            f"{self.path.name}.pre-v{target_version}-"
            f"{time.time_ns()}-{uuid.uuid4()}.backup"
        )
        flags = os.O_RDWR | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
        descriptor = os.open(name, flags, 0o600, dir_fd=self._dir_fd)
        info = os.fstat(descriptor)
        identity = (info.st_dev, info.st_ino)
        os.close(descriptor)
        backup_path = (
            Path(f"/proc/self/fd/{self._dir_fd}/{name}")
            if os.uname().sysname == "Linux"
            else self.path.parent / name
        )
        source = self._connect()
        destination = sqlite3.connect(backup_path)
        try:
            source.backup(destination)
            result = destination.execute("PRAGMA integrity_check").fetchone()[0]
            if result != "ok":
                raise OmsError("pre-migration backup integrity check failed")
        finally:
            destination.close()
            source.close()
        descriptor, actual = self._secure_file(name, create=False)
        if actual != identity:
            os.close(descriptor)
            raise OmsError("backup file identity changed")
        os.fsync(descriptor)
        os.close(descriptor)
        os.fsync(self._dir_fd)
        return str(self.path.parent / name)

    def _initialize(self) -> dict[str, Any]:
        with self._db() as db:
            report = migrate_oms_schema(
                db,
                clock_ns=time.time_ns,
                backup=self._backup_before_migration,
            )
        if report["schema_version"] != CURRENT_SCHEMA_VERSION:
            raise OmsError("OMS migration did not reach the required schema")
        report["projection"] = self.verify_recovery_projection()
        return report

    @staticmethod
    def _intent_dict(intent: BrokerOrderIntent) -> dict[str, Any]:
        intent.validate()
        raw = asdict(intent)
        raw["limit_price"] = None if intent.limit_price is None else format(intent.limit_price, "f")
        return raw

    @staticmethod
    def _event(
        db: sqlite3.Connection,
        event_type: str,
        entity_id: str,
        payload: dict[str, Any],
        timestamp_ns: int,
    ) -> dict[str, Any]:
        if type(timestamp_ns) is not int or timestamp_ns <= 0:
            raise ValueError("event timestamp must be positive integer UTC nanoseconds")
        previous = db.execute(
            "SELECT record_hash FROM oms_events ORDER BY sequence DESC LIMIT 1"
        ).fetchone()
        previous_hash = previous[0] if previous else "0" * 64
        body = {
            "event_id": str(uuid.uuid4()),
            "event_type": event_type,
            "entity_id": entity_id,
            "timestamp_ns": timestamp_ns,
            "payload": payload,
            "previous_hash": previous_hash,
        }
        digest = hashlib.sha256(canonical_bytes(body)).hexdigest()
        db.execute(
            "INSERT INTO oms_events(event_id,event_type,entity_id,timestamp_ns,payload_json,previous_hash,record_hash) "
            "VALUES(?,?,?,?,?,?,?)",
            (
                body["event_id"],
                event_type,
                entity_id,
                timestamp_ns,
                json.dumps(payload, sort_keys=True, separators=(",", ":"), allow_nan=False),
                previous_hash,
                digest,
            ),
        )
        return {**body, "record_hash": digest}

    def accept_intent(self, intent: BrokerOrderIntent, *, broker: str, now_ns: int) -> DurableOrder:
        raw = self._intent_dict(intent)
        if not isinstance(broker, str) or not broker.strip():
            raise ValueError("broker identity is required")
        encoded = json.dumps(raw, sort_keys=True, separators=(",", ":"), allow_nan=False)
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                existing = db.execute(
                    "SELECT * FROM oms_orders WHERE client_order_id=?", (intent.client_order_id,)
                ).fetchone()
                if existing:
                    if existing["broker"] != broker or existing["intent_json"] != encoded:
                        raise IdempotencyConflict(
                            "client_order_id reused with a different order contract"
                        )
                    db.commit()
                    return self._row_order(existing)
                self._event(
                    db,
                    "INTENT_ACCEPTED",
                    intent.client_order_id,
                    {"broker": broker, "intent": raw},
                    now_ns,
                )
                db.execute(
                    "INSERT INTO oms_orders(client_order_id,broker,status,intent_json,quantity,updated_at_ns) "
                    "VALUES(?,?,?,?,?,?)",
                    (
                        intent.client_order_id,
                        broker,
                        "PENDING_NEW",
                        encoded,
                        intent.quantity,
                        now_ns,
                    ),
                )
                outbox_id = str(uuid.uuid4())
                db.execute(
                    "INSERT INTO oms_outbox(outbox_id,client_order_id,broker,command_type,payload_json,state,created_at_ns) "
                    "VALUES(?,?,?,?,?,'PENDING',?)",
                    (outbox_id, intent.client_order_id, broker, "SUBMIT", encoded, now_ns),
                )
                self._event(
                    db,
                    "OUTBOX_CREATED",
                    intent.client_order_id,
                    {"outbox_id": outbox_id, "command_type": "SUBMIT"},
                    now_ns,
                )
                row = db.execute(
                    "SELECT * FROM oms_orders WHERE client_order_id=?", (intent.client_order_id,)
                ).fetchone()
                db.commit()
                return self._row_order(row)
            except Exception:
                db.rollback()
                raise

    def claim_next(
        self, *, worker_id: str, now_ns: int, lease_ns: int = 5_000_000_000
    ) -> OutboxCommand | None:
        if (
            not worker_id
            or type(now_ns) is not int
            or now_ns <= 0
            or type(lease_ns) is not int
            or lease_ns <= 0
        ):
            raise ValueError("worker_id, positive now_ns and lease_ns are required")
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                # Expired CLAIMED commands were not yet marked dispatching, so
                # reclaiming them cannot duplicate an external side effect.
                db.execute(
                    "UPDATE oms_outbox SET state='PENDING',lease_owner=NULL,lease_until_ns=NULL "
                    "WHERE state='CLAIMED' AND lease_until_ns<=?",
                    (now_ns,),
                )
                # DISPATCHING means a side effect may have escaped. It is never
                # automatically requeued; expiry converts it to UNKNOWN below.
                expired = db.execute(
                    "SELECT outbox_id,client_order_id,command_type FROM oms_outbox "
                    "WHERE state='DISPATCHING' AND lease_until_ns<=?",
                    (now_ns,),
                ).fetchall()
                for row in expired:
                    db.execute(
                        "UPDATE oms_outbox SET state='UNKNOWN',lease_owner=NULL,lease_until_ns=NULL WHERE outbox_id=?",
                        (row["outbox_id"],),
                    )
                    current = db.execute(
                        "SELECT status FROM oms_orders WHERE client_order_id=?",
                        (row["client_order_id"],),
                    ).fetchone()
                    # A late cancel timeout must not erase a terminal fill/cancel
                    # already established by an authoritative broker update.
                    if current and current["status"] not in {
                        "FILLED",
                        "CANCELLED",
                        "REJECTED",
                        "EXPIRED",
                    }:
                        db.execute(
                            "UPDATE oms_orders SET status='UNKNOWN',updated_at_ns=? WHERE client_order_id=?",
                            (now_ns, row["client_order_id"]),
                        )
                    event_type = (
                        "SUBMISSION_OUTCOME_UNKNOWN"
                        if row["command_type"] == "SUBMIT"
                        else "CANCEL_OUTCOME_UNKNOWN"
                    )
                    self._event(
                        db,
                        event_type,
                        row["client_order_id"],
                        {
                            "outbox_id": row["outbox_id"],
                            "command_type": row["command_type"],
                            "reason": "dispatcher lease expired after dispatch began",
                        },
                        now_ns,
                    )
                row = db.execute(
                    "SELECT * FROM oms_outbox WHERE state='PENDING' ORDER BY created_at_ns,outbox_id LIMIT 1"
                ).fetchone()
                if not row:
                    db.commit()
                    return None
                until = now_ns + lease_ns
                db.execute(
                    "UPDATE oms_outbox SET state='CLAIMED',attempts=attempts+1,lease_owner=?,lease_until_ns=? WHERE outbox_id=?",
                    (worker_id, until, row["outbox_id"]),
                )
                self._event(
                    db,
                    "OUTBOX_CLAIMED",
                    row["client_order_id"],
                    {
                        "outbox_id": row["outbox_id"],
                        "worker_id": worker_id,
                        "lease_until_ns": until,
                    },
                    now_ns,
                )
                current = db.execute(
                    "SELECT * FROM oms_outbox WHERE outbox_id=?", (row["outbox_id"],)
                ).fetchone()
                db.commit()
                return self._row_outbox(current)
            except Exception:
                db.rollback()
                raise

    def request_cancel(self, client_order_id: str, *, now_ns: int) -> OutboxCommand:
        """Durably enqueue one cancel request; cancellation is not complete until broker confirmation."""
        if not isinstance(client_order_id, str) or not client_order_id.strip():
            raise ValueError("client_order_id is required")
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                row = db.execute(
                    "SELECT * FROM oms_orders WHERE client_order_id=?", (client_order_id,)
                ).fetchone()
                if not row:
                    raise OutboxError("cannot cancel an unknown local order")
                if row["status"] == "UNKNOWN":
                    raise OutboxError(
                        "unknown order/cancel outcome must be reconciled before another cancel request"
                    )
                if (
                    row["status"] not in {"WORKING", "PARTIALLY_FILLED"}
                    or not row["broker_order_id"]
                ):
                    raise OutboxError("only a broker-acknowledged working order can be cancelled")
                existing = db.execute(
                    "SELECT * FROM oms_outbox WHERE client_order_id=? AND command_type='CANCEL'",
                    (client_order_id,),
                ).fetchone()
                if existing:
                    if existing["state"] == "UNKNOWN":
                        raise OutboxError(
                            "unknown cancel outcome must be reconciled before another cancel request"
                        )
                    if existing["state"] == "REJECTED":
                        # A definitive broker rejection establishes that the prior
                        # cancel command did not take effect. A new explicit caller
                        # request may reuse the unique per-order cancel slot. The
                        # attempt counter remains cumulative across claims.
                        payload = {
                            "client_order_id": client_order_id,
                            "broker_order_id": row["broker_order_id"],
                        }
                        db.execute(
                            "UPDATE oms_outbox SET payload_json=?,state='PENDING',"
                            "lease_owner=NULL,lease_until_ns=NULL,dispatch_attempt=NULL,"
                            "dispatch_worker_id=NULL,dispatch_context_json=NULL,created_at_ns=? WHERE outbox_id=?",
                            (
                                json.dumps(payload, sort_keys=True, separators=(",", ":")),
                                now_ns,
                                existing["outbox_id"],
                            ),
                        )
                        db.execute(
                            "UPDATE oms_orders SET status='CANCEL_PENDING',updated_at_ns=? WHERE client_order_id=?",
                            (now_ns, client_order_id),
                        )
                        self._event(
                            db,
                            "CANCEL_RETRY_REQUESTED",
                            client_order_id,
                            {"outbox_id": existing["outbox_id"], "prior_state": "REJECTED"},
                            now_ns,
                        )
                        refreshed = db.execute(
                            "SELECT * FROM oms_outbox WHERE outbox_id=?", (existing["outbox_id"],)
                        ).fetchone()
                        db.commit()
                        return self._row_outbox(refreshed)
                    return self._row_outbox(existing)
                outbox_id = str(uuid.uuid4())
                payload = {
                    "client_order_id": client_order_id,
                    "broker_order_id": row["broker_order_id"],
                }
                db.execute(
                    "INSERT INTO oms_outbox(outbox_id,client_order_id,broker,command_type,payload_json,state,created_at_ns) "
                    "VALUES(?,?,?,'CANCEL',?,'PENDING',?)",
                    (
                        outbox_id,
                        client_order_id,
                        row["broker"],
                        json.dumps(payload, sort_keys=True, separators=(",", ":")),
                        now_ns,
                    ),
                )
                db.execute(
                    "UPDATE oms_orders SET status='CANCEL_PENDING',updated_at_ns=? WHERE client_order_id=?",
                    (now_ns, client_order_id),
                )
                self._event(
                    db,
                    "CANCEL_REQUESTED",
                    client_order_id,
                    {"outbox_id": outbox_id, **payload},
                    now_ns,
                )
                result = db.execute(
                    "SELECT * FROM oms_outbox WHERE outbox_id=?", (outbox_id,)
                ).fetchone()
                db.commit()
                return self._row_outbox(result)
            except Exception:
                db.rollback()
                raise

    def acknowledge_cancel_request(
        self,
        outbox_id: str,
        *,
        now_ns: int,
        attempt: int | None = None,
        worker_id: str | None = None,
    ) -> None:
        """Record broker acceptance of a cancel request, not terminal cancellation."""
        if attempt is not None and (type(attempt) is not int or attempt <= 0):
            raise ValueError("attempt must be a positive integer")
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                row = db.execute(
                    "SELECT * FROM oms_outbox WHERE outbox_id=?", (outbox_id,)
                ).fetchone()
                if not row or row["command_type"] != "CANCEL":
                    raise OutboxError("only a cancel request can be acknowledged")
                self._validate_dispatch_identity(row, attempt=attempt, worker_id=worker_id)
                if row["state"] == "ACKNOWLEDGED":
                    db.commit()
                    return
                if row["state"] != "DISPATCHING":
                    raise OutboxError("only a dispatching cancel request can be acknowledged")
                self._event(
                    db,
                    "CANCEL_REQUEST_ACKNOWLEDGED",
                    row["client_order_id"],
                    {
                        "outbox_id": outbox_id,
                        "attempt": row["dispatch_attempt"],
                        "worker_id": row["dispatch_worker_id"],
                    },
                    now_ns,
                )
                db.execute(
                    "UPDATE oms_outbox SET state='ACKNOWLEDGED',lease_owner=NULL,lease_until_ns=NULL WHERE outbox_id=?",
                    (outbox_id,),
                )
                # Keep OMS status CANCEL_PENDING until an order update confirms
                # CANCELLED or a race confirms a fill/working state.
                db.execute(
                    "UPDATE oms_orders SET updated_at_ns=? WHERE client_order_id=?",
                    (now_ns, row["client_order_id"]),
                )
                db.commit()
            except Exception:
                db.rollback()
                raise

    def mark_dispatch_started(
        self,
        outbox_id: str,
        *,
        worker_id: str,
        now_ns: int,
        dispatch_lease_ns: int = 15_000_000_000,
        dispatch_context: Mapping[str, Any] | None = None,
    ) -> OutboxCommand:
        if type(dispatch_lease_ns) is not int or dispatch_lease_ns <= 0:
            raise ValueError("dispatch_lease_ns must be positive")
        context_json = None
        if dispatch_context is not None:
            if not isinstance(dispatch_context, Mapping):
                raise ValueError("dispatch_context must be an object")
            context_json = json.dumps(
                _thaw_snapshot(dispatch_context),
                sort_keys=True,
                separators=(",", ":"),
                allow_nan=False,
            )
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                row = db.execute(
                    "SELECT * FROM oms_outbox WHERE outbox_id=?", (outbox_id,)
                ).fetchone()
                if (
                    not row
                    or row["state"] != "CLAIMED"
                    or row["lease_owner"] != worker_id
                    or row["lease_until_ns"] <= now_ns
                ):
                    raise OutboxError("outbox lease is absent, expired or owned by another worker")
                new_until = now_ns + dispatch_lease_ns
                db.execute(
                    "UPDATE oms_outbox SET state='DISPATCHING',lease_until_ns=?,"
                    "dispatch_attempt=?,dispatch_worker_id=?,dispatch_context_json=? WHERE outbox_id=?",
                    (new_until, row["attempts"], worker_id, context_json, outbox_id),
                )
                self._event(
                    db,
                    "SUBMISSION_ATTEMPT_STARTED",
                    row["client_order_id"],
                    {
                        "outbox_id": outbox_id,
                        "worker_id": worker_id,
                        "attempt": row["attempts"],
                        "lease_until_ns": new_until,
                        "command_type": row["command_type"],
                        "dispatch_context_sha256": (
                            None
                            if context_json is None
                            else hashlib.sha256(context_json.encode("utf-8")).hexdigest()
                        ),
                    },
                    now_ns,
                )
                current = db.execute(
                    "SELECT * FROM oms_outbox WHERE outbox_id=?", (outbox_id,)
                ).fetchone()
                db.commit()
                return self._row_outbox(current)
            except Exception:
                db.rollback()
                raise

    def acknowledge_submission(
        self,
        outbox_id: str,
        broker_order_id: str,
        *,
        now_ns: int,
        attempt: int | None = None,
        worker_id: str | None = None,
    ) -> DurableOrder:
        """Bind a broker return without repeating submit, including after a crash.

        A late acknowledgement for an UNKNOWN command must identify the dispatch
        attempt that produced it. The attempt and worker are durably recorded at
        dispatch start, so a stale worker cannot acknowledge a later attempt.
        """
        if not isinstance(broker_order_id, str) or not broker_order_id:
            raise ValueError("broker_order_id is required")
        if attempt is not None and (type(attempt) is not int or attempt <= 0):
            raise ValueError("attempt must be a positive integer")
        if worker_id is not None and (not isinstance(worker_id, str) or not worker_id):
            raise ValueError("worker_id must be a non-empty string")
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                row = db.execute(
                    "SELECT * FROM oms_outbox WHERE outbox_id=?", (outbox_id,)
                ).fetchone()
                if not row or row["command_type"] != "SUBMIT":
                    raise OutboxError("only a SUBMIT command can be acknowledged as a submission")
                self._validate_dispatch_identity(row, attempt=attempt, worker_id=worker_id)
                order = db.execute(
                    "SELECT * FROM oms_orders WHERE client_order_id=?", (row["client_order_id"],)
                ).fetchone()
                if row["state"] == "ACKNOWLEDGED":
                    if order["broker_order_id"] != broker_order_id:
                        raise IdempotencyConflict(
                            "submission acknowledgement changes the bound broker order id"
                        )
                    db.commit()
                    return self._row_order(order)
                if row["state"] == "UNKNOWN" and attempt is None:
                    raise OutboxError("late submission acknowledgement requires its attempt identity")
                if row["state"] not in {"DISPATCHING", "UNKNOWN"}:
                    raise OutboxError(
                        "only a dispatching or unknown SUBMIT command can be acknowledged"
                    )
                result = self._commit_submission_binding(
                    db,
                    row,
                    order,
                    broker_order_id,
                    now_ns=now_ns,
                    event_type="SUBMISSION_ACKNOWLEDGED",
                )
                db.commit()
                return result
            except sqlite3.IntegrityError as exc:
                db.rollback()
                raise IdempotencyConflict(
                    "broker order id is already bound to another local order"
                ) from exc
            except Exception:
                db.rollback()
                raise

    def reconcile_submission(
        self,
        outbox_id: str,
        broker_order_id: str,
        *,
        now_ns: int,
        evidence_id: str | None = None,
    ) -> DurableOrder:
        """Close an UNKNOWN submit from an authoritative broker query, never a retry."""
        if not isinstance(broker_order_id, str) or not broker_order_id:
            raise ValueError("broker_order_id is required")
        if evidence_id is not None and (not isinstance(evidence_id, str) or not evidence_id):
            raise ValueError("evidence_id must be a non-empty string when supplied")
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                row = db.execute(
                    "SELECT * FROM oms_outbox WHERE outbox_id=?", (outbox_id,)
                ).fetchone()
                if not row or row["command_type"] != "SUBMIT" or row["state"] not in {
                    "UNKNOWN",
                    "ACKNOWLEDGED",
                }:
                    raise OutboxError("only an UNKNOWN SUBMIT command can be reconciled")
                order = db.execute(
                    "SELECT * FROM oms_orders WHERE client_order_id=?", (row["client_order_id"],)
                ).fetchone()
                if row["state"] == "ACKNOWLEDGED":
                    if order["broker_order_id"] != broker_order_id:
                        raise IdempotencyConflict(
                            "submission reconciliation changes the bound broker order id"
                        )
                    db.commit()
                    return self._row_order(order)
                result = self._commit_submission_binding(
                    db,
                    row,
                    order,
                    broker_order_id,
                    now_ns=now_ns,
                    event_type="SUBMISSION_RECONCILED",
                    evidence_id=evidence_id,
                )
                db.commit()
                return result
            except sqlite3.IntegrityError as exc:
                db.rollback()
                raise IdempotencyConflict(
                    "broker order id is already bound to another local order"
                ) from exc
            except Exception:
                db.rollback()
                raise

    @staticmethod
    def _validate_dispatch_identity(
        row: sqlite3.Row, *, attempt: int | None, worker_id: str | None
    ) -> None:
        if attempt is not None and row["dispatch_attempt"] != attempt:
            raise OutboxError("command attempt identity does not match the dispatch record")
        if worker_id is not None and row["dispatch_worker_id"] != worker_id:
            raise OutboxError("command worker identity does not match the dispatch record")

    def _commit_submission_binding(
        self,
        db: sqlite3.Connection,
        row: sqlite3.Row,
        order: sqlite3.Row,
        broker_order_id: str,
        *,
        now_ns: int,
        event_type: str,
        evidence_id: str | None = None,
    ) -> DurableOrder:
        if order["broker_order_id"] not in {None, broker_order_id}:
            raise IdempotencyConflict("local order is already bound to another broker order id")
        status = order["status"]
        if order["filled_quantity"] >= order["quantity"]:
            status = "FILLED"
        elif status in {"PENDING_NEW", "UNKNOWN"}:
            status = "WORKING"
        payload = {
            "outbox_id": row["outbox_id"],
            "broker_order_id": broker_order_id,
            "attempt": row["dispatch_attempt"],
            "worker_id": row["dispatch_worker_id"],
            "evidence_id": evidence_id,
        }
        self._event(db, event_type, row["client_order_id"], payload, now_ns)
        db.execute(
            "UPDATE oms_orders SET status=?,broker_order_id=?,updated_at_ns=? WHERE client_order_id=?",
            (status, broker_order_id, now_ns, row["client_order_id"]),
        )
        db.execute(
            "UPDATE oms_outbox SET state='ACKNOWLEDGED',lease_owner=NULL,lease_until_ns=NULL WHERE outbox_id=?",
            (row["outbox_id"],),
        )
        result = db.execute(
            "SELECT * FROM oms_orders WHERE client_order_id=?", (row["client_order_id"],)
        ).fetchone()
        return self._row_order(result)

    def reconcile_cancel(
        self,
        outbox_id: str,
        *,
        broker_status: str,
        now_ns: int,
        broker_order_id: str | None = None,
        evidence_id: str | None = None,
    ) -> DurableOrder:
        """Close an UNKNOWN cancel after an authoritative order update.

        The broker event must be applied first. WORKING/PARTIALLY_FILLED evidence
        resolves the old command as ineffective and makes it eligible for a new,
        explicit cancel request; terminal evidence closes it without a retry.
        """
        retryable = {"WORKING", "PARTIALLY_FILLED"}
        closed = {"CANCEL_PENDING", "FILLED", "CANCELLED", "EXPIRED"}
        if broker_status not in retryable | closed:
            raise ValueError("broker_status must be an authoritative non-unknown order state")
        if broker_order_id is not None and (
            not isinstance(broker_order_id, str) or not broker_order_id
        ):
            raise ValueError("broker_order_id must be a non-empty string when supplied")
        if evidence_id is not None and (not isinstance(evidence_id, str) or not evidence_id):
            raise ValueError("evidence_id must be a non-empty string when supplied")
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                row = db.execute(
                    "SELECT * FROM oms_outbox WHERE outbox_id=?", (outbox_id,)
                ).fetchone()
                if not row or row["command_type"] != "CANCEL" or row["state"] != "UNKNOWN":
                    raise OutboxError("only an UNKNOWN CANCEL command can be reconciled")
                order = db.execute(
                    "SELECT * FROM oms_orders WHERE client_order_id=?", (row["client_order_id"],)
                ).fetchone()
                if order["status"] != broker_status:
                    raise OutboxError(
                        "authoritative broker order update must be applied before cancel reconciliation"
                    )
                if broker_order_id is not None and order["broker_order_id"] != broker_order_id:
                    raise OutboxError("cancel reconciliation broker order identity mismatch")
                resolution = "REJECTED" if broker_status in retryable else "ACKNOWLEDGED"
                self._event(
                    db,
                    "CANCEL_OUTCOME_RECONCILED",
                    row["client_order_id"],
                    {
                        "outbox_id": outbox_id,
                        "broker_status": broker_status,
                        "broker_order_id": order["broker_order_id"],
                        "evidence_id": evidence_id,
                        "resolution": resolution,
                    },
                    now_ns,
                )
                db.execute(
                    "UPDATE oms_outbox SET state=?,lease_owner=NULL,lease_until_ns=NULL WHERE outbox_id=?",
                    (resolution, outbox_id),
                )
                db.commit()
                return self._row_order(order)
            except Exception:
                db.rollback()
                raise

    def mark_unknown(self, outbox_id: str, *, now_ns: int, reason_code: str) -> None:
        if not reason_code:
            raise ValueError("reason_code is required")
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                row = db.execute(
                    "SELECT * FROM oms_outbox WHERE outbox_id=?", (outbox_id,)
                ).fetchone()
                if not row or row["state"] not in {"DISPATCHING", "UNKNOWN"}:
                    raise OutboxError("only a dispatching command can become unknown")
                unknown_event = (
                    "SUBMISSION_OUTCOME_UNKNOWN"
                    if row["command_type"] == "SUBMIT"
                    else "CANCEL_OUTCOME_UNKNOWN"
                )
                self._event(
                    db,
                    unknown_event,
                    row["client_order_id"],
                    {
                        "outbox_id": outbox_id,
                        "reason_code": reason_code,
                        "command_type": row["command_type"],
                    },
                    now_ns,
                )
                db.execute(
                    "UPDATE oms_outbox SET state='UNKNOWN',lease_owner=NULL,lease_until_ns=NULL WHERE outbox_id=?",
                    (outbox_id,),
                )
                current = db.execute(
                    "SELECT status FROM oms_orders WHERE client_order_id=?",
                    (row["client_order_id"],),
                ).fetchone()
                if current and current["status"] not in {
                    "FILLED",
                    "CANCELLED",
                    "REJECTED",
                    "EXPIRED",
                }:
                    db.execute(
                        "UPDATE oms_orders SET status='UNKNOWN',updated_at_ns=? WHERE client_order_id=?",
                        (now_ns, row["client_order_id"]),
                    )
                db.commit()
            except Exception:
                db.rollback()
                raise

    def record_definitive_rejection(
        self, outbox_id: str, *, now_ns: int, broker_reason_code: str
    ) -> None:
        if not broker_reason_code:
            raise ValueError("broker_reason_code is required")
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                row = db.execute(
                    "SELECT * FROM oms_outbox WHERE outbox_id=?", (outbox_id,)
                ).fetchone()
                if not row or row["state"] not in {"CLAIMED", "DISPATCHING"}:
                    raise OutboxError("only a claimed or dispatching command can be rejected")
                self._event(
                    db,
                    "BROKER_COMMAND_REJECTED",
                    row["client_order_id"],
                    {
                        "outbox_id": outbox_id,
                        "command_type": row["command_type"],
                        "reason_code": broker_reason_code,
                    },
                    now_ns,
                )
                db.execute(
                    "UPDATE oms_outbox SET state='REJECTED',lease_owner=NULL,lease_until_ns=NULL WHERE outbox_id=?",
                    (outbox_id,),
                )
                order_row = db.execute(
                    "SELECT status,filled_quantity,quantity FROM oms_orders WHERE client_order_id=?",
                    (row["client_order_id"],),
                ).fetchone()
                if row["command_type"] == "SUBMIT":
                    rejected_status = "REJECTED"
                elif order_row["status"] in {"FILLED", "CANCELLED", "REJECTED", "EXPIRED"}:
                    # A cancel rejection may race with an already-applied fill or
                    # terminal broker event. Never roll a terminal order backwards.
                    rejected_status = order_row["status"]
                elif order_row["filled_quantity"] >= order_row["quantity"]:
                    rejected_status = "FILLED"
                else:
                    rejected_status = (
                        "PARTIALLY_FILLED" if order_row["filled_quantity"] else "WORKING"
                    )
                db.execute(
                    "UPDATE oms_orders SET status=?,updated_at_ns=? WHERE client_order_id=?",
                    (rejected_status, now_ns, row["client_order_id"]),
                )
                db.commit()
            except Exception:
                db.rollback()
                raise

    def apply_broker_event(
        self,
        *,
        broker: str,
        client_order_id: str,
        event_id: str,
        status: str,
        sequence: int,
        fill_quantity: int,
        fill_price: str | None,
        execution_id: str | None,
        broker_order_id: str,
        now_ns: int,
        execution_ids: tuple[str, ...] | None = None,
    ) -> DurableOrder:
        if execution_ids is None:
            execution_ids = () if execution_id is None else (execution_id,)
        elif execution_id is not None and execution_ids != (execution_id,):
            raise ValueError("legacy execution_id and execution_ids disagree")
        if any(not isinstance(item, str) or not item for item in execution_ids):
            raise ValueError("execution identifiers must be non-empty strings")
        if len(execution_ids) != len(set(execution_ids)):
            raise ValueError("execution identifiers must be unique within an event")
        if not all(
            isinstance(x, str) and x
            for x in (broker, client_order_id, event_id, status, broker_order_id)
        ):
            raise ValueError("broker event identity fields are required")
        if (
            type(sequence) is not int
            or sequence <= 0
            or type(fill_quantity) is not int
            or fill_quantity < 0
        ):
            raise ValueError("broker event sequence/fill quantity is invalid")
        if fill_quantity and (not execution_ids or fill_price is None):
            raise ValueError("fill event requires execution ids and price")
        if not fill_quantity and (execution_ids or fill_price is not None):
            raise ValueError("zero-fill event must not carry execution data")
        payload = {
            "broker": broker,
            "client_order_id": client_order_id,
            "event_id": event_id,
            "status": status,
            "sequence": sequence,
            "fill_quantity": fill_quantity,
            "fill_price": fill_price,
            "execution_id": execution_id,
            "broker_order_id": broker_order_id,
        }
        if execution_id is None and execution_ids:
            payload["execution_ids"] = list(execution_ids)
        digest = hashlib.sha256(canonical_bytes(payload)).hexdigest()
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                old_event = db.execute(
                    "SELECT digest,client_order_id FROM oms_broker_events WHERE broker=? AND event_id=?",
                    (broker, event_id),
                ).fetchone()
                if old_event:
                    if (
                        old_event["digest"] != digest
                        or old_event["client_order_id"] != client_order_id
                    ):
                        raise IdempotencyConflict("broker event id replayed with different content")
                    row = db.execute(
                        "SELECT * FROM oms_orders WHERE client_order_id=?", (client_order_id,)
                    ).fetchone()
                    db.commit()
                    return self._row_order(row)
                row = db.execute(
                    "SELECT * FROM oms_orders WHERE client_order_id=?", (client_order_id,)
                ).fetchone()
                if not row or row["broker"] != broker or row["broker_order_id"] != broker_order_id:
                    raise OutboxError("broker event does not resolve to the expected broker order")
                if sequence <= row["last_update_sequence"]:
                    raise OutboxError("broker event sequence must be strictly increasing")
                allowed_transitions = {
                    "PENDING_NEW": {
                        "WORKING",
                        "PARTIALLY_FILLED",
                        "FILLED",
                        "CANCELLED",
                        "REJECTED",
                        "EXPIRED",
                        "UNKNOWN",
                    },
                    "WORKING": {
                        "WORKING",
                        "PARTIALLY_FILLED",
                        "FILLED",
                        "CANCEL_PENDING",
                        "CANCELLED",
                        "REJECTED",
                        "EXPIRED",
                        "UNKNOWN",
                    },
                    "PARTIALLY_FILLED": {
                        "PARTIALLY_FILLED",
                        "FILLED",
                        "CANCEL_PENDING",
                        "CANCELLED",
                        "EXPIRED",
                        "UNKNOWN",
                    },
                    "CANCEL_PENDING": {
                        "CANCEL_PENDING",
                        "WORKING",
                        "PARTIALLY_FILLED",
                        "FILLED",
                        "CANCELLED",
                        "EXPIRED",
                        "UNKNOWN",
                    },
                    "UNKNOWN": {
                        "WORKING",
                        "PARTIALLY_FILLED",
                        "FILLED",
                        "CANCEL_PENDING",
                        "CANCELLED",
                        "REJECTED",
                        "EXPIRED",
                        "UNKNOWN",
                    },
                    "FILLED": {"FILLED"},
                    "CANCELLED": {"CANCELLED"},
                    "REJECTED": {"REJECTED"},
                    "EXPIRED": {"EXPIRED"},
                }
                previous_status = row["status"]
                if status not in allowed_transitions.get(previous_status, set()):
                    raise OutboxError(
                        f"invalid broker order status transition {previous_status} -> {status}"
                    )
                filled = row["filled_quantity"] + fill_quantity
                if filled > row["quantity"]:
                    raise OutboxError("broker reported an overfill")
                if fill_quantity:
                    try:
                        price = Decimal(fill_price or "")
                    except Exception as exc:
                        raise OutboxError("broker fill price is invalid") from exc
                    if not price.is_finite() or price <= 0:
                        raise OutboxError("broker fill price must be positive finite")
                    old_value = Decimal(row["average_fill_price"] or "0") * row["filled_quantity"]
                    average = (old_value + price * fill_quantity) / filled
                    average_text = format(average, "f")
                else:
                    average_text = row["average_fill_price"]
                if status not in {
                    "WORKING",
                    "PARTIALLY_FILLED",
                    "FILLED",
                    "CANCEL_PENDING",
                    "CANCELLED",
                    "REJECTED",
                    "EXPIRED",
                    "UNKNOWN",
                }:
                    raise OutboxError("unsupported broker order status")
                # Execution evidence dominates a cancel/expiry race. A broker may
                # report a late fill alongside the same terminal CANCELLED/EXPIRED
                # state; once cumulative executions reach the full quantity, the
                # local order is irrevocably FILLED, never a contradictory terminal
                # state with no remainder. The same rule covers an UNKNOWN cancel.
                if filled == row["quantity"] and status in {
                    "CANCELLED",
                    "EXPIRED",
                    "UNKNOWN",
                }:
                    status = "FILLED"
                if status == "FILLED" and filled != row["quantity"]:
                    raise OutboxError("FILLED requires cumulative fill equal to order quantity")
                if status == "PARTIALLY_FILLED" and not (0 < filled < row["quantity"]):
                    raise OutboxError("PARTIALLY_FILLED requires a strict partial cumulative fill")
                if status == "WORKING" and filled != 0:
                    raise OutboxError(
                        "WORKING cannot contain executed quantity; use PARTIALLY_FILLED"
                    )
                if status == "CANCEL_PENDING" and filled >= row["quantity"]:
                    raise OutboxError("CANCEL_PENDING requires an unfilled remainder")
                if status == "REJECTED" and filled != 0:
                    raise OutboxError("REJECTED cannot contain executed quantity")
                if status == "CANCELLED" and filled > row["quantity"]:
                    raise OutboxError("CANCELLED cannot contain overfilled quantity")
                if filled == row["quantity"] and status != "FILLED":
                    raise OutboxError("a fully executed order must be projected as FILLED")
                for execution_identifier in execution_ids:
                    try:
                        db.execute(
                            "INSERT INTO oms_execution_ids(broker,execution_id,client_order_id,created_at_ns) VALUES(?,?,?,?)",
                            (broker, execution_identifier, client_order_id, now_ns),
                        )
                    except sqlite3.IntegrityError as exc:
                        raise IdempotencyConflict("execution_id was reused") from exc
                self._event(db, "BROKER_EVENT_APPLIED", client_order_id, payload, now_ns)
                db.execute(
                    "INSERT INTO oms_broker_events(broker,event_id,digest,client_order_id,created_at_ns) VALUES(?,?,?,?,?)",
                    (broker, event_id, digest, client_order_id, now_ns),
                )
                db.execute(
                    "UPDATE oms_orders SET status=?,filled_quantity=?,average_fill_price=?,last_update_sequence=?,updated_at_ns=? WHERE client_order_id=?",
                    (status, filled, average_text, sequence, now_ns, client_order_id),
                )
                result = db.execute(
                    "SELECT * FROM oms_orders WHERE client_order_id=?", (client_order_id,)
                ).fetchone()
                db.commit()
                return self._row_order(result)
            except Exception:
                db.rollback()
                raise

    def order(self, client_order_id: str) -> DurableOrder | None:
        with self._db() as db:
            row = db.execute(
                "SELECT * FROM oms_orders WHERE client_order_id=?", (client_order_id,)
            ).fetchone()
            return None if row is None else self._row_order(row)

    def outbox(self, outbox_id: str) -> OutboxCommand | None:
        with self._db() as db:
            row = db.execute("SELECT * FROM oms_outbox WHERE outbox_id=?", (outbox_id,)).fetchone()
            return None if row is None else self._row_outbox(row)

    def command_for_order(
        self, client_order_id: str, command_type: str
    ) -> OutboxCommand | None:
        if command_type not in {"SUBMIT", "CANCEL"}:
            raise ValueError("unsupported outbox command type")
        with self._db() as db:
            row = db.execute(
                "SELECT * FROM oms_outbox WHERE client_order_id=? AND command_type=?",
                (client_order_id, command_type),
            ).fetchone()
            return None if row is None else self._row_outbox(row)

    def verify_event_chain(self, *, _check_projection: bool = True) -> dict[str, Any]:
        with self._db() as db:
            rows = db.execute("SELECT * FROM oms_events ORDER BY sequence").fetchall()
        previous = "0" * 64
        for expected_seq, row in enumerate(rows, 1):
            if row["sequence"] != expected_seq or row["previous_hash"] != previous:
                raise OmsError(f"OMS event chain sequence/predecessor mismatch at {expected_seq}")
            payload = strict_json_loads(row["payload_json"])
            body = {
                "event_id": row["event_id"],
                "event_type": row["event_type"],
                "entity_id": row["entity_id"],
                "timestamp_ns": row["timestamp_ns"],
                "payload": payload,
                "previous_hash": row["previous_hash"],
            }
            digest = hashlib.sha256(canonical_bytes(body)).hexdigest()
            if digest != row["record_hash"]:
                raise OmsError(f"OMS event record hash mismatch at {expected_seq}")
            previous = digest
        result = {
            "status": "verified_internal_integrity",
            "event_count": len(rows),
            "last_hash": previous,
            "signature": False,
        }
        if _check_projection:
            result["projection"] = self.verify_recovery_projection(_chain_verified=True)
        return result

    def verify_recovery_projection(self, *, _chain_verified: bool = False) -> dict[str, Any]:
        if not _chain_verified:
            self.verify_event_chain(_check_projection=False)
        with self._db() as db:
            event_rows = db.execute("SELECT * FROM oms_events ORDER BY sequence").fetchall()
            events = [
                {
                    "event_type": row["event_type"],
                    "entity_id": row["entity_id"],
                    "timestamp_ns": row["timestamp_ns"],
                    "payload": strict_json_loads(row["payload_json"]),
                }
                for row in event_rows
            ]
            current = {
                "oms_orders": {
                    row["client_order_id"]: dict(row)
                    for row in db.execute("SELECT * FROM oms_orders")
                },
                "oms_outbox": {
                    row["outbox_id"]: dict(row)
                    for row in db.execute("SELECT * FROM oms_outbox")
                },
                "oms_broker_events": {
                    (row["broker"], row["event_id"]): dict(row)
                    for row in db.execute("SELECT * FROM oms_broker_events")
                },
                "oms_execution_ids": {
                    (row["broker"], row["execution_id"]): dict(row)
                    for row in db.execute("SELECT * FROM oms_execution_ids")
                },
            }
        rebuilt = rebuild_projection(events)
        compare_projection(current, rebuilt)
        return {
            "status": "verified_deterministic_projection",
            "orders": len(current["oms_orders"]),
            "outbox_commands": len(current["oms_outbox"]),
            "broker_events": len(current["oms_broker_events"]),
            "execution_ids": len(current["oms_execution_ids"]),
            "signature": False,
        }

    @staticmethod
    def _row_order(row: sqlite3.Row) -> DurableOrder:
        return DurableOrder(
            row["client_order_id"],
            row["broker"],
            row["status"],
            row["broker_order_id"],
            row["quantity"],
            row["filled_quantity"],
            row["average_fill_price"],
            _freeze_snapshot(strict_json_loads(row["intent_json"])),
        )

    @staticmethod
    def _row_outbox(row: sqlite3.Row) -> OutboxCommand:
        return OutboxCommand(
            row["outbox_id"],
            row["client_order_id"],
            row["broker"],
            row["command_type"],
            _freeze_snapshot(strict_json_loads(row["payload_json"])),
            row["state"],
            row["attempts"],
            row["lease_owner"],
            row["lease_until_ns"],
            (
                None
                if row["dispatch_context_json"] is None
                else _freeze_snapshot(strict_json_loads(row["dispatch_context_json"]))
            ),
        )


class OutboxBroker(Protocol):
    """Broker boundary, including read-only evidence needed for recovery."""

    broker_id: str

    def submit(self, intent: BrokerOrderIntent, *, client_order_id: str) -> str: ...
    def cancel(self, broker_order_id: str, *, client_order_id: str) -> None: ...
    def query_submission(self, *, client_order_id: str) -> dict[str, Any] | None:
        """Find an accepted submission by its unique client-supplied identity."""
        ...

    def query_order(
        self, broker_order_id: str, *, client_order_id: str
    ) -> dict[str, Any] | None:
        """Return authoritative current order evidence for cancel reconciliation."""
        ...


class PaperOutboxDispatcher:
    """One-shot dispatcher for paper adapters; live mode is always refused."""

    def __init__(self, store: DurableOMSStore, adapter: OutboxBroker, *, mode: str = "paper") -> None:
        if mode not in {"paper", "live"}:
            raise ValueError("mode must be paper or live")
        self.store, self.adapter, self.mode = store, adapter, mode

    def dispatch_one(self, *, worker_id: str, now_ns: int) -> DurableOrder | None:
        if self.mode == "live":
            raise OutboxError(
                "LIVE_ROUTING_HARD_DISABLED: no live dispatcher is admitted in this build"
            )
        command = self.store.claim_next(worker_id=worker_id, now_ns=now_ns)
        if command is None:
            return None
        if command.broker != self.adapter.broker_id:
            self.store.record_definitive_rejection(
                command.outbox_id, now_ns=now_ns, broker_reason_code="adapter_mismatch"
            )
            raise OutboxError("outbox command does not match the configured broker adapter")
        started = self.store.mark_dispatch_started(
            command.outbox_id, worker_id=worker_id, now_ns=now_ns
        )
        if command.command_type == "CANCEL":
            broker_order_id = command.payload.get("broker_order_id")
            client_order_id = command.client_order_id
            if not isinstance(broker_order_id, str) or not broker_order_id:
                self.store.record_definitive_rejection(
                    command.outbox_id,
                    now_ns=now_ns + 1,
                    broker_reason_code="missing_broker_order_id",
                )
                raise OutboxError("cancel command has no broker_order_id")
            try:
                self.adapter.cancel(broker_order_id, client_order_id=client_order_id)
            except Exception as exc:
                self.store.mark_unknown(
                    command.outbox_id, now_ns=now_ns + 1, reason_code=type(exc).__name__
                )
            else:
                self.store.acknowledge_cancel_request(
                    command.outbox_id,
                    now_ns=now_ns + 1,
                    attempt=started.attempts,
                    worker_id=worker_id,
                )
            return self.store.order(client_order_id)
        if command.command_type != "SUBMIT":
            self.store.record_definitive_rejection(
                command.outbox_id, now_ns=now_ns + 1, broker_reason_code="unsupported_command"
            )
            raise OutboxError("unsupported outbox command")
        intent_raw = dict(command.payload)
        intent_raw["limit_price"] = (
            None if intent_raw["limit_price"] is None else Decimal(intent_raw["limit_price"])
        )
        intent = BrokerOrderIntent(**intent_raw)
        intent.validate()
        try:
            broker_order_id = self.adapter.submit(intent, client_order_id=intent.client_order_id)
        except Exception as exc:
            # Once a broker call might have started, an arbitrary exception is
            # ambiguous. Never auto-retry; require explicit reconciliation.
            self.store.mark_unknown(
                command.outbox_id, now_ns=now_ns + 1, reason_code=type(exc).__name__
            )
            return self.store.order(intent.client_order_id)
        return self.store.acknowledge_submission(
            command.outbox_id,
            broker_order_id,
            now_ns=now_ns + 1,
            attempt=started.attempts,
            worker_id=worker_id,
        )
