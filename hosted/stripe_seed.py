"""Seed Stripe TEST-MODE products/prices from hosted/plans.py (OD-2 D3).

Run:
    python -m hosted.stripe_seed [--api-key sk_test_...]

Idempotent: each plan gets one Product (found by ``annealmesh_plan``
metadata listing, created only when missing) and one recurring Price at the
tier price. Re-runs print the existing ids — duplicate price objects are a
failure, never a side effect. Prices carry ``annealmesh_plan`` metadata so
webhook handling can resolve the plan without an env mapping.

Test mode only: live-mode keys are refused by validation.
"""
from __future__ import annotations

import argparse
import os
import sys

import stripe

from .billing import (
    LIVE_SECRET_PREFIX,
    PLAN_METADATA_KEY,
    TEST_SECRET_PREFIX,
    LiveStripeKeyError,
)
from .plans import PLANS

#: Plan -> monthly USD price in dollars. Free is $0 (no charge) but still
#: seeded as a price so upgrades/downgrades map to one consistent table.
PLAN_PRICES_USD = {"free": 0, "pro": 19, "team": 99}


def find_or_create_product(api_key: str, plan: str):
    """Return the Product whose metadata marks it as this plan's product."""
    products = stripe.Product.list(
        api_key=api_key, limit=100, **{"metadata[key]": PLAN_METADATA_KEY}
    )
    for product in products.data:
        if product.metadata.get(PLAN_METADATA_KEY) == plan:
            return product, False
    product = stripe.Product.create(
        api_key=api_key,
        name=f"AnnealMesh {plan.capitalize()} ({plan_limits_label(plan)})",
        metadata={PLAN_METADATA_KEY: plan},
    )
    return product, True


def find_or_create_price(api_key: str, plan: str, product_id: str):
    """Return this plan's existing recurring Price, or create exactly one."""
    prices = stripe.Price.list(
        api_key=api_key, product=product_id, limit=100, active=True
    )
    recurring = [p for p in prices.data if p.recurring]
    if recurring:
        return recurring[0], False
    usd = PLAN_PRICES_USD[plan]
    price = stripe.Price.create(
        api_key=api_key,
        product=product_id,
        unit_amount=usd * 100,
        currency="usd",
        recurring={"interval": "month"},
        metadata={PLAN_METADATA_KEY: plan},
    )
    return price, True


def plan_limits_label(plan: str) -> str:
    limits = PLANS[plan]
    runs = (
        "unlimited"
        if limits.monthly_run_limit is None
        else str(limits.monthly_run_limit)
    )
    return f"{runs} runs/mo, {limits.concurrency_limit} concurrent"


def seed(api_key: str) -> int:
    """Seed all plan products/prices; print the resulting plan table."""
    created = 0
    print("AnnealMesh Stripe seed — TEST MODE (sk_test_ keys only)")
    print(f"{'plan':<6} {'product':<22} {'price':<22} amount")
    for plan in sorted(PLANS):
        product, product_new = find_or_create_product(api_key, plan)
        price, price_new = find_or_create_price(api_key, plan, product.id)
        created += product_new + price_new
        usd = PLAN_PRICES_USD[plan]
        print(
            f"{plan:<6} {product.id:<22} {price.id:<22} "
            f"${usd}/mo{' (created)' if product_new or price_new else ''}"
        )
    print("done: no changes needed" if created == 0 else f"done: {created} object(s) created")
    return created


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m hosted.stripe_seed",
        description=(
            "Seed Stripe TEST-MODE products/prices for the AnnealMesh plan "
            "table (hosted/plans.py)"
        ),
    )
    parser.add_argument(
        "--api-key",
        default=None,
        help="Test-mode secret key (default: STRIPE_SECRET_KEY env var)",
    )
    args = parser.parse_args(argv)
    api_key = args.api_key or os.environ.get("STRIPE_SECRET_KEY")
    api_key = (api_key or "").strip()
    if not api_key:
        print(
            "error: no Stripe secret key; pass --api-key or set STRIPE_SECRET_KEY",
            file=sys.stderr,
        )
        return 2
    if api_key.startswith(LIVE_SECRET_PREFIX) or not api_key.startswith(TEST_SECRET_PREFIX):
        print(
            "error: only test-mode secret keys (sk_test_...) are accepted "
            "by the seed script",
            file=sys.stderr,
        )
        return 2
    try:
        return seed(api_key)
    except LiveStripeKeyError as error:  # pragma: no cover - defensive
        print(f"error: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
