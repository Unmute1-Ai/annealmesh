"""Billing unit tests (AC-3.1, AC-3.3): config validation and event mapping.

No network anywhere: config is validated against dict env vars, webhook
events are parsed from signed payloads built in-process, and the Stripe seed
script runs against monkeypatched ``stripe.Product``/``stripe.Price`` record
keepers. The API-level webhook tests (signed requests over HTTP) live in
``test_hosted_webhooks.py``.
"""
import unittest

from hosted.billing import (
    KEY_HASH_METADATA_KEY,
    PLAN_METADATA_KEY,
    LiveStripeKeyError,
    load_billing_config,
    plan_change_from_event,
)
from hosted.stripe_seed import seed


def make_event(
    event_type: str,
    obj: dict,
    event_id: str = "evt_test",
) -> dict:
    return {
        "id": event_id,
        "object": "event",
        "type": event_type,
        "data": {"object": obj},
    }


def checkout_completed_event(
    key_hash: str, plan: str, mode: str = "subscription"
) -> dict:
    return make_event(
        "checkout.session.completed",
        {
            "object": "checkout.session",
            "mode": mode,
            "metadata": {
                KEY_HASH_METADATA_KEY: key_hash,
                PLAN_METADATA_KEY: plan,
            },
        },
    )


def subscription_updated_event(key_hash: str, price: dict) -> dict:
    return make_event(
        "customer.subscription.updated",
        {
            "object": "subscription",
            "metadata": {KEY_HASH_METADATA_KEY: key_hash},
            "items": {"data": [{"price": price}]},
        },
    )


def subscription_deleted_event(key_hash: str, plan: str = "pro") -> dict:
    return make_event(
        "customer.subscription.deleted",
        {
            "object": "subscription",
            "metadata": {
                KEY_HASH_METADATA_KEY: key_hash,
                PLAN_METADATA_KEY: plan,
            },
        },
    )


class ConfigValidationTests(unittest.TestCase):
    def test_missing_config_degrades_not_crashes(self) -> None:
        config = load_billing_config(env={})
        self.assertFalse(config.enabled)
        self.assertIn("Free-tier limits apply", config.disabled_reason)

    def test_test_mode_key_is_accepted(self) -> None:
        config = load_billing_config(
            env={
                "STRIPE_SECRET_KEY": "sk_test_123",
                "STRIPE_WEBHOOK_SECRET": "whsec_abc",
                "STRIPE_PRICE_ID_PRO": "price_pro",
            }
        )
        self.assertTrue(config.enabled)
        self.assertEqual(config.secret_key, "sk_test_123")
        self.assertEqual(config.webhook_secret, "whsec_abc")
        self.assertEqual(config.price_ids, {"pro": "price_pro"})
        self.assertTrue(config.test_mode)

    def test_live_mode_key_is_rejected(self) -> None:
        with self.assertRaises(LiveStripeKeyError):
            load_billing_config(env={"STRIPE_SECRET_KEY": "sk_live_abc"})

    def test_unknown_prefix_degrades(self) -> None:
        config = load_billing_config(env={"STRIPE_SECRET_KEY": "rk_live_x"})
        self.assertFalse(config.enabled)


class EventMappingTests(unittest.TestCase):
    def test_checkout_completed_upgrades_plan(self) -> None:
        change = plan_change_from_event(
            checkout_completed_event("hash1", "pro")
        )
        self.assertEqual(change, ("hash1", "pro"))

    def test_subscription_deleted_downgrades_to_free(self) -> None:
        change = plan_change_from_event(subscription_deleted_event("hash1"))
        self.assertEqual(change, ("hash1", "free"))

    def test_subscription_updated_resolves_plan_from_price_metadata(self) -> None:
        event = subscription_updated_event(
            "hash1",
            {
                "id": "price_team",
                "metadata": {PLAN_METADATA_KEY: "team"},
            },
        )
        self.assertEqual(plan_change_from_event(event), ("hash1", "team"))

    def test_subscription_updated_resolves_plan_from_price_id_mapping(self) -> None:
        event = subscription_updated_event(
            "hash1", {"id": "price_env", "metadata": {}}
        )
        change = plan_change_from_event(event, {"pro": "price_env"})
        self.assertEqual(change, ("hash1", "pro"))

    def test_unknown_plan_resolves_to_no_change(self) -> None:
        event = checkout_completed_event("hash1", "enterprise")
        self.assertIsNone(plan_change_from_event(event))

    def test_unhandled_event_type_is_ignored(self) -> None:
        event = make_event(
            "invoice.paid", {"metadata": {KEY_HASH_METADATA_KEY: "hash1"}}
        )
        self.assertIsNone(plan_change_from_event(event))

    def test_missing_key_hash_metadata_is_ignored(self) -> None:
        event = make_event(
            "checkout.session.completed",
            {"object": "checkout.session", "mode": "subscription"},
        )
        self.assertIsNone(plan_change_from_event(event))

    def test_non_subscription_checkout_is_ignored(self) -> None:
        event = checkout_completed_event("hash1", "pro", mode="payment")
        self.assertIsNone(plan_change_from_event(event))

    def test_empty_items_subscription_updated_is_ignored(self) -> None:
        event = make_event(
            "customer.subscription.updated",
            {
                "object": "subscription",
                "metadata": {KEY_HASH_METADATA_KEY: "hash1"},
                "items": {"data": []},
            },
        )
        self.assertIsNone(plan_change_from_event(event))


