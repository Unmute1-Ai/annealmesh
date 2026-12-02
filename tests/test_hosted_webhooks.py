"""Hosted billing endpoint tests (AC-3.2, AC-3.3): signed webhooks over HTTP.

Uses real HMAC-signed ``Stripe-Signature`` headers built against the test
secret (the python Stripe SDK exposes only verification, so tests sign with
the documented ``t=<ts>,v1=<hmac>`` scheme and the SDK verifies). Bad or
missing signatures must return 400 with no plan change; verified events
must flip the key's plan. Checkout endpoint is exercised against a mocked
``stripe.checkout.Session.create`` — no network.
"""
import hashlib
import hmac
import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from hosted.app import create_app
from hosted.billing import (
    KEY_HASH_METADATA_KEY,
    PLAN_METADATA_KEY,
)
from hosted.keys import generate_api_key, hash_api_key
from hosted.store import SQLiteUsageStore

WEBHOOK_SECRET = "whsec_test_secret"
TEST_SECRET_KEY = "sk_test_51abc"


def signed_headers(payload: bytes, secret: str = WEBHOOK_SECRET) -> dict:
    """Build a Stripe-Signature header over ``payload`` (test mode scheme)."""
    timestamp = int(time.time())
    mac = hmac.new(
        secret.encode(), f"{timestamp}.".encode() + payload, hashlib.sha256
    ).hexdigest()
    return {"Stripe-Signature": f"t={timestamp},v1={mac}", "Content-Type": "application/json"}


def event_payload(event_type: str, obj: dict) -> bytes:
    return json.dumps(
        {
            "id": "evt_test",
            "object": "event",
            "type": event_type,
            "data": {"object": obj},
        }
    ).encode()


def checkout_completed_payload(key_hash: str, plan: str) -> bytes:
    return event_payload(
        "checkout.session.completed",
        {
            "object": "checkout.session",
            "mode": "subscription",
            "metadata": {
                KEY_HASH_METADATA_KEY: key_hash,
                PLAN_METADATA_KEY: plan,
            },
        },
    )


def subscription_deleted_payload(key_hash: str) -> bytes:
    return event_payload(
        "customer.subscription.deleted",
        {
            "object": "subscription",
            "metadata": {
                KEY_HASH_METADATA_KEY: key_hash,
                PLAN_METADATA_KEY: "pro",
            },
        },
    )


def subscription_updated_payload(key_hash: str, price_id: str, plan: str) -> bytes:
    return event_payload(
        "customer.subscription.updated",
        {
            "object": "subscription",
            "metadata": {KEY_HASH_METADATA_KEY: key_hash},
            "items": {
                "data": [
                    {"price": {"id": price_id, "metadata": {PLAN_METADATA_KEY: plan}}}
                ]
            },
        },
    )


class WebhookEndpointTestCase(unittest.TestCase):
    """Boots the app with Stripe test-mode config; mints one key."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db_path = str(Path(self.tmp.name) / "usage.db")
        self.store = SQLiteUsageStore(self.db_path)
        self.addCleanup(self.store.close)
        self.config_env = {
            "STRIPE_SECRET_KEY": TEST_SECRET_KEY,
            "STRIPE_WEBHOOK_SECRET": WEBHOOK_SECRET,
            # Seed-script output mapping (AC-3.1): what an operator exports
            # after running hosted.stripe_seed.
            "STRIPE_PRICE_ID_PRO": "price_pro",
        }
        with patch.dict("os.environ", self.config_env):
            self.client = TestClient(create_app(store=self.store))
        self.key = generate_api_key()
        self.key_hash = hash_api_key(self.key)
        self.store.create_key(self.key_hash, "free")

    def key_plan(self) -> str:
        record = self.store.get_key(self.key_hash)
        assert record is not None
        return record.plan

    def post_webhook(self, payload: bytes, headers: dict | None = None):
        return self.client.post(
            "/v1/billing/webhook",
            content=payload,
            headers=headers if headers is not None else signed_headers(payload),
        )


class WebhookSignatureTests(WebhookEndpointTestCase):
    def test_signed_checkout_completed_upgrades_plan(self) -> None:
        self.assertEqual(self.key_plan(), "free")
        response = self.post_webhook(
            checkout_completed_payload(self.key_hash, "pro")
        )
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()["plan_changed"])
        self.assertEqual(response.json()["mode"], "test_mode")
        self.assertEqual(self.key_plan(), "pro")

    def test_unsigned_webhook_is_400_with_no_plan_change(self) -> None:
        payload = checkout_completed_payload(self.key_hash, "pro")
        response = self.post_webhook(payload, headers={"Content-Type": "application/json"})
        self.assertEqual(response.status_code, 400)
        self.assertEqual(self.key_plan(), "free")

    def test_bad_signature_is_400_with_no_plan_change(self) -> None:
        payload = checkout_completed_payload(self.key_hash, "pro")
        headers = signed_headers(payload, secret="whsec_wrong")
        response = self.post_webhook(payload, headers=headers)
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["detail"]["error"], "invalid_signature")
        self.assertEqual(self.key_plan(), "free")

    def test_garbage_body_with_valid_signature_is_400(self) -> None:
        response = self.post_webhook(
            b"not json", headers=signed_headers(b"not json")
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(self.key_plan(), "free")


class WebhookPlanMappingTests(WebhookEndpointTestCase):
    def test_subscription_deleted_downgrades_to_free(self) -> None:
        self.store.set_plan(self.key_hash, "pro")
        response = self.post_webhook(subscription_deleted_payload(self.key_hash))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.key_plan(), "free")

    def test_subscription_updated_maps_new_price_to_plan(self) -> None:
        response = self.post_webhook(
            subscription_updated_payload(self.key_hash, "price_team", "team")
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.key_plan(), "team")

    def test_upgraded_key_uses_new_plan_limits(self) -> None:
        # Pro's 500-run monthly limit must replace Free's 25 on upgrade.
        self.store.set_plan(self.key_hash, "pro")
        headers = {"Authorization": f"Bearer {self.key}"}
        response = self.client.get("/v1/usage", headers=headers)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["plan"], "pro")
        self.assertEqual(response.json()["run_limit"], 500)
        self.assertEqual(response.json()["billing"], "test_mode")

    def test_free_key_reports_disabled_billing_when_unconfigured(self) -> None:
        # Same store, but an app built without Stripe config.
        client = TestClient(create_app(store=self.store))
        headers = {"Authorization": f"Bearer {self.key}"}
        response = client.get("/v1/usage", headers=headers)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["billing"], "disabled")


class WebhookDegradedTests(unittest.TestCase):
    """AC-3.3: billing disabled (missing config) never breaks the service."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = SQLiteUsageStore(str(Path(self.tmp.name) / "usage.db"))
        self.addCleanup(self.store.close)
        self.client = TestClient(create_app(store=self.store))
        self.key = generate_api_key()
        self.key_hash = hash_api_key(self.key)
        self.store.create_key(self.key_hash, "free")

    def test_webhook_with_missing_stripe_config_is_rejected(self) -> None:
        payload = checkout_completed_payload(self.key_hash, "pro")
        response = self.client.post(
            "/v1/billing/webhook",
            content=payload,
            headers=signed_headers(payload),
        )
        self.assertIn(response.status_code, (400, 503))
        record = self.store.get_key(self.key_hash)
        assert record is not None
        self.assertEqual(record.plan, "free")

    def test_missing_config_does_not_crash_startup(self) -> None:
        # create_app with no Stripe env at all must build a working app.
        headers = {"Authorization": f"Bearer {self.key}"}
        response = self.client.get("/v1/usage", headers=headers)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["plan"], "free")
        self.assertEqual(response.json()["run_limit"], 25)


