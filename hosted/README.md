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
request bodies carry just the task text.

## Billing (Stripe TEST MODE)

Stripe integration is test-mode only: configuration validation rejects
live-mode secret keys (`sk_live_...`) outright, and every billing surface
labels its mode. Billing reads plan limits from the same plan table the
metering gate uses (`hosted/plans.py`), so tiers, metering, and billing
cannot drift.

```bash
# 1. Seed the three test-mode products/prices (Free $0, Pro $19, Team $99).
export STRIPE_SECRET_KEY=sk_test_...
python -m hosted.stripe_seed

# 2. Map the seeded price ids and the webhook signing secret.
export STRIPE_PRICE_ID_PRO=price_...      # from the seed output
export STRIPE_PRICE_ID_TEAM=price_...
export STRIPE_WEBHOOK_SECRET=whsec_...    # from the Stripe dashboard

# 3. Point a Stripe test webhook at the service:
#    POST /v1/billing/webhook
#    events: checkout.session.completed,
#            customer.subscription.updated, customer.subscription.deleted
```

Missing or malformed Stripe config degrades to Free-tier limits with a
startup warning — the service never crashes on billing config. With billing
enabled, `GET /v1/usage` reports `"billing": "test_mode"` and checkout is
started with `POST /v1/billing/checkout` (api key, plan, success/cancel
URLs). A webhook whose signature does not verify returns `400` and changes
no plan.

## Endpoints

- `POST /v1/run` — metered mesh run. Bearer key required.
- `GET /v1/usage` — current period usage, plan limits, concurrency in use.
- `GET /health` — liveness.

Responses: `401` unknown/revoked/malformed key · `402` monthly run limit
reached (plan + reset date) · `429` concurrency cap reached (with
`Retry-After`) · `502` upstream provider failure (still metered) · `503`
usage-store outage (fail closed — an unmeasured run is unbilled revenue).

Billing: `POST /v1/billing/checkout` (test-mode checkout session) ·
`POST /v1/billing/webhook` (signature-verified plan changes).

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
