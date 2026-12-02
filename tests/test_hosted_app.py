"""Hosted API tests (AC-2.1, AC-2.2, AC-2.3): auth, metering, usage.

Runs the FastAPI app against an in-memory-ish SQLite store and a fake mesh so
no network is touched. The real ``MeshConfig.load()`` env path is exercised
in the misconfiguration test (503 before metering).
"""
import asyncio
import os
import tempfile
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from hosted.app import create_app
from hosted.keys import generate_api_key, hash_api_key
from hosted.store import SQLiteUsageStore
from annealmesh.mesh import Candidate, MeshResult

# Minimal server-side provider settings: MeshConfig.load() must pass so the
# run endpoint reaches the admission gate. clear=True proves config comes
# from server env only, never from request bodies.
SERVER_ENV = {
    "HERMES_BASE_URL": "http://judge/v1",
    "HERMES_API_KEY": "server-side-key",
    "HERMES_MODEL": "judge",
    "NEMOTRON_BASE_URL": "http://worker/v1",
    "NEMOTRON_API_KEY": "server-side-key",
    "NEMOTRON_MODEL": "worker",
}


@contextmanager
def server_env(**extra: str):
    values = dict(SERVER_ENV)
    values.update(extra)
    with patch.dict(os.environ, values, clear=True):
        yield


class FakeMesh:
    """Stands in for AnnealedMesh; records configs, can fail or block."""

    configs: list = []
    outcome: Exception | None = None
    started: object = None
    gate: object = None

    def __init__(self, config) -> None:
        type(self).configs.append(config)

    async def __aenter__(self) -> "FakeMesh":
        return self

    async def __aexit__(self, *_: object) -> None:
        return None

    async def run(self, task: str) -> MeshResult:
        if self.started is not None:
            self.started.set()  # slot is held; the caller can race us now
        if self.gate is not None:
            await self.gate.wait()
        if self.outcome is not None:
            raise self.outcome
        return MeshResult(
            task=task,
            plan="mesh plan text",
            answer="final answer",
            finalists=[Candidate("best candidate", 90.0, "critique")],
        )


class HostedAppTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db_path = str(Path(self.tmp.name) / "usage.db")
        self.store = SQLiteUsageStore(self.db_path)
        self.addCleanup(self.store.close)
        FakeMesh.configs = []
        FakeMesh.outcome = None
        FakeMesh.started = None
        FakeMesh.gate = None
        self.client = TestClient(
            create_app(store=self.store, mesh_builder=FakeMesh)
        )

    def mint(self, plan: str = "free") -> str:
        key = generate_api_key()
        self.store.create_key(hash_api_key(key), plan)
        return key

    def post_run(self, key: str | None = None, json: dict | None = None):
        headers = {"Authorization": f"Bearer {key}"} if key else {}
        payload = {"task": "Write a haiku about annealing"} if json is None else json
        return self.client.post("/v1/run", json=payload, headers=headers)


class HealthTests(HostedAppTestCase):
    def test_health_ok(self) -> None:
        response = self.client.get("/health")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"status": "ok"})


class AuthTests(HostedAppTestCase):
    def test_valid_key_is_accepted(self) -> None:
        key = self.mint("free")
        with server_env():
            response = self.post_run(key)
        self.assertEqual(response.status_code, 200)

    def test_unknown_key_is_unauthorized(self) -> None:
        with server_env():
            response = self.post_run(generate_api_key())
        self.assertEqual(response.status_code, 401)

    def test_revoked_key_is_unauthorized(self) -> None:
        key = self.mint()
        self.store.revoke_key(hash_api_key(key))
        with server_env():
            response = self.post_run(key)
        self.assertEqual(response.status_code, 401)

    def test_missing_or_malformed_key_is_unauthorized(self) -> None:
        with server_env():
            no_header = self.post_run(None)
            wrong_prefix = self.client.post(
                "/v1/run",
                json={"task": "x"},
                headers={"Authorization": "Bearer sk-not-ours"},
            )
            wrong_scheme = self.client.post(
                "/v1/run",
                json={"task": "x"},
                headers={"Authorization": "Basic am_abc"},
            )
        self.assertEqual(no_header.status_code, 401)
        self.assertEqual(wrong_prefix.status_code, 401)
        self.assertEqual(wrong_scheme.status_code, 401)


