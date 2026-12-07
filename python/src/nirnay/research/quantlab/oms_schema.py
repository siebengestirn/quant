"""Versioned, checksummed SQLite migrations for the durable OMS."""

from __future__ import annotations

import hashlib
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from .market import canonical_bytes


class MigrationError(RuntimeError):
    pass


@dataclass(frozen=True, slots=True)
class Migration:
    version: int
    name: str
    statements: tuple[str, ...]

    @property
    def checksum(self) -> str:
        return hashlib.sha256(canonical_bytes(list(self.statements))).hexdigest()


_BASE_TABLES: dict[str, frozenset[str]] = {
    "oms_events": frozenset(
        {
            "sequence",
            "event_id",
            "event_type",
            "entity_id",
            "timestamp_ns",
            "payload_json",
            "previous_hash",
            "record_hash",
        }
    ),
    "oms_orders": frozenset(
        {
            "client_order_id",
            "broker",
            "status",
            "broker_order_id",
            "intent_json",
            "quantity",
            "filled_quantity",
            "average_fill_price",
            "updated_at_ns",
        }
    ),
    "oms_outbox": frozenset(
        {
            "outbox_id",
            "client_order_id",
            "broker",
            "command_type",
            "payload_json",
            "state",
            "attempts",
            "lease_owner",
            "lease_until_ns",
            "created_at_ns",
        }
    ),
    "oms_broker_events": frozenset(
        {"broker", "event_id", "digest", "client_order_id", "created_at_ns"}
    ),
    "oms_execution_ids": frozenset(
        {"broker", "execution_id", "client_order_id", "created_at_ns"}
    ),
}


def _stage_columns(stage: int) -> dict[str, frozenset[str]]:
    result = dict(_BASE_TABLES)
    if stage >= 2:
        result["oms_orders"] = result["oms_orders"] | {"last_update_sequence"}
    if stage >= 3:
        result["oms_outbox"] = result["oms_outbox"] | {
            "dispatch_attempt",
            "dispatch_worker_id",
            "dispatch_context_json",
        }
    return result


_V1 = (
    """CREATE TABLE oms_events (
        sequence INTEGER PRIMARY KEY AUTOINCREMENT,
        event_id TEXT NOT NULL UNIQUE,
        event_type TEXT NOT NULL,
        entity_id TEXT NOT NULL,
        timestamp_ns INTEGER NOT NULL CHECK(timestamp_ns > 0),
        payload_json TEXT NOT NULL,
        previous_hash TEXT NOT NULL,
        record_hash TEXT NOT NULL UNIQUE
    )""",
    """CREATE TABLE oms_orders (
        client_order_id TEXT PRIMARY KEY,
        broker TEXT NOT NULL,
        status TEXT NOT NULL,
        broker_order_id TEXT,
        intent_json TEXT NOT NULL,
        quantity INTEGER NOT NULL CHECK(quantity > 0),
        filled_quantity INTEGER NOT NULL DEFAULT 0 CHECK(filled_quantity >= 0),
        average_fill_price TEXT,
        updated_at_ns INTEGER NOT NULL CHECK(updated_at_ns > 0),
        UNIQUE(broker, broker_order_id)
    )""",
    """CREATE TABLE oms_outbox (
        outbox_id TEXT PRIMARY KEY,
        client_order_id TEXT NOT NULL REFERENCES oms_orders(client_order_id),
        broker TEXT NOT NULL,
        command_type TEXT NOT NULL CHECK(command_type IN ('SUBMIT', 'CANCEL')),
        payload_json TEXT NOT NULL,
        state TEXT NOT NULL CHECK(state IN ('PENDING','CLAIMED','DISPATCHING','ACKNOWLEDGED','UNKNOWN','REJECTED')),
        attempts INTEGER NOT NULL DEFAULT 0 CHECK(attempts >= 0),
        lease_owner TEXT,
        lease_until_ns INTEGER,
        created_at_ns INTEGER NOT NULL CHECK(created_at_ns > 0),
        UNIQUE(client_order_id, command_type)
    )""",
    """CREATE TABLE oms_broker_events (
        broker TEXT NOT NULL,
        event_id TEXT NOT NULL,
        digest TEXT NOT NULL,
        client_order_id TEXT NOT NULL REFERENCES oms_orders(client_order_id),
        created_at_ns INTEGER NOT NULL CHECK(created_at_ns > 0),
        PRIMARY KEY(broker, event_id)
    )""",
    """CREATE TABLE oms_execution_ids (
        broker TEXT NOT NULL,
        execution_id TEXT NOT NULL,
        client_order_id TEXT NOT NULL REFERENCES oms_orders(client_order_id),
        created_at_ns INTEGER NOT NULL CHECK(created_at_ns > 0),
        PRIMARY KEY(broker, execution_id)
    )""",
    "CREATE INDEX oms_outbox_ready ON oms_outbox(state, created_at_ns)",
    "CREATE INDEX oms_orders_status ON oms_orders(status, broker)",
)

MIGRATIONS = (
    Migration(1, "initial_event_sourced_oms", _V1),
    Migration(
        2,
        "broker_event_ordering",
        (
            "ALTER TABLE oms_orders ADD COLUMN last_update_sequence INTEGER NOT NULL DEFAULT 0 CHECK(last_update_sequence >= 0)",
        ),
    ),
    Migration(
        3,
        "durable_dispatch_identity",
        (
            "ALTER TABLE oms_outbox ADD COLUMN dispatch_attempt INTEGER CHECK(dispatch_attempt > 0)",
            "ALTER TABLE oms_outbox ADD COLUMN dispatch_worker_id TEXT",
            "ALTER TABLE oms_outbox ADD COLUMN dispatch_context_json TEXT",
        ),
    ),
)
CURRENT_SCHEMA_VERSION = MIGRATIONS[-1].version

