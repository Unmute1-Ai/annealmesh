"""Plan-table unit tests (AC-2.4: single source of limits)."""
import unittest
from datetime import date

from hosted.plans import (
    PLANS,
    TEAM_GUARDRAIL_RUN_LIMIT,
    plan_limits,
    remaining_runs,
    reset_date,
)


class PlanTableTests(unittest.TestCase):
    def test_tier_values_match_spec(self) -> None:
        self.assertEqual(PLANS["free"].monthly_run_limit, 25)
        self.assertEqual(PLANS["free"].concurrency_limit, 1)
        self.assertEqual(PLANS["pro"].monthly_run_limit, 500)
        self.assertEqual(PLANS["pro"].concurrency_limit, 3)
        self.assertIsNone(PLANS["team"].monthly_run_limit)
        self.assertEqual(PLANS["team"].concurrency_limit, 10)

    def test_team_unlimited_is_guardrailed(self) -> None:
        self.assertEqual(PLANS["team"].effective_run_limit, TEAM_GUARDRAIL_RUN_LIMIT)
        self.assertEqual(TEAM_GUARDRAIL_RUN_LIMIT, 10_000)

    def test_unknown_plan_degrades_to_free(self) -> None:
        self.assertEqual(plan_limits("enterprise"), PLANS["free"])

    def test_remaining_runs_floors_at_zero(self) -> None:
        self.assertEqual(remaining_runs(20, 25), 5)
        self.assertEqual(remaining_runs(25, 25), 0)
        self.assertEqual(remaining_runs(30, 25), 0)


class ResetDateTests(unittest.TestCase):
    def test_first_day_of_next_month(self) -> None:
        self.assertEqual(reset_date("2026-11"), date(2026, 12, 1))
        self.assertEqual(reset_date("2026-12"), date(2027, 1, 1))
        self.assertEqual(reset_date("2026-01"), date(2026, 2, 1))


if __name__ == "__main__":
    unittest.main()
