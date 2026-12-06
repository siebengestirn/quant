"""Shared account-scoped broker request reservations.

The SQLite authority is intentionally independent of any broker SDK. It reserves
capacity before a request can escape, retains abandoned reservations, and never
retries an order operation. It is a single-host coordination mechanism, not a
claim about provider-side rate accounting.
"""

from __future__ import annotations

import math
import os
import sqlite3
import time
from collections.abc import Callable, Mapping
from contextlib import contextmanager
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any, Protocol


class RateLimitError(RuntimeError):
    pass


class WriteRateAuthority(Protocol):
    def acquire(self, operation: str) -> None: ...

    def observe_response(
        self, status_code: int, headers: Mapping[str, str]
    ) -> None: ...


class SQLiteAccountRateLimiter:
    """Coordinate all write-producing clients for one account on one host."""

    def __init__(
        self,
        path: str | Path,
        *,
        account_id: str,
        limits: tuple[Any, ...],
        clock_ns: Callable[[], int] = time.time_ns,
        sleep: Callable[[float], None] = time.sleep,
        max_wait_seconds: float = 1_800.0,
        max_clock_skew_ns: int = 250_000_000,
    ) -> None:
        if not isinstance(account_id, str) or not account_id.strip():
            raise ValueError("account_id is required")
        if len(account_id) > 256 or any(c in account_id for c in "\r\n\x00"):
            raise ValueError("account_id is invalid")
        if not limits:
            raise ValueError("at least one rate limit is required")
        self._limits = tuple(sorted(limits, key=lambda item: item.window_seconds))
        if (
            isinstance(max_wait_seconds, bool)
            or not isinstance(max_wait_seconds, (int, float))
            or not math.isfinite(max_wait_seconds)
            or not 0 < max_wait_seconds <= 86_400
        ):
            raise ValueError("max_wait_seconds must be in (0, 86400]")
        if type(max_clock_skew_ns) is not int or not 0 <= max_clock_skew_ns <= 5_000_000_000:
            raise ValueError("max_clock_skew_ns is outside policy")
        self.account_id = account_id
        self.path = Path(path)
        if self.path.name in {"", ".", ".."}:
            raise ValueError("rate-limit database filename is required")
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        if self.path.parent.is_symlink() or self.path.is_symlink():
            raise ValueError("rate-limit state paths must not be symbolic links")
        if os.name == "posix" and self.path.parent.stat().st_mode & 0o077:
            raise ValueError("rate-limit state directory must not be group/other accessible")
        self._clock_ns = clock_ns
        self._sleep = sleep
        self._max_wait_ns = int(max_wait_seconds * 1_000_000_000)
        self._max_clock_skew_ns = max_clock_skew_ns
        self._initialize()

    def _connect(self) -> sqlite3.Connection:
        db = sqlite3.connect(self.path, timeout=15.0, isolation_level=None)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA busy_timeout=15000")
        db.execute("PRAGMA synchronous=FULL")
        db.execute("PRAGMA foreign_keys=ON")
        db.execute("PRAGMA trusted_schema=OFF")
        if os.name == "posix":
            if self.path.is_symlink() or not self.path.is_file():
                db.close()
                raise RateLimitError("rate-limit database is not a regular file")
            os.chmod(self.path, 0o600)
            for suffix in ("-wal", "-shm"):
                sidecar = Path(str(self.path) + suffix)
                if sidecar.exists() and not sidecar.is_symlink():
                    os.chmod(sidecar, 0o600)
        return db

    @contextmanager
    def _db(self) -> Any:
        db = self._connect()
        try:
            yield db
        finally:
            db.close()

    def _initialize(self) -> None:
        with self._db() as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript(
                """
                CREATE TABLE IF NOT EXISTS broker_rate_account (
                    account_id TEXT PRIMARY KEY,
                    logical_now_ns INTEGER NOT NULL CHECK(logical_now_ns > 0),
                    not_before_ns INTEGER NOT NULL DEFAULT 0 CHECK(not_before_ns >= 0)
                );
                CREATE TABLE IF NOT EXISTS broker_rate_event (
                    event_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    account_id TEXT NOT NULL REFERENCES broker_rate_account(account_id),
                    operation TEXT NOT NULL,
                    observed_at_ns INTEGER NOT NULL CHECK(observed_at_ns > 0)
                );
                CREATE INDEX IF NOT EXISTS broker_rate_event_window
                    ON broker_rate_event(account_id, observed_at_ns);
                """
            )

    def _wall_now_ns(self) -> int:
        value = self._clock_ns()
        if type(value) is not int or value <= 0:
            raise RateLimitError("rate-limit wall clock must return positive nanoseconds")
        return value

    @staticmethod
    def _effective_now(db: sqlite3.Connection, wall_ns: int, account_id: str, skew_ns: int) -> int:
        row = db.execute(
            "SELECT logical_now_ns FROM broker_rate_account WHERE account_id=?",
            (account_id,),
        ).fetchone()
        if row is None:
            return wall_ns
        previous = row["logical_now_ns"]
        if wall_ns < previous - skew_ns:
            raise RateLimitError("rate-limit wall clock regression exceeds tolerance")
        return max(wall_ns, previous)

    @staticmethod
    def _save_now(db: sqlite3.Connection, account_id: str, now_ns: int) -> None:
        db.execute(
            "INSERT INTO broker_rate_account(account_id,logical_now_ns,not_before_ns) "
            "VALUES(?,?,0) ON CONFLICT(account_id) DO UPDATE SET logical_now_ns=excluded.logical_now_ns",
            (account_id, now_ns),
        )

    def acquire(self, operation: str) -> None:
        if not isinstance(operation, str) or not operation.strip() or len(operation) > 64:
            raise ValueError("rate-limit operation must be a short non-empty identifier")
        while True:
            wall_ns = self._wall_now_ns()
            with self._db() as db:
                db.execute("BEGIN IMMEDIATE")
                try:
                    now_ns = self._effective_now(
                        db, wall_ns, self.account_id, self._max_clock_skew_ns
                    )
                    self._save_now(db, self.account_id, now_ns)
                    longest = self._limits[-1].window_seconds
                    db.execute(
                        "DELETE FROM broker_rate_event WHERE account_id=? AND observed_at_ns<=?",
                        (self.account_id, now_ns - int(longest * 1_000_000_000)),
                    )
                    events = [
                        row["observed_at_ns"]
                        for row in db.execute(
                            "SELECT observed_at_ns FROM broker_rate_event "
                            "WHERE account_id=? ORDER BY observed_at_ns,event_id",
                            (self.account_id,),
                        )
                    ]
                    row = db.execute(
                        "SELECT not_before_ns FROM broker_rate_account WHERE account_id=?",
                        (self.account_id,),
                    ).fetchone()
                    waits = [max(0, row["not_before_ns"] - now_ns)]
                    for limit in self._limits:
                        window_ns = int(limit.window_seconds * 1_000_000_000)
                        in_window = [item for item in events if item > now_ns - window_ns]
                        if len(in_window) >= limit.maximum:
                            waits.append(in_window[0] + window_ns - now_ns)
                    delay_ns = max(waits)
                    if delay_ns <= 0:
                        db.execute(
                            "INSERT INTO broker_rate_event(account_id,operation,observed_at_ns) VALUES(?,?,?)",
                            (self.account_id, operation, now_ns),
                        )
                        db.commit()
                        return
                    if delay_ns > self._max_wait_ns:
                        raise RateLimitError("rate-limit wait exceeds configured maximum")
                    db.commit()
                except Exception:
                    db.rollback()
                    raise
            self._sleep(delay_ns / 1_000_000_000)
            if self._wall_now_ns() <= wall_ns:
                raise RateLimitError("rate-limit sleeper did not advance wall time")

    def observe_response(
        self, status_code: int, headers: Mapping[str, str]
    ) -> None:
        if type(status_code) is not int or status_code != 429:
            return
        value = headers.get("Retry-After", headers.get("retry-after"))
        delay_ns = 1_000_000_000
        if value is not None:
            try:
                if value.strip().isdigit():
                    delay_ns = int(value.strip()) * 1_000_000_000
                else:
                    parsed = parsedate_to_datetime(value)
                    if parsed.tzinfo is None:
                        parsed = parsed.replace(tzinfo=UTC)
                    delay_ns = int(
                        (parsed - datetime.now(UTC)).total_seconds()
                        * 1_000_000_000
                    )
            except (TypeError, ValueError, OverflowError) as exc:
                raise RateLimitError("provider Retry-After header is invalid") from exc
        if delay_ns < 0 or delay_ns > self._max_wait_ns:
            raise RateLimitError("provider Retry-After is outside configured policy")
        wall_ns = self._wall_now_ns()
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                now_ns = self._effective_now(
                    db, wall_ns, self.account_id, self._max_clock_skew_ns
                )
                self._save_now(db, self.account_id, now_ns)
                barrier = now_ns + delay_ns
                db.execute(
                    "UPDATE broker_rate_account SET not_before_ns=MAX(not_before_ns,?) WHERE account_id=?",
                    (barrier, self.account_id),
                )
                db.commit()
            except Exception:
                db.rollback()
                raise
