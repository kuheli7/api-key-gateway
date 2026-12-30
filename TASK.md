# The task (Task 2 from the catalogue), the plan, and where each requirement is met

## The brief (verbatim)

A small data company sells a read-only quotes API (any dummy data) to developers. Build the service that controls who can call it and how much.

**It must let**
- Operators create organizations and API keys. Each organization is on a plan.
- Developers call the API with a key.
- Plans enforce a short-term rate limit and a monthly allowance. Going over returns a clear response telling the client when to retry.
- Operators rotate and revoke keys. Rotation must not break a customer's running systems.
- Operators and customers see usage over time and what is left this month.
- Operators change a plan.
- The service runs as several instances behind a load balancer.

**Guarantees (you prove these)**
- Limits are correct with several instances running.
- A stolen database dump reveals no usable keys.
- Reported usage matches requests actually served, even across restarts and retries.
- Limiter overhead stays under 10ms p95 at 200 rps. Show measurements, then fix one real bottleneck you found and re-measure.

**Fixed contract (our tests call these):** `GET /v1/quote` (protected), an admin endpoint to create a key, `GET /usage`. Everything else is your design.

**Stack:** Python 3.11, FastAPI, SQLAlchemy 2 + Alembic, Postgres 15, Redis, pytest, ruff and mypy clean (no inline suppressions), everything runs with `docker compose up`.

**Deliverables**
- DESIGN.md by end of week 1: assumptions, open questions you would ask the client, and alternatives you rejected. It is reviewed before you build further.
- Your own tests that prove each guarantee above.
- A README and a CI workflow.
- LIMITATIONS.md: how the system can still fail.
- A live walkthrough at the end where you change something on the spot.

**Rules**
- The brief is intentionally incomplete. Where it is silent or contradicts itself, decide, write it down and apply it consistently.
- Expect one requirement change mid-month.
- You may use AI tools, but you must be able to explain and modify any line live.

## Plan by week (Mon-Fri, 4 hours a day)

Started Wed 2 Dec 2026, due Sat 2 Jan 2027. The Glynac CTF also starts on 7 Dec.

**Week 1 (Wed 2 - Fri 4 Dec): design**
- [x] Save the brief (this file) and draft `DESIGN.md`.
- [x] Read `DESIGN.md`, change anything I can't defend, push it to GitHub and send it to the mentor with the open questions (5 Dec).

**Week 2 (Mon 7 - Fri 11 Dec): skeleton, then the start of the core**
- [x] Skeleton, with no business logic: `pyproject.toml` (ruff, mypy, pytest), Dockerfile, compose (Postgres, Redis, 3 API instances, nginx), Alembic, `/healthz`, CI.
- [x] Apply the review feedback to `DESIGN.md` (review received and applied 16 Dec).
- [x] Migration: `plans`, `orgs`, `api_keys`, `usage_events`, with seeded plans.
- [x] Key create and verify, `POST /admin/keys`, key check on `/v1/quote`.

**Week 3 (Mon 14 - Fri 18 Dec): design review, then the code it affects**
- [x] Design review received and applied (16 Dec).
- [x] Startup refuses missing secrets and the compose dev values outside `APP_ENV=dev` (17 Dec).
- [x] nginx keepalive and timeouts; no query strings in access logs (18 Dec).

**Deadline: Sat 2 Jan 2027** (confirmed 22 Dec). Re-planned on 22 Dec: everything the brief requires stays; the extras below are cut to fit and will be listed in `LIMITATIONS.md` as designed but not built. 25 Dec and 1 Jan are kept free as buffer.

**Week 4 (Tue 22 - Thu 24 Dec): the core**
- [x] One error shape for every response, with a server-made request id (22 Dec).
- [x] Redis limiter: one Lua script for the token bucket and the month count, the 429 responses with `Retry-After`, the `RateLimit-*` and `X-Quota-*` headers, the safe give-back, the one-at-a-time counter rebuild, key expiry, `noeviction` and no snapshots (22 Dec, a day early).
- [x] The app's own 3 s limit, the Postgres timeouts, and `503` when Postgres is down (23 Dec).
- [x] Usage write (`admitted_at`, server-made `request_id`, retry when the commit reply is lost) (23 Dec).
- [x] `GET /usage`: this month, per key, and by day or hour for a chosen period (24 Dec).

