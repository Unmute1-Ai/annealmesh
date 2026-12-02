"""Stripe TEST-MODE billing (OD-2 D3): config validation, checkout, webhooks.

Test mode is a hard rule, not a setting: configuration validation refuses
live-mode secret keys outright, and every billing surface labels itself
``test_mode``. A missing or malformed Stripe config degrades the service to
Free-tier limits with a startup warning — it never crashes the app.

Webhook handling is deliberately offline: events are verified with
``stripe.Webhook.construct_event`` (HMAC over the raw body) and mapped to a
plan change without any further Stripe API call. The checkout session stamps
``annealmesh_key_hash`` and ``annealmesh_plan`` into both the session and the
subscription metadata, so every event we act on carries the answer with it.
Prices created by ``hosted.stripe_seed`` carry ``annealmesh_plan`` metadata;
a price id may also be mapped via ``STRIPE_PRICE_ID_<PLAN>`` env vars.

The only limits read here come from ``plans.py`` — the single source of
truth shared with metering enforcement and the seed script.
"""
from __future__ import annotations

import os
from dataclasses import dataclass

import stripe
from stripe import SignatureVerificationError

from .plans import DEFAULT_PLAN, PLANS

__all__ = [
    "KEY_HASH_METADATA_KEY",
    "LIVE_SECRET_PREFIX",
    "PLAN_METADATA_KEY",
    "TEST_SECRET_PREFIX",
    "LiveStripeKeyError",
    "SignatureVerificationError",
    "StripeConfigError",
    "StripeBillingConfig",
    "construct_webhook_event",
    "create_checkout_session",
    "load_billing_config",
    "plan_change_from_event",
]

#: Metadata keys this service stamps on every Stripe object it creates.
PLAN_METADATA_KEY = "annealmesh_plan"
KEY_HASH_METADATA_KEY = "annealmesh_key_hash"

TEST_SECRET_PREFIX = "sk_test_"
LIVE_SECRET_PREFIX = "sk_live_"

#: Events this service maps to a plan change; anything else is ignored.
HANDLED_EVENTS = (
    "checkout.session.completed",
    "customer.subscription.updated",
    "customer.subscription.deleted",
)


class StripeConfigError(ValueError):
    """Stripe configuration is invalid."""


class LiveStripeKeyError(StripeConfigError):
    """A live-mode key was supplied; live keys are never accepted."""


@dataclass(frozen=True)
class StripeBillingConfig:
    """Validated Stripe configuration (test mode) or a degraded state."""

    enabled: bool
    secret_key: str | None
    webhook_secret: str | None
    #: plan -> Stripe price id (from ``STRIPE_PRICE_ID_<PLAN>`` env vars).
    price_ids: dict[str, str]
    disabled_reason: str | None = None

    @property
    def test_mode(self) -> bool:
        return self.enabled


def load_billing_config(env: dict[str, str] | None = None) -> StripeBillingConfig:
    """Load and validate Stripe config from ``env`` (default ``os.environ``).

    Missing or malformed config degrades to ``enabled=False`` with a reason;
    a live-mode key raises :class:`LiveStripeKeyError` — the one hard failure.
    """
    env = os.environ if env is None else env
    key = (env.get("STRIPE_SECRET_KEY") or "").strip()
    if not key:
        return StripeBillingConfig(
            enabled=False,
            secret_key=None,
            webhook_secret=None,
            price_ids={},
            disabled_reason=(
                "STRIPE_SECRET_KEY is not set; billing is disabled and "
                "Free-tier limits apply"
            ),
        )
    if key.startswith(LIVE_SECRET_PREFIX):
        raise LiveStripeKeyError(
            "Live-mode Stripe keys are not accepted; use a test-mode "
            f"key ({TEST_SECRET_PREFIX}...)"
        )
    if not key.startswith(TEST_SECRET_PREFIX):
        return StripeBillingConfig(
            enabled=False,
            secret_key=None,
            webhook_secret=None,
            price_ids={},
            disabled_reason=(
                f"STRIPE_SECRET_KEY does not look like a test-mode key "
                f"(expected prefix {TEST_SECRET_PREFIX!r}); billing is "
                "disabled and Free-tier limits apply"
            ),
        )
    price_ids = {
        plan: (env.get(f"STRIPE_PRICE_ID_{plan.upper()}") or "").strip()
        for plan in PLANS
    }
    price_ids = {plan: pid for plan, pid in price_ids.items() if pid}
    webhook_secret = (env.get("STRIPE_WEBHOOK_SECRET") or "").strip() or None
    return StripeBillingConfig(
        enabled=True,
        secret_key=key,
        webhook_secret=webhook_secret,
        price_ids=price_ids,
    )


