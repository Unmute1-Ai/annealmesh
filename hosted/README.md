# AnnealMesh Hosted API

Metered hosted access to the AnnealMesh reasoning harness (OD-2 D2). This
service wraps `AnnealedMesh.run()` from outside the core package — the
algorithm core is untouched.

## Run

```bash
pip install -r hosted/requirements.txt
export HERMES_BASE_URL=... HERMES_API_KEY=... HERMES_MODEL=...
export HOSTED_DB_PATH=/var/lib/annealmesh/hosted.db
uvicorn hosted.app:app --host 127.0.0.1 --port 8080
```

`MeshConfig` is built from server-side environment only (`MeshConfig.load()`);
request bodies carry just the task text. Stripe billing (test mode) lands in
OD-2 PR3; until then a missing Stripe config logs a warning and changes
nothing about metering.

## Endpoints

- `POST /v1/run` — metered mesh run. Bearer key required.
- `GET /v1/usage` — current period usage, plan limits, concurrency in use.
- `GET /health` — liveness.

Responses: `401` unknown/revoked/malformed key · `402` monthly run limit
reached (plan + reset date) · `429` concurrency cap reached (with
`Retry-After`) · `502` upstream provider failure (still metered) · `503`
usage-store outage (fail closed — an unmeasured run is unbilled revenue).

## Admin: minting keys

No self-serve signup. Keys are minted by an operator; the plaintext key is
printed once and only its SHA-256 hash is stored.

```bash
python -m hosted.keys_cli mint --plan pro --db /var/lib/annealmesh/hosted.db
python -m hosted.keys_cli revoke --key am_... --db /var/lib/annealmesh/hosted.db
python -m hosted.keys_cli show   --key am_... --db /var/lib/annealmesh/hosted.db
```

## Plan limits

One table, `hosted/plans.py`, is the single source of truth for both
metering enforcement and the Stripe seed script:

| Plan | Runs / mo | Concurrent runs |
|---|---|---|
| Free | 25 | 1 |
| Pro | 500 | 3 |
| Team | unlimited (10,000 internal guardrail) | 10 |

Counters reset on the UTC month boundary.
