"""UsageStore unit tests (AC-2.1, AC-2.2 store half, AC-2.4 interface)."""
import sqlite3
import tempfile
import threading
import unittest
from datetime import datetime, timezone
from pathlib import Path

from hosted.keys import generate_api_key, hash_api_key
from hosted.store import (
    ConcurrencyExceeded,
    KeyRevoked,
    QuotaExceeded,
    SQLiteUsageStore,
    StoreUnavailable,
    UnknownKey,
    current_period,
)


class StoreTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = str(Path(self.tmp.name) / "usage.db")
        self.store = SQLiteUsageStore(self.db_path)
        self.addCleanup(self.tmp.cleanup)
        self.addCleanup(self.store.close)

    def mint(self, plan: str = "free") -> tuple[str, str]:
        key = generate_api_key()
        key_hash = hash_api_key(key)
        self.store.create_key(key_hash, plan)
        return key, key_hash


class KeyLifecycleTests(StoreTestCase):
    def test_get_unknown_key_returns_none(self) -> None:
        self.assertIsNone(self.store.get_key("deadbeef"))

    def test_created_key_is_readable(self) -> None:
        _, key_hash = self.mint("pro")
        record = self.store.get_key(key_hash)
        assert record is not None
        self.assertEqual(record.plan, "pro")
        self.assertIsNone(record.revoked_at)
        self.assertEqual(record.monthly_run_count, 0)
        self.assertEqual(record.concurrent_runs, 0)
        self.assertEqual(record.period_start, current_period())

    def test_revoke_is_terminal(self) -> None:
        _, key_hash = self.mint()
        self.assertTrue(self.store.revoke_key(key_hash))
        record = self.store.get_key(key_hash)
        assert record is not None
        self.assertIsNotNone(record.revoked_at)
        with self.assertRaises(KeyRevoked):
            self.store.admit_run(key_hash, 25, 1)
        self.assertFalse(self.store.revoke_key(key_hash))

    def test_set_plan_changes_record(self) -> None:
        _, key_hash = self.mint("free")
        record = self.store.set_plan(key_hash, "team")
        self.assertEqual(record.plan, "team")
        with self.assertRaises(UnknownKey):
            self.store.set_plan("deadbeef", "free")


class AdmissionTests(StoreTestCase):
    def test_admit_increments_count_and_holds_slot(self) -> None:
        _, key_hash = self.mint()
        record = self.store.admit_run(key_hash, 25, 1)
        self.assertEqual(record.monthly_run_count, 1)
        self.assertEqual(record.concurrent_runs, 1)
        self.store.release_slot(key_hash)
        record = self.store.get_key(key_hash)
        assert record is not None
        self.assertEqual(record.monthly_run_count, 1)
        self.assertEqual(record.concurrent_runs, 0)

    def test_quota_exceeded_carries_plan_and_period(self) -> None:
        _, key_hash = self.mint("pro")
        self.store.admit_run(key_hash, 1, 5)
        self.store.release_slot(key_hash)
        with self.assertRaises(QuotaExceeded) as caught:
            self.store.admit_run(key_hash, 1, 5)
        self.assertEqual(caught.exception.plan, "pro")
        self.assertEqual(caught.exception.period_start, current_period())

    def test_concurrency_exceeded_when_slot_cap_reached(self) -> None:
        _, key_hash = self.mint()
        self.store.admit_run(key_hash, 25, 1)
        with self.assertRaises(ConcurrencyExceeded):
            self.store.admit_run(key_hash, 25, 1)

    def test_rejected_runs_do_not_consume_quota(self) -> None:
        _, key_hash = self.mint()
        self.store.admit_run(key_hash, 25, 1)
        with self.assertRaises(ConcurrencyExceeded):
            self.store.admit_run(key_hash, 25, 1)
        record = self.store.get_key(key_hash)
        assert record is not None
        self.assertEqual(record.monthly_run_count, 1)


class PeriodResetTests(StoreTestCase):
    def test_stale_period_resets_on_admission(self) -> None:
        _, key_hash = self.mint()
        # Simulate usage recorded in a previous month by editing the stored
        # period directly (tests may touch SQL; the app never does).
        with sqlite3.connect(self.db_path) as raw:
            raw.execute(
                "UPDATE api_keys SET period_start = '2000-01', "
                "monthly_run_count = 99, concurrent_runs = 0 WHERE key_hash = ?",
                (key_hash,),
            )
        record = self.store.admit_run(key_hash, 25, 1)
        self.assertEqual(record.period_start, current_period())
        self.assertEqual(record.monthly_run_count, 1)
        self.assertEqual(record.concurrent_runs, 1)


class AtomicityRaceTests(StoreTestCase):
    def test_parallel_admissions_at_cap_admit_exactly_one(self) -> None:
        _, key_hash = self.mint()  # free plan shape: 1 concurrent slot
        barrier = threading.Barrier(2)
        outcomes: list[str] = []

        def attempt() -> None:
            barrier.wait()
            try:
                self.store.admit_run(key_hash, 25, 1)
                outcomes.append("admitted")
            except ConcurrencyExceeded:
                outcomes.append("rejected")

        threads = [threading.Thread(target=attempt) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

        self.assertEqual(sorted(outcomes), ["admitted", "rejected"])
        record = self.store.get_key(key_hash)
        assert record is not None
        self.assertEqual(record.monthly_run_count, 1)
        self.assertEqual(record.concurrent_runs, 1)


class FailClosedTests(StoreTestCase):
    def test_operations_fail_closed_when_store_is_closed(self) -> None:
        _, key_hash = self.mint()
        self.store.close()
        with self.assertRaises(StoreUnavailable):
            self.store.get_key(key_hash)
        with self.assertRaises(StoreUnavailable):
            self.store.admit_run(key_hash, 25, 1)
        with self.assertRaises(StoreUnavailable):
            self.store.release_slot(key_hash)


class CurrentPeriodTests(unittest.TestCase):
    def test_utc_month_bucket(self) -> None:
        stamp = datetime(2026, 12, 2, 7, 0, tzinfo=timezone.utc)
        self.assertEqual(current_period(stamp), "2026-12")


if __name__ == "__main__":
    unittest.main()