class CheckoutEndpointTests(WebhookEndpointTestCase):
    def _client_without_price_mapping(self) -> TestClient:
        """App with billing enabled but no STRIPE_PRICE_ID_* mapping."""
        env = {
            "STRIPE_SECRET_KEY": TEST_SECRET_KEY,
            "STRIPE_WEBHOOK_SECRET": WEBHOOK_SECRET,
        }
        with patch.dict("os.environ", env):
            return TestClient(create_app(store=self.store))

    def test_checkout_session_created_with_metadata(self) -> None:
        captured = {}

        def fake_create(**kwargs):
            captured.update(kwargs)
            return type(
                "S",
                (),
                {
                    "id": "cs_test_1",
                    "url": "https://checkout.stripe.com/c/pay/test",
                },
            )()

        # Patch the SDK call the billing module makes (probe-verified
        # interception): fake_create receives the Session.create kwargs.
        with patch(
            "hosted.billing.stripe.checkout.Session.create",
            side_effect=fake_create,
        ):
            response = self.client.post(
                "/v1/billing/checkout",
                json={
                    "api_key": self.key,
                    "plan": "pro",
                    "success_url": "https://example.com/success",
                    "cancel_url": "https://example.com/cancel",
                },
            )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["mode"], "test_mode")
        self.assertEqual(response.json()["plan"], "pro")
        self.assertEqual(
            response.json()["checkout_url"], "https://checkout.stripe.com/c/pay/test"
        )
        self.assertEqual(captured["mode"], "subscription")
        self.assertEqual(
            captured["metadata"][KEY_HASH_METADATA_KEY], self.key_hash
        )
        self.assertEqual(captured["metadata"][PLAN_METADATA_KEY], "pro")
        self.assertEqual(
            captured["subscription_data"]["metadata"][KEY_HASH_METADATA_KEY],
            self.key_hash,
        )
        self.assertEqual(captured["line_items"], [{"price": "price_pro", "quantity": 1}])

    def test_checkout_requires_stripe_price_mapping(self) -> None:
        # Billing enabled but STRIPE_PRICE_ID_PRO unset → 400, no session.
        client = self._client_without_price_mapping()
        response = client.post(
            "/v1/billing/checkout",
            json={
                "api_key": self.key,
                "plan": "pro",
                "success_url": "https://example.com/success",
                "cancel_url": "https://example.com/cancel",
            },
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["detail"]["error"], "price_not_mapped")
        self.assertEqual(response.json()["detail"]["mode"], "test_mode")

    def test_checkout_with_unknown_key_is_401(self) -> None:
        response = self.client.post(
            "/v1/billing/checkout",
            json={
                "api_key": "am_does_not_exist",
                "plan": "pro",
                "success_url": "https://example.com/success",
                "cancel_url": "https://example.com/cancel",
            },
        )
        self.assertEqual(response.status_code, 401)

    def test_checkout_when_billing_disabled_is_503(self) -> None:
        client = TestClient(create_app(store=self.store))
        response = client.post(
            "/v1/billing/checkout",
            json={
                "api_key": self.key,
                "plan": "pro",
                "success_url": "https://example.com/success",
                "cancel_url": "https://example.com/cancel",
            },
        )
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.json()["detail"]["error"], "billing_disabled")
