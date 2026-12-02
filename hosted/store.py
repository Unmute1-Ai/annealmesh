"""UsageStore: the persistence interface for hosted metering.

No SQL exists above this module — the app and any Stripe webhook path
(OD-2 PR3) talk to a ``UsageStore`` only. A future Postgres deployment is a
second implementation of the same interface plus a config swap.

Semantics pinned by the spec's state model:
- A run is metered at *admission* (slot held, counted), so a run that fails
  upstream still consumes quota — the provider calls were spent.
- Admission is one atomic gate: quota (402) and concurrency (429) are the
  only rejections, and two parallel admissions at the cap admit exactly one.
- Store outages raise ``StoreUnavailable`` so the app can fail closed (503):
  an unmeasured run is unbilled revenue.
"""
from __future__ import annotations

import sqlite3
import threading
from abc import ABC, abstractmethod
from dataclasses import dataclass
from datetime import datetime, timezone


class StoreError(Exception):
    """Base class for usage-store failures."""


class StoreUnavailable(StoreError):
    """The store is unreachable or broken; the app must fail closed (503)."""


class KeyRejected(StoreError):
    """Admission refused for this key."""


class UnknownKey(KeyRejected):
    """The key hash has no record (the app maps this to 401)."""


class KeyRevoked(KeyRejected):
    """The key was revoked; revocation applies at the next request (401)."""


class QuotaExceeded(KeyRejected):
    """The key's monthly run limit is reached (the app maps this to 402)."""

    def __init__(self, plan: str, period_start: str) -> None:
        super().__init__(
            f"Monthly run limit reached for plan {plan!r} "
            f"(period {period_start})"
        )
        self.plan = plan
        self.period_start = period_start


class ConcurrencyExceeded(KeyRejected):
    """The key's concurrent-run cap is reached (the app maps this to 429)."""

    retry_after_seconds = 60


@dataclass(frozen=True)
class KeyRecord:
    key_hash: str
    plan: str
    created_at: str
    revoked_at: str | None
    period_start: str  # "YYYY-MM", UTC
    monthly_run_count: int
    concurrent_runs: int


def current_period(now: datetime | None = None) -> str:
    """UTC month bucket ("YYYY-MM") a run at ``now`` meters into."""
    return (now or datetime.now(timezone.utc)).strftime("%Y-%m")


class UsageStore(ABC):
    """Persistence surface for keys, metering, and concurrency slots."""

    @abstractmethod
    def create_key(self, key_hash: str, plan: str) -> None:
        """Register a newly minted (hash-only) key under a plan."""

    @abstractmethod
    def get_key(self, key_hash: str) -> KeyRecord | None:
        """Look up a key by hash; ``None`` when unknown."""

    @abstractmethod
    def revoke_key(self, key_hash: str) -> bool:
        """Mark a key revoked (terminal); ``False`` when it did not exist."""

    @abstractmethod
    def set_plan(self, key_hash: str, plan: str) -> KeyRecord:
        """Change a key's plan; takes effect on the next limit check."""

    @abstractmethod
    def admit_run(
        self, key_hash: str, run_limit: int, concurrency_limit: int
    ) -> KeyRecord:
        """Atomically meter one run: consume quota and hold a slot.

        Raises ``UnknownKey``/``KeyRevoked``/``QuotaExceeded``/
        ``ConcurrencyExceeded`` when the gate refuses the run.
        """

    @abstractmethod
    def release_slot(self, key_hash: str) -> None:
        """Release the concurrency slot held by a finished run."""

    @abstractmethod
    def close(self) -> None:
        """Release backing resources."""


_SCHEMA = """
CREATE TABLE IF NOT EXISTS api_keys (
    key_hash           TEXT PRIMARY KEY,
    plan               TEXT NOT NULL,
    created_at         TEXT NOT NULL,
    revoked_at         TEXT,
    period_start       TEXT NOT NULL,
    monthly_run_count  INTEGER NOT NULL DEFAULT 0,
    concurrent_runs    INTEGER NOT NULL DEFAULT 0
)
"""

_ROW_COLUMNS = (
    "key_hash, plan, created_at, revoked_at, period_start, "
    "monthly_run_count, concurrent_runs"
)


def _row_to_record(row: tuple) -> KeyRecord:
    return KeyRecord(
        key_hash=row[0],
        plan=row[1],
        created_at=row[2],
        revoked_at=row[3],
        period_start=row[4],
        monthly_run_count=row[5],
        concurrent_runs=row[6],
    )


