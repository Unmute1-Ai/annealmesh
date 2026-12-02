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
from fastapi import Depends, FastAPI, HTTPException, Request
from pydantic import BaseModel, Field

from annealmesh.config import MeshConfig
from annealmesh.mesh import AnnealedMesh

from .keys import KEY_PREFIX, hash_api_key
from .plans import plan_limits, remaining_runs, reset_date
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
    if store is None and not os.getenv("STRIPE_SECRET_KEY"):
        # Stripe wiring lands in OD-2 PR3; until then keys meter at their
        # stored plan's limits. Degrade with a warning, never crash.
        logger.warning("STRIPE_SECRET_KEY not set; Stripe billing is disabled")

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
        return {"status": "ok"}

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
        )

    return app


def __getattr__(name: str):
    # PEP 562: build the default app (and its SQLite store) only when a
    # server actually asks for it — importing this module stays side-effect
    # free for tests and tooling.
    if name == "app":
        return create_app()
    raise AttributeError(name)
