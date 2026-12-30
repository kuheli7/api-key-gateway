# API-key gateway

This gateway controls who can request dummy quotes and how often. nginx spreads requests across 3 FastAPI instances. They share Redis for limits and Postgres 15 for organizations, plans, keys and usage.

## Run it

Run from the repository root with Docker Compose.

```bash
docker compose up -d --build --wait
```

The gateway is at http://localhost:8000. FastAPI's interactive docs are at [`/docs`](http://localhost:8000/docs).

## Try it

Run the first command, then paste `api_key` into the `KEY` line. An empty body creates a new organization on `standard`.
The full key appears only once. On Windows, use Git Bash.

```bash
curl -X POST http://localhost:8000/admin/keys -H "X-Admin-Token: dev-admin-token"
KEY=qk_...   # paste api_key from the answer
curl -i "http://localhost:8000/v1/quote?symbol=ACME" -H "X-API-Key: $KEY"
curl http://localhost:8000/usage -H "X-API-Key: $KEY"
```

## Endpoints

Operators send `X-Admin-Token`. Customers send `X-API-Key` or `Authorization: Bearer <key>`.

Method and path | Who | What it does
---|---|---
`GET /healthz` | Anyone | Shows which instance answered.
`GET /v1/quote` | Customer | Returns a quote. `symbol` defaults to `ACME`.
`GET /usage` | Customer for own org, operator with `org_id` | Shows this month's usage by key, remaining allowance and daily or hourly history.
`POST /admin/keys` | Operator | Issues a key for a new or existing org.
`POST /admin/keys/{key_id}/rotate` | Operator | Replaces a key with a grace period.
`POST /admin/keys/{key_id}/revoke` | Operator | Disables one key.
`POST /admin/orgs` | Operator | Creates a named org without keys.
`GET /admin/orgs/{org_id}` | Operator | Lists the org's plan and keys without secrets.
`PUT /admin/orgs/{org_id}/plan` | Operator | Switches plans and keeps this month's usage.
`GET /admin/plans` | Operator | Lists plans and limits.
`POST /admin/plans` | Operator | Creates a plan.
`PATCH /admin/plans/{name}` | Operator | Changes limits for every org on the plan.

## Limits

An org's keys share these limits.

Plan | Tokens per second | Burst | Quotes per UTC month
---|---:|---:|---:
free | 5 | 10 | 1,000
standard | 20 | 40 | 100,000
pro | 100 | 200 | 2,000,000

HTTP `429` means an empty bucket (`rate_limited`) or an exhausted allowance (`monthly_quota_exceeded`). `Retry-After` gives the wait in seconds, rounded up.

## Rotate a key

The old key works for 24 hours by default. Use `grace_seconds` to choose a period from 0 to 7 days. Revocation stops the key immediately.

## Tests

Use Python 3.11.

```bash
python -m venv .venv
source .venv/bin/activate  # On Windows use source .venv/Scripts/activate
pip install -e ".[dev]"
```

Unit tests need only the databases.

```bash
docker compose up -d --wait postgres redis
pytest
```

G1–G3 need the full stack and interrupt running containers.

```bash
docker compose up -d --build --wait
pytest guarantees
```

CI also checks style, formatting and types.

```bash
ruff check .
ruff format --check .
mypy
```

Start G4 by hand on GitHub with `gh workflow run load.yml`.

Guarantee | Test
---|---
G1 Shared limits across instances | `guarantees/test_g1_limits.py`
G2 No usable keys in a dump | `guarantees/test_g2_dump.py`
G3 Usage across restarts and retries | `guarantees/test_g3_usage.py`
G4 Target p95 under 10 ms at 200 rps | `guarantees/g4_overhead.py`

## Settings

Variable | Purpose
---|---
`APP_ENV` | Only `dev` enables development settings.
`ADMIN_TOKEN` | Required shared operator token.
`KEY_PEPPER` | Required HMAC secret for API keys.
`DATABASE_URL` | Postgres connection URL, default host port `5434`.
`REDIS_URL` | Redis connection URL, default `redis://localhost:6380/0`.
`DEBUG_TIMING` | Set to `1` for `Server-Timing` on successful quotes.

Outside `APP_ENV=dev`, the app refuses to start with either development secret from `docker-compose.yml`.

## Good to know

After a rebuild or `--scale api=N`, run `docker compose restart nginx` and give it a second or two. nginx looks up instances only at startup.

Postgres, Redis, the API instances and nginx restart after a crash unless manually stopped. `docker compose down` keeps Postgres data in a named volume. `docker compose down -v` deletes it.

## More

- [DESIGN.md](DESIGN.md) explains the design choices.
- [LIMITATIONS.md](LIMITATIONS.md) covers failure cases.
- [PERF.md](PERF.md) compares load tests.
- [TASK.md](TASK.md) contains the brief.
