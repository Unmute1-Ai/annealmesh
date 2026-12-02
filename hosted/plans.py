"""Single source of truth for hosted plan limits.

Metering enforcement (hosted.app) and the Stripe seed script (OD-2 PR3) both
read this table, so tiers, metering, and billing cannot drift.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date

#: Internal cap on the Team plan's "unlimited" runs, protecting capacity.
TEAM_GUARDRAIL_RUN_LIMIT = 10_000

#: Fallback plan for keys carrying an unknown plan value (e.g. a downgrade
#: webhook landing before a plan name is known): degrade to Free, never crash.
DEFAULT_PLAN = "free"


@dataclass(frozen=True)
class PlanLimits:
    """Monthly run and concurrency limits for one plan tier."""

    name: str
    #: ``None`` means unlimited, capped by ``TEAM_GUARDRAIL_RUN_LIMIT``.
    monthly_run_limit: int | None
    concurrency_limit: int

    @property
    def effective_run_limit(self) -> int:
        if self.monthly_run_limit is not None:
            return self.monthly_run_limit
        return TEAM_GUARDRAIL_RUN_LIMIT


PLANS: dict[str, PlanLimits] = {
    "free": PlanLimits("free", 25, 1),
    "pro": PlanLimits("pro", 500, 3),
    "team": PlanLimits("team", None, 10),
}


def plan_limits(plan: str) -> PlanLimits:
    """Return the limits for a plan, degrading unknown plans to Free."""
    return PLANS.get(plan, PLANS[DEFAULT_PLAN])


def remaining_runs(runs_used: int, run_limit: int) -> int:
    """Runs left in the current period, floored at zero."""
    return max(0, run_limit - runs_used)


def reset_date(period_start: str) -> date:
    """First day of the month after ``period_start`` (``YYYY-MM``), UTC."""
    year, month = int(period_start[:4]), int(period_start[5:7])
    if month == 12:
        return date(year + 1, 1, 1)
    return date(year, month + 1, 1)