def construct_webhook_event(
    payload: bytes, sig_header: str, secret: str
):
    """Verify the Stripe-Signature header over the raw body and parse it.

    Raises ``stripe.SignatureVerificationError`` (or ``ValueError`` for an
    unparsable payload) — the caller maps any of these to 400 with no plan
    change.
    """
    return stripe.Webhook.construct_event(payload, sig_header, secret)


def plan_from_price(price: dict, price_ids: dict[str, str]) -> str | None:
    """Resolve a plan from a webhook price object.

    Metadata from the seed script wins; the ``STRIPE_PRICE_ID_<PLAN>``
    mapping is the fallback. Unknown prices return ``None`` (log, never
    guess).
    """
    metadata = price.get("metadata") or {}
    plan = metadata.get(PLAN_METADATA_KEY)
    if plan in PLANS:
        return plan
    price_id = price.get("id") or ""
    for candidate, mapped_id in price_ids.items():
        if mapped_id and mapped_id == price_id:
            return candidate
    return None


def plan_change_from_event(
    event, price_ids: dict[str, str] | None = None
) -> tuple[str, str] | None:
    """Map a verified webhook event to a ``(key_hash, plan)`` change.

    Returns ``None`` for events that change nothing: unhandled types,
    missing metadata, unknown plans, or prices that resolve to no plan.
    Never touches the store and never raises on event content.
    """
    event_type = event.get("type")
    if event_type not in HANDLED_EVENTS:
        return None
    obj = event.get("data", {}).get("object") or {}
    metadata = obj.get("metadata") or {}
    key_hash = metadata.get(KEY_HASH_METADATA_KEY)
    if not key_hash:
        return None

    plan: str | None = None
    if event_type == "checkout.session.completed":
        if obj.get("mode") != "subscription":
            return None
        plan = metadata.get(PLAN_METADATA_KEY)
    elif event_type == "customer.subscription.deleted":
        # A cancelled subscription always lands back on Free.
        plan = DEFAULT_PLAN
    else:  # customer.subscription.updated
        items = obj.get("items") or {}
        data = items.get("data") or []
        price = (data[0] if data else {}).get("price") or {}
        plan = plan_from_price(price, price_ids or {})

    if plan not in PLANS:
        return None
    return key_hash, plan


def create_checkout_session(
    secret_key: str,
    price_id: str,
    key_hash: str,
    plan: str,
    success_url: str,
    cancel_url: str,
):
    """Create a test-mode subscription Checkout Session for one API key.

    Stamps ``annealmesh_key_hash`` / ``annealmesh_plan`` into both the
    session and the subscription metadata so webhook events resolve without
    further Stripe calls.
    """
    metadata = {
        KEY_HASH_METADATA_KEY: key_hash,
        PLAN_METADATA_KEY: plan,
    }
    return stripe.checkout.Session.create(
        api_key=secret_key,
        mode="subscription",
        client_reference_id=key_hash,
        metadata=metadata,
        subscription_data={"metadata": dict(metadata)},
        line_items=[{"price": price_id, "quantity": 1}],
        success_url=success_url,
        cancel_url=cancel_url,
    )
