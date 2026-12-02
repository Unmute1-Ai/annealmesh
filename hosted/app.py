"""Hosted metering API (OD-2 D2): auth, per-run metering, usage.

Follows ``annealmesh.api`` conventions: Pydantic models with ``Field``
constraints, ``docs_url=None``, deliberate error mapping. Runs the core
package's ``AnnealedMesh.run()`` seam from outside it — ``MeshConfig`` is
built from server-side environment only, never from user input.

Run flow (spec): hash lookup → atomic admission gate (402 quota / 429
concurrency are the only rejections) → mesh run → slot released, run counted
even when it fails upstream. Store outages fail closed with 503.
"""
from __future__ import annotations

import logging
import os
from contextlib import AbstractAsyncContextManager
from typing import Callable

import httpx
import stripe.error as stripe_error
from fastapi import Depends, FastAPI, HTTPException, Request
from pydantic import BaseModel, Field

from annealmesh.config import MeshConfig
from annealmesh.mesh import AnnealedMesh

from .billing import (
    LiveStripeKeyError,
    SignatureVerificationError,
    StripeBillingConfig,
    construct_webhook_event,
    create_checkout_session,
    load_billing_config,
    plan_change_from_event,
)
from .keys import KEY_PREFIX, hash_api_key
from .plans import PLANS, plan_limits, remaining_runs, reset_date
from .store import (
    ConcurrencyExceeded,
    KeyRecord,
    QuotaExceeded,
    SQLiteUsageStore,
    StoreUnavailable,
    UnknownKey,
    UsageStore,
)

logger = logging.getLogger("annealmesh.hosted")

MeshBuilder = Callable[[MeshConfig], AbstractAsyncContextManager]


class TaskRequest(BaseModel):
    task: str = Field(min_length=1, max_length=12_000)


class FinalistResponse(BaseModel):
    text: str
    score: float
    critique: str


class RunResponse(BaseModel):
    # Field names mirror MeshResult per spec: task, plan (the mesh plan),
    # answer, finalists.
    task: str
    plan: str
    answer: str
    finalists: list[FinalistResponse]


class UsageResponse(BaseModel):
    plan: str
    period_start: str
    reset_date: str
    runs_used: int
    run_limit: int
    runs_remaining: int
    concurrent_runs: int
    concurrency_limit: int
    #: Billing label per spec: every billing surface states test mode.
    billing: str


class CheckoutRequest(BaseModel):
    """Body for starting a test-mode checkout for an existing API key."""

    api_key: str = Field(min_length=1, max_length=256)
    plan: str = Field(min_length=1, max_length=32)
    success_url: str = Field(min_length=1, max_length=2048)
    cancel_url: str = Field(min_length=1, max_length=2048)


def bearer_key_hash(request: Request) -> str:
    """Hash the Bearer API key from the request; 401 on a missing/malformed one."""
    header = request.headers.get("Authorization", "")
    scheme, _, token = header.partition(" ")
    token = token.strip()
    if scheme.lower() != "bearer" or not token.startswith(KEY_PREFIX):
        raise HTTPException(
            status_code=401, detail="Provide a Bearer API key (am_...)"
        )
    return hash_api_key(token)


def _require_key(store: UsageStore, key_hash: str) -> KeyRecord:
    try:
        record = store.get_key(key_hash)
    except StoreUnavailable as error:
        raise HTTPException(status_code=503, detail=str(error)) from error
    if record is None or record.revoked_at is not None:
        raise HTTPException(
            status_code=401, detail="Unknown or revoked API key"
        )
    return record


def _default_mesh(config: MeshConfig) -> AnnealedMesh:
    return AnnealedMesh(config)