class _FakeStripe:
    """Record-keeping stand-in for stripe.Product / stripe.Price."""

    def __init__(self) -> None:
        self.products: list[dict] = []
        self.prices: list[dict] = []
        self.product_creates = 0
        self.price_creates = 0

    def list_products(self, **kwargs):
        class Page:
            data = [
                type("P", (), {"id": p["id"], "metadata": p["metadata"]})()
                for p in self.products
            ]

        return Page()

    def create_product(self, **kwargs):
        self.product_creates += 1
        product = {
            "id": f"prod_{len(self.products) + 1}",
            "metadata": kwargs["metadata"],
            "name": kwargs["name"],
        }
        self.products.append(product)
        return type("P", (), {"id": product["id"], "metadata": product["metadata"]})()

    def list_prices(self, **kwargs):
        class Page:
            data = [
                type(
                    "Pr",
                    (),
                    {
                        "id": p["id"],
                        "product": p["product"],
                        "recurring": p["recurring"],
                        "metadata": p["metadata"],
                    },
                )()
                for p in self.prices
                if p["product"] == kwargs.get("product")
            ]

        return Page()

    def create_price(self, **kwargs):
        self.price_creates += 1
        price = {
            "id": f"price_{len(self.prices) + 1}",
            "product": kwargs["product"],
            "recurring": kwargs.get("recurring"),
            "metadata": kwargs["metadata"],
        }
        self.prices.append(price)
        return type("Pr", (), {"id": price["id"]})()


class SeedIdempotencyTests(unittest.TestCase):
    """AC-3.1: seeding twice creates each object exactly once."""

    def setUp(self) -> None:
        self.fake = _FakeStripe()

    def _install(self) -> None:
        import hosted.stripe_seed as seed_mod

        seed_mod.stripe.Product.list = self.fake.list_products
        seed_mod.stripe.Product.create = self.fake.create_product
        seed_mod.stripe.Price.list = self.fake.list_prices
        seed_mod.stripe.Price.create = self.fake.create_price

    def test_seed_creates_three_plans_then_nothing(self) -> None:
        self._install()
        # First run: 3 products + 3 prices; second: nothing new (AC-3.1:
        # no duplicate price objects on re-run).
        self.assertEqual(seed("sk_test_seed"), 6)
        self.assertEqual(seed("sk_test_seed"), 0)
        self.assertEqual(self.fake.product_creates, 3)
        self.assertEqual(self.fake.price_creates, 3)

    def test_seeded_prices_carry_plan_metadata_and_monthly_recurrence(self) -> None:
        self._install()
        seed("sk_test_seed")
        by_plan = {p["metadata"][PLAN_METADATA_KEY]: p for p in self.fake.prices}
        self.assertEqual(set(by_plan), {"free", "pro", "team"})
        self.assertEqual(by_plan["pro"]["recurring"]["interval"], "month")
        self.assertEqual(by_plan["pro"]["id"], "price_2")  # $19 seeded second
        self.assertEqual(by_plan["team"]["id"], "price_3")  # $99 seeded third

    def test_each_plan_resolves_to_exactly_one_recurring_price(self) -> None:
        self._install()
        seed("sk_test_seed")
        seed("sk_test_seed")
        from hosted.stripe_seed import find_or_create_price, find_or_create_product

        for plan in ("free", "pro", "team"):
            product, product_new = find_or_create_product("sk_test_seed", plan)
            self.assertFalse(product_new)
            price, price_new = find_or_create_price(
                "sk_test_seed", plan, product.id
            )
            self.assertFalse(price_new)


if __name__ == "__main__":
    unittest.main()