_MIGRATION_TABLE = """CREATE TABLE IF NOT EXISTS oms_schema_migrations (
    version INTEGER PRIMARY KEY CHECK(version > 0),
    name TEXT NOT NULL UNIQUE,
    checksum TEXT NOT NULL CHECK(length(checksum) = 64),
    applied_at_utc_ns INTEGER NOT NULL CHECK(applied_at_utc_ns > 0),
    application_kind TEXT NOT NULL CHECK(application_kind IN ('APPLIED', 'ADOPTED'))
)"""


def _now(clock_ns: Callable[[], int]) -> int:
    value = clock_ns()
    if type(value) is not int or value <= 0:
        raise MigrationError("migration clock must return positive UTC nanoseconds")
    return value


def _verify_stage(db: sqlite3.Connection, stage: int) -> None:
    expected = _stage_columns(stage)
    tables = {
        row["name"]
        for row in db.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name LIKE 'oms_%'"
        )
        if row["name"] != "oms_schema_migrations"
        and not row["name"].startswith("sqlite_")
    }
    if tables != set(expected):
        raise MigrationError(
            f"OMS table set does not match schema stage {stage}: {sorted(tables)}"
        )
    for table, columns in expected.items():
        actual = {
            row["name"] for row in db.execute(f"PRAGMA table_info({table})").fetchall()
        }
        if actual != columns:
            raise MigrationError(
                f"OMS columns do not match schema stage {stage} for {table}"
            )
    integrity = db.execute("PRAGMA integrity_check").fetchone()[0]
    if integrity != "ok":
        raise MigrationError("OMS SQLite integrity check failed")
    if db.execute("PRAGMA foreign_key_check").fetchone() is not None:
        raise MigrationError("OMS foreign-key check failed")


def _verify_history(db: sqlite3.Connection, through: int) -> None:
    rows = db.execute(
        "SELECT * FROM oms_schema_migrations ORDER BY version"
    ).fetchall()
    if len(rows) != through:
        raise MigrationError("OMS migration history is incomplete or has unknown versions")
    for migration, row in zip(MIGRATIONS[:through], rows, strict=True):
        if (
            row["version"] != migration.version
            or row["name"] != migration.name
            or row["checksum"] != migration.checksum
        ):
            raise MigrationError("OMS migration history checksum/name mismatch")


def _record(
    db: sqlite3.Connection,
    migration: Migration,
    kind: str,
    now_ns: int,
) -> None:
    db.execute(
        "INSERT INTO oms_schema_migrations(version,name,checksum,applied_at_utc_ns,application_kind) "
        "VALUES(?,?,?,?,?)",
        (migration.version, migration.name, migration.checksum, now_ns, kind),
    )


def _set_version(db: sqlite3.Connection, version: int) -> None:
    db.execute(f"PRAGMA user_version={version}")


def migrate_oms_schema(
    db: sqlite3.Connection,
    *,
    clock_ns: Callable[[], int],
    backup: Callable[[int], str],
    statement_observer: Callable[[int, int], None] | None = None,
) -> dict[str, Any]:
    """Migrate or explicitly adopt a compatible predecessor schema."""

    db.execute("PRAGMA journal_mode=WAL")
    db.execute(_MIGRATION_TABLE)
    version = db.execute("PRAGMA user_version").fetchone()[0]
    if type(version) is not int or not 0 <= version <= CURRENT_SCHEMA_VERSION:
        raise MigrationError("OMS database schema version is newer or invalid")
    _verify_history(db, version)
    applied: list[int] = []
    adopted: list[int] = []
    backups: list[str] = []
    if version == 0:
        tables = {
            row["name"]
            for row in db.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name LIKE 'oms_%'"
            )
            if row["name"] != "oms_schema_migrations"
            and not row["name"].startswith("sqlite_")
        }
        if tables:
            detected = next(
                (
                    stage
                    for stage in range(CURRENT_SCHEMA_VERSION, 0, -1)
                    if tables == set(_stage_columns(stage))
                    and all(
                        {
                            column["name"]
                            for column in db.execute(f"PRAGMA table_info({table})")
                        }
                        == columns
                        for table, columns in _stage_columns(stage).items()
                    )
                ),
                None,
            )
            if detected is None:
                raise MigrationError(
                    "unversioned OMS database is not a recognized complete predecessor schema"
                )
            _verify_stage(db, detected)
            backups.append(backup(detected))
            db.execute("BEGIN IMMEDIATE")
            try:
                for migration in MIGRATIONS[:detected]:
                    _record(db, migration, "ADOPTED", _now(clock_ns))
                    adopted.append(migration.version)
                _set_version(db, detected)
                db.commit()
            except Exception:
                db.rollback()
                raise
            version = detected
    for migration in MIGRATIONS[version:]:
        backups.append(backup(migration.version))
        db.execute("BEGIN IMMEDIATE")
        try:
            for index, statement in enumerate(migration.statements, 1):
                db.execute(statement)
                if statement_observer is not None:
                    statement_observer(migration.version, index)
            _record(db, migration, "APPLIED", _now(clock_ns))
            _set_version(db, migration.version)
            _verify_stage(db, migration.version)
            _verify_history(db, migration.version)
            db.commit()
        except Exception:
            db.rollback()
            raise
        applied.append(migration.version)
        version = migration.version
    _verify_stage(db, CURRENT_SCHEMA_VERSION)
    _verify_history(db, CURRENT_SCHEMA_VERSION)
    return {
        "schema_version": version,
        "applied": applied,
        "adopted": adopted,
        "backups": backups,
        "signature": False,
    }