def create_app(
    store: UsageStore | None = None,
    mesh_builder: MeshBuilder | None = None,
) -> FastAPI:
    """Build the hosted API over an injected store and mesh factory."""
    build_mesh = mesh_builder or _default_mesh
    usage_store = store or SQLiteUsageStore(os.getenv("HOSTED_DB_PATH", "hosted.db"))
    try:
        billing_config = load_billing_config()
    except LiveStripeKeyError as error:
        # A live-mode key is a configuration error the operator must fix:
        # degrade to Free-tier limits (never crash) but log it loudly.
        logger.error("Stripe configuration rejected: %s", error)
        billing_config = StripeBillingConfig(
            enabled=False,
            secret_key=None,
            webhook_secret=None,
            price_ids={},
            disabled_reason=str(error),
        )
    if billing_config.enabled:
        logger.info(
            "Stripe billing enabled (TEST MODE): %d plan price(s) mapped",
            len(billing_config.price_ids),
        )
    else:
        # Degrade, never crash (spec AC-3.3): Free-tier limits apply.
        logger.warning("Stripe disabled: %s", billing_config.disabled_reason)

    app = FastAPI(
        title="AnnealMesh Hosted API",
        version="1.0.0",
        docs_url=None,
        redoc_url=None,
    )

    def admit(key_hash: str, record: KeyRecord) -> KeyRecord:
        """Take one run through the atomic gate (quota + concurrency slot)."""
        limits = plan_limits(record.plan)
        try:
            return usage_store.admit_run(
                key_hash, limits.effective_run_limit, limits.concurrency_limit
            )
        except StoreUnavailable as error:
            # Fail closed: never let a run through unmeasured.
            raise HTTPException(status_code=503, detail=str(error)) from error
        except UnknownKey as error:
            raise HTTPException(
                status_code=401, detail="Unknown API key"
            ) from error
        except QuotaExceeded as error:
            raise HTTPException(
                status_code=402,
                detail={
                    "error": "quota_exceeded",
                    "plan": error.plan,
                    "run_limit": limits.effective_run_limit,
                    "runs_remaining": 0,
                    "reset_date": reset_date(error.period_start).isoformat(),
                },
            ) from error
        except ConcurrencyExceeded as error:
            raise HTTPException(
                status_code=429,
                detail={
                    "error": "concurrency_limit_reached",
                    "plan": record.plan,
                    "concurrency_limit": limits.concurrency_limit,
                },
                headers={
                    "Retry-After": str(ConcurrencyExceeded.retry_after_seconds)
                },
            ) from error

    @app.get("/health")
    async def health() -> dict[str, str]:
        # /health is a liveness probe; its shape is pinned by existing
        # tests. Billing mode is surfaced on /v1/usage instead.
        return {"status": "ok"}

    @app.post("/v1/billing/checkout")
    async def billing_checkout(request: CheckoutRequest) -> dict[str, str]:
        """Create a Stripe TEST-MODE Checkout Session for one API key.

        The key is presented in full and hashed here, mirroring the Bearer
        flow: the store never sees plaintext. Returns the Stripe-hosted URL
        to redirect the customer to, or 503 when billing is disabled and
        400 when the plan has no price mapped (run hosted.stripe_seed).
        """
        if not billing_config.enabled or billing_config.secret_key is None:
            raise HTTPException(
                status_code=503,
                detail={
                    "error": "billing_disabled",
                    "mode": "disabled",
                    "detail": billing_config.disabled_reason,
                },
            )
        record = _require_key(usage_store, hash_api_key(request.api_key))
        if record.revoked_at is not None:
            raise HTTPException(status_code=401, detail="Unknown or revoked API key")
        plan = request.plan
        price_id = billing_config.price_ids.get(plan, "")
        if not price_id:
            raise HTTPException(
                status_code=400,
                detail={
                    "error": "price_not_mapped",
                    "mode": "test_mode",
                    "plan": plan,
                    "detail": (
                        "No Stripe price id for this plan; set "
                        f"STRIPE_PRICE_ID_{plan.upper()} or run "
                        "python -m hosted.stripe_seed"
                    ),
                },
            )
        try:
            session = create_checkout_session(
                secret_key=billing_config.secret_key,
                price_id=price_id,
                key_hash=record.key_hash,
                plan=plan,
                success_url=request.success_url,
                cancel_url=request.cancel_url,
            )
        except stripe_error.StripeError as error:
            logger.warning("Checkout session creation failed: %s", error)
            raise HTTPException(
                status_code=502,
                detail={"error": "stripe_unavailable", "mode": "test_mode"},
            ) from error
        return {
            "checkout_url": session.url or "",
            "session_id": session.id,
            "mode": "test_mode",
            "plan": plan,
        }

    @app.post("/v1/billing/webhook")
    async def billing_webhook(request: Request) -> dict[str, str | bool]:
        """Receive Stripe webhooks (test mode) with signature verification.

        A bad or missing signature is a 400 with no plan change (spec
        AC-3.2). A verified event maps to at most one plan change; events
        that resolve to nothing return ok without touching the store.
        """
        payload = await request.body()
        sig_header = request.headers.get("Stripe-Signature", "")
        if not billing_config.enabled:
            # Unconfigured billing cannot verify anything; do not 500. Read
            # the body, reject unsigned input, and keep serving Free limits.
            raise HTTPException(
                status_code=503,
                detail={"error": "billing_disabled", "mode": "disabled"},
            )
        webhook_secret = billing_config.webhook_secret
        if not webhook_secret:
            logger.warning(
                "STRIPE_WEBHOOK_SECRET is not set; webhook events cannot be "
                "verified and are refused"
            )
            raise HTTPException(
                status_code=503,
                detail={"error": "webhook_secret_missing", "mode": "test_mode"},
            )
        try:
            event = construct_webhook_event(payload, sig_header, webhook_secret)
        except (SignatureVerificationError, ValueError) as error:
            # Bad/missing signature or unparsable body: no plan change.
            logger.warning("Webhook signature verification failed: %s", error)
            raise HTTPException(
                status_code=400,
                detail={"error": "invalid_signature", "mode": "test_mode"},
            ) from error

        change = plan_change_from_event(event, billing_config.price_ids)
        if change is None:
            return {"received": True, "plan_changed": False, "mode": "test_mode"}
        key_hash, plan = change
        try:
            record = usage_store.get_key(key_hash)
            if record is None:
                logger.warning(
                    "Webhook for unknown key hash %s; ignored", key_hash
                )
                return {"received": True, "plan_changed": False, "mode": "test_mode"}
            if record.revoked_at is not None:
                logger.warning(
                    "Webhook for revoked key hash %s; ignored", key_hash
                )
                return {"received": True, "plan_changed": False, "mode": "test_mode"}
            if record.plan != plan:
                usage_store.set_plan(key_hash, plan)
                logger.info(
                    "Plan changed for key hash %s: %s -> %s (webhook, test mode)",
                    key_hash,
                    record.plan,
                    plan,
                )
        except StoreUnavailable as error:
            # Fail closed on store outages: the event is not lost — Stripe
            # retries on non-2xx.
            logger.error("Usage store unavailable for webhook: %s", error)
            raise HTTPException(status_code=503, detail=str(error)) from error
        return {"received": True, "plan_changed": True, "mode": "test_mode"}

    @app.post("/v1/run", response_model=RunResponse)
    async def run(
        request: TaskRequest, key_hash: str = Depends(bearer_key_hash)
    ) -> RunResponse:
        record = _require_key(usage_store, key_hash)
        try:
            # Server-side env only — never user input. Checked before metering
            # so a misconfigured service meters nothing.
            config = MeshConfig.load()
        except (ValueError, RuntimeError) as error:
            raise HTTPException(
                status_code=503,
                detail=f"Hosted service is misconfigured: {error}",
            ) from error

        record = admit(key_hash, record)
        try:
            async with build_mesh(config) as mesh:
                result = await mesh.run(request.task)
        except (ValueError, RuntimeError, httpx.HTTPError) as error:
            # Same taxonomy as annealmesh.api: upstream failures map to 502.
            # The run still meters — admission already counted it.
            raise HTTPException(status_code=502, detail=str(error)) from error
        finally:
            try:
                usage_store.release_slot(key_hash)
            except StoreUnavailable:
                logger.exception(
                    "Failed to release concurrency slot for key %s", key_hash
                )
        return RunResponse(
            task=result.task,
            plan=result.plan,
            answer=result.answer,
            finalists=[
                FinalistResponse(
                    text=item.text, score=item.score, critique=item.critique
                )
                for item in result.finalists
            ],
        )

    @app.get("/v1/usage", response_model=UsageResponse)
    async def usage(key_hash: str = Depends(bearer_key_hash)) -> UsageResponse:
        record = _require_key(usage_store, key_hash)
        limits = plan_limits(record.plan)
        return UsageResponse(
            plan=record.plan,
            period_start=record.period_start,
            reset_date=reset_date(record.period_start).isoformat(),
            runs_used=record.monthly_run_count,
            run_limit=limits.effective_run_limit,
            runs_remaining=remaining_runs(
                record.monthly_run_count, limits.effective_run_limit
            ),
            concurrent_runs=record.concurrent_runs,
            concurrency_limit=limits.concurrency_limit,
            billing=(
                "test_mode" if billing_config.enabled else "disabled"
            ),
        )

    return app


def __getattr__(name: str):
    # PEP 562: build the default app (and its SQLite store) only when a
    # server actually asks for it — importing this module stays side-effect
    # free for tests and tooling.
    if name == "app":
        return create_app()
    raise AttributeError(name)