class SQLiteUsageStore(UsageStore):
    """SQLite-backed ``UsageStore`` (spec decision: SQLite now, Postgres-ready)."""

    def __init__(self, path: str) -> None:
        self._lock = threading.Lock()
        try:
            # isolation_level=None: transactions are managed explicitly so a
            # period reset and the meter increment commit as one unit.
            self._conn = sqlite3.connect(
                path, check_same_thread=False, isolation_level=None
            )
        except sqlite3.Error as error:
            raise StoreUnavailable(f"cannot open usage store: {error}") from error
        self._conn.row_factory = None
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA busy_timeout=5000")
        with self._lock, self._conn:
            self._conn.executescript(_SCHEMA)

    # -- writes and reads (all SQL lives in this class) -------------------

    def create_key(self, key_hash: str, plan: str) -> None:
        now = datetime.now(timezone.utc).isoformat()
        try:
            with self._lock, self._conn:
                self._conn.execute(
                    "INSERT INTO api_keys (key_hash, plan, created_at, period_start) "
                    "VALUES (?, ?, ?, ?)",
                    (key_hash, plan, now, current_period()),
                )
        except sqlite3.Error as error:
            raise StoreUnavailable(f"usage store failed: {error}") from error

    def get_key(self, key_hash: str) -> KeyRecord | None:
        try:
            with self._lock:
                row = self._conn.execute(
                    f"SELECT {_ROW_COLUMNS} FROM api_keys WHERE key_hash = ?",
                    (key_hash,),
                ).fetchone()
        except sqlite3.Error as error:
            raise StoreUnavailable(f"usage store failed: {error}") from error
        return _row_to_record(row) if row else None

    def revoke_key(self, key_hash: str) -> bool:
        now = datetime.now(timezone.utc).isoformat()
        try:
            with self._lock, self._conn:
                cursor = self._conn.execute(
                    "UPDATE api_keys SET revoked_at = ? "
                    "WHERE key_hash = ? AND revoked_at IS NULL",
                    (now, key_hash),
                )
        except sqlite3.Error as error:
            raise StoreUnavailable(f"usage store failed: {error}") from error
        return cursor.rowcount == 1

    def set_plan(self, key_hash: str, plan: str) -> KeyRecord:
        try:
            with self._lock, self._conn:
                cursor = self._conn.execute(
                    "UPDATE api_keys SET plan = ? WHERE key_hash = ?",
                    (plan, key_hash),
                )
                if cursor.rowcount != 1:
                    raise UnknownKey(key_hash)
                row = self._conn.execute(
                    f"SELECT {_ROW_COLUMNS} FROM api_keys WHERE key_hash = ?",
                    (key_hash,),
                ).fetchone()
        except sqlite3.Error as error:
            raise StoreUnavailable(f"usage store failed: {error}") from error
        return _row_to_record(row)

    def admit_run(
        self, key_hash: str, run_limit: int, concurrency_limit: int
    ) -> KeyRecord:
        period = current_period()
        try:
            with self._lock:
                # One serialized transaction per admission: the period reset
                # and the conditional meter increment land together, and two
                # parallel admissions at the cap admit exactly one.
                self._conn.execute("BEGIN IMMEDIATE")
                try:
                    row = self._read(key_hash)
                    if row is None:
                        raise UnknownKey(key_hash)
                    if row.revoked_at is not None:
                        raise KeyRevoked(key_hash)
                    if row.period_start != period:
                        self._conn.execute(
                            "UPDATE api_keys SET monthly_run_count = 0, "
                            "period_start = ? WHERE key_hash = ?",
                            (period, key_hash),
                        )
                    self._conn.execute(
                        "UPDATE api_keys SET monthly_run_count = monthly_run_count + 1, "
                        "concurrent_runs = concurrent_runs + 1 "
                        "WHERE key_hash = ? AND revoked_at IS NULL "
                        "AND monthly_run_count < ? AND concurrent_runs < ?",
                        (key_hash, run_limit, concurrency_limit),
                    )
                    metered = self._conn.execute(
                        "SELECT changes()"
                    ).fetchone()[0]
                    if metered != 1:
                        row = self._read(key_hash)
                        if row.revoked_at is not None:
                            raise KeyRevoked(key_hash)
                        if row.monthly_run_count >= run_limit:
                            raise QuotaExceeded(row.plan, row.period_start)
                        raise ConcurrencyExceeded()
                    self._conn.execute("COMMIT")
                except Exception:
                    try:
                        self._conn.execute("ROLLBACK")
                    except sqlite3.Error:
                        # A broken connection cannot roll back; surface the
                        # original failure, not the rollback's.
                        pass
                    raise
                return self._read(key_hash)
        except sqlite3.Error as error:
            raise StoreUnavailable(f"usage store failed: {error}") from error

    def release_slot(self, key_hash: str) -> None:
        try:
            with self._lock, self._conn:
                self._conn.execute(
                    "UPDATE api_keys SET concurrent_runs = concurrent_runs - 1 "
                    "WHERE key_hash = ? AND concurrent_runs > 0",
                    (key_hash,),
                )
        except sqlite3.Error as error:
            raise StoreUnavailable(f"usage store failed: {error}") from error

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def _read(self, key_hash: str) -> KeyRecord | None:
        row = self._conn.execute(
            f"SELECT {_ROW_COLUMNS} FROM api_keys WHERE key_hash = ?",
            (key_hash,),
        ).fetchone()
        return _row_to_record(row) if row else None