class RunMeteringTests(HostedAppTestCase):
    def test_run_returns_mesh_result_fields_and_meters(self) -> None:
        key = self.mint("pro")
        with server_env():
            response = self.post_run(key)
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(
            sorted(body), ["answer", "finalists", "plan", "task"]
        )
        self.assertEqual(body["answer"], "final answer")
        self.assertEqual(body["finalists"][0]["text"], "best candidate")
        record = self.store.get_key(hash_api_key(key))
        assert record is not None
        self.assertEqual(record.monthly_run_count, 1)
        self.assertEqual(record.concurrent_runs, 0)

    def test_failed_upstream_run_still_meters_and_releases_slot(self) -> None:
        key = self.mint()
        FakeMesh.outcome = RuntimeError("provider exploded")
        with server_env():
            response = self.post_run(key)
        self.assertEqual(response.status_code, 502)
        record = self.store.get_key(hash_api_key(key))
        assert record is not None
        self.assertEqual(record.monthly_run_count, 1)
        self.assertEqual(record.concurrent_runs, 0)

    def test_quota_reached_returns_402_with_plan_and_reset(self) -> None:
        from hosted.plans import reset_date

        key = self.mint("free")  # Free: 25 runs / month
        for _ in range(25):
            self.store.admit_run(hash_api_key(key), 25, 1)
            self.store.release_slot(hash_api_key(key))
        with server_env():
            response = self.post_run(key)
        self.assertEqual(response.status_code, 402)
        detail = response.json()["detail"]
        self.assertEqual(detail["error"], "quota_exceeded")
        self.assertEqual(detail["plan"], "free")
        self.assertEqual(detail["runs_remaining"], 0)
        self.assertEqual(detail["reset_date"], reset_date(
            self.store.get_key(hash_api_key(key)).period_start  # type: ignore[union-attr]
        ).isoformat())
        record = self.store.get_key(hash_api_key(key))
        assert record is not None
        self.assertEqual(record.monthly_run_count, 25)

    def test_concurrency_cap_returns_429_with_retry_hint(self) -> None:
        key = self.mint("free")  # Free: 1 concurrent run

        async def scenario() -> None:
            import httpx

            started = asyncio.Event()
            gate = asyncio.Event()
            FakeMesh.started = started
            FakeMesh.gate = gate

            transport = httpx.ASGITransport(app=self.client.app)
            async with httpx.AsyncClient(
                transport=transport, base_url="http://test"
            ) as http:
                headers = {"Authorization": f"Bearer {key}"}
                payload = {"task": "slow task"}
                held = asyncio.ensure_future(
                    http.post("/v1/run", json=payload, headers=headers)
                )
                # Deterministic interleaving: wait until the first request
                # holds the slot, then race the second against the cap.
                await started.wait()
                second = await http.post("/v1/run", json=payload, headers=headers)
                gate.set()
                first = await held

            self.assertEqual(first.status_code, 200)
            self.assertEqual(second.status_code, 429)
            self.assertEqual(second.headers["retry-after"], "60")
            detail = second.json()["detail"]
            self.assertEqual(detail["error"], "concurrency_limit_reached")
            self.assertEqual(detail["plan"], "free")
            self.assertEqual(detail["concurrency_limit"], 1)

        with server_env():
            asyncio.run(scenario())
        record = self.store.get_key(hash_api_key(key))
        assert record is not None
        self.assertEqual(record.monthly_run_count, 1)
        self.assertEqual(record.concurrent_runs, 0)

    def test_misconfigured_service_fails_before_metering(self) -> None:
        key = self.mint()
        with patch.dict(os.environ, {}, clear=True):
            response = self.post_run(key)
        self.assertEqual(response.status_code, 503)
        record = self.store.get_key(hash_api_key(key))
        assert record is not None
        self.assertEqual(record.monthly_run_count, 0)

    def test_request_body_cannot_inject_provider_config(self) -> None:
        key = self.mint()
        injected = {
            "task": "Write a haiku about annealing",
            "HERMES_API_KEY": "attacker-key",
            "HERMES_BASE_URL": "http://attacker/v1",
            "width": "9",
        }
        with server_env():
            response = self.post_run(key, json=injected)
        self.assertEqual(response.status_code, 200)
        config = FakeMesh.configs[-1]
        self.assertEqual(config.hermes.api_key, "server-side-key")
        self.assertEqual(config.hermes.base_url, "http://judge/v1")

    def test_store_outage_fails_closed_with_503(self) -> None:
        key = self.mint()
        self.store.close()
        with server_env():
            response = self.post_run(key)
        self.assertEqual(response.status_code, 503)


class NoPlaintextKeyTests(HostedAppTestCase):
    def test_store_dump_contains_no_plaintext_key(self) -> None:
        key = self.mint("pro")
        with server_env():
            self.post_run(key)
        raw = Path(self.db_path).read_bytes()
        self.assertNotIn(b"am_", raw)
        self.assertNotIn(key.encode(), raw)


class UsageTests(HostedAppTestCase):
    def test_usage_fields(self) -> None:
        key = self.mint("pro")
        with server_env():
            self.post_run(key)
            response = self.client.get(
                "/v1/usage", headers={"Authorization": f"Bearer {key}"}
            )
        self.assertEqual(response.status_code, 200)
        usage = response.json()
        from hosted.store import current_period

        self.assertEqual(usage["plan"], "pro")
        self.assertEqual(usage["period_start"], current_period())
        self.assertEqual(usage["runs_used"], 1)
        self.assertEqual(usage["run_limit"], 500)
        self.assertEqual(usage["runs_remaining"], 499)
        self.assertEqual(usage["concurrent_runs"], 0)
        self.assertEqual(usage["concurrency_limit"], 3)
        self.assertTrue(usage["reset_date"].endswith("-01"))

    def test_usage_requires_valid_key(self) -> None:
        with server_env():
            unknown = self.client.get(
                "/v1/usage", headers={"Authorization": f"Bearer {generate_api_key()}"}
            )
            missing = self.client.get("/v1/usage")
        self.assertEqual(unknown.status_code, 401)
        self.assertEqual(missing.status_code, 401)


if __name__ == "__main__":
    unittest.main()