**Week 5 (Mon 28 - Thu 31 Dec): lifecycle, proof, finish**
- [x] Rotate, revoke, move an org to another plan, edit a plan (26 Dec, two days early).
- [x] Guarantee tests against the real stack, also in CI: limits with 3 instances, database dump, usage across restarts and retries (26 Dec). They found four bugs, now fixed: the migration could start before a new Postgres was ready, `500` instead of `503` while Postgres restarts, nginx dropping healthy instances for 10 s, and the 3 s limit cutting off an answer already being sent.
- [x] Keys and secrets masked in the logs (DESIGN.md 2.2) (26 Dec).
- [x] Load script at 200 rps, time per step, and a baseline on three GitHub machines, in `PERF.md` (28 Dec, two days early).
- [x] Bottleneck fixed: one trip to Postgres instead of three for the key check and the usage write. Before and after measured on the same machine, `PERF.md` finished (29 Dec).
- [x] `LIMITATIONS.md` (27 Dec, four days early). Writing it turned up one more bug, now fixed: if the 3 s ran out during the retry of the usage write, a request that may have been counted was answered `unavailable` ("not counted").
- [x] `README.md`, `WALKTHROUGH.md` with three live changes to rehearse (30 Dec).
- [x] Three known problems fixed: crashed containers start again, the database survives `docker compose down`, and a zero character in operator input answers `422` instead of `500` (30 Dec).

**Sat 2 Jan: final check (ruff, mypy, tests, CI, this checklist) and submit.**

If the mid-month requirement change arrives, it comes first.

**Cut to fit (designed in DESIGN.md, not built; listed in LIMITATIONS.md)**
- `pepper_version` and `KEY_PEPPERS`: one pepper only, so changing it means re-issuing keys.
- `GET /metrics` and JSON request logs (nginx's access log stays).
- JSON bodies for nginx's own `502`/`504`.
- The 5 s key cache: not needed, G4 holds without it, and revoking a key works at once.

## Checklist

| Requirement | Status | Where |
|---|---|---|
| Operators create orgs and keys; each org on a plan | Done | `app/admin.py`, `tests/test_admin_keys.py`, `tests/test_admin_orgs_plans.py` |
| Developers call the API with a key | Done | `app/auth.py`, `tests/test_quote.py` |
| Short-term rate limit and monthly allowance; clear 429 with when to retry | Done | `app/limiter.py`, `tests/test_limiter.py` |
| Rotate without breaking clients; revoke | Done | `app/admin.py`, `tests/test_lifecycle.py` |
| Usage over time and what is left this month | Done | `app/usage_api.py`, `tests/test_usage_api.py` |
| Operators change a plan | Done | `app/admin.py`, `tests/test_lifecycle.py` |
| Several instances behind a load balancer | Done | `docker-compose.yml`, `nginx/nginx.conf` |
| Guarantee: limits correct with several instances | Done, tested | `guarantees/test_g1_limits.py` |
| Guarantee: database dump reveals no usable keys | Done, tested | `guarantees/test_g2_dump.py` |
| Guarantee: reported usage = requests served | Done, tested | `guarantees/test_g3_usage.py` |
| Guarantee: overhead under 10 ms p95 at 200 rps; one bottleneck fixed | Done: p95 2.1 to 4.4 ms; not on a machine with a slow disk | `PERF.md`, `guarantees/g4_overhead.py` |
| Fixed contract (`/v1/quote`, create-key, `/usage`) | Done | `DESIGN.md` section 4, `app/` |
| Stack, ruff and mypy clean, `docker compose up` | Done; CI runs ruff, mypy, pytest and the guarantee tests | `pyproject.toml`, `docker-compose.yml`, `.github/workflows/ci.yml` |
| DESIGN.md (assumptions, open questions, rejected alternatives) | Reviewed; changes applied 16 Dec | `DESIGN.md` sections 5, 6, 7, 8 |
| Tests proving each guarantee | Done; G4 (speed) runs by hand with `load.yml`, because it depends on the machine | `guarantees/`, `tests/` |
| README, CI workflow | Done | `README.md`, `.github/workflows/ci.yml` |
| LIMITATIONS.md | Done | `LIMITATIONS.md` |
| Live walkthrough with an on-the-spot change | Notes ready; the walkthrough itself to do | `WALKTHROUGH.md` |
| Mid-month requirement change | Not received yet | |
