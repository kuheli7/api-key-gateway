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

Started Wed 2 Dec 2026. The Glynac CTF also starts on 7 Dec. 25 Dec and 1 Jan are probably holidays (check with the mentor), so the build is front-loaded.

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
- [ ] nginx keepalive and timeouts; no query strings in access logs (18 Dec).

The rest was re-dated on 17 Dec, because the design review came in week 3 and the limiter work moved back. Dates from 4 Jan are to be confirmed with the mentor.

**Week 4 (Mon 21 - Thu 24 Dec): finish the review changes, start the limiter**
- [ ] One error shape for every response (DESIGN.md section 4.4).
- [ ] `pepper_version` migration; `KEY_PEPPERS` and `KEY_PEPPER_VERSION`.
- [ ] Redis limiter (one Lua script), the 429 responses and the `RateLimit-*` and `X-Quota-*` headers.

**Week 5 (Mon 28 - Thu 31 Dec): usage and the key lifecycle**
- [ ] Usage write and `GET /usage`.
- [ ] Rotate, revoke, plan change, and the 5 s key cache.

**Week 6 (Mon 4 - Fri 8 Jan): prove the guarantees**
- [ ] Guarantee tests: limits with 3 instances, database dump, usage across restarts and retries.
- [ ] Requirement change (not received yet): update `DESIGN.md` in a new section, then the code and tests.

**Week 7 (Mon 11 - Fri 15 Jan): performance and finish**
- [ ] Load script at 200 rps: baseline numbers, find one bottleneck, fix it, re-measure, write it up in `PERF.md`.
- [ ] `LIMITATIONS.md`, `README.md`, final CI run.
- [ ] `WALKTHROUGH.md`: rehearse 2-3 live changes (for example add a plan, change the rotation grace default, add a field to the 429 body).
- [ ] Ask the mentor for the walkthrough date and length.

## Checklist

| Requirement | Status | Where |
|---|---|---|
| Operators create orgs and keys; each org on a plan | Designed | `DESIGN.md` sections 2, 4 |
| Developers call the API with a key | Designed | `DESIGN.md` sections 2, 4 |
| Short-term rate limit and monthly allowance; clear 429 with when to retry | Designed | `DESIGN.md` sections 1, 2 |
| Rotate without breaking clients; revoke | Designed | `DESIGN.md` section 2 |
| Usage over time and what is left this month | Designed | `DESIGN.md` section 4 (`GET /usage`) |
| Operators change a plan | Designed | `DESIGN.md` section 2 |
| Several instances behind a load balancer | Designed | `DESIGN.md` section 2 |
| Guarantee: limits correct with several instances | Designed, test to write | `DESIGN.md` section 3 |
| Guarantee: database dump reveals no usable keys | Designed, test to write | `DESIGN.md` section 3 |
| Guarantee: reported usage = requests served | Designed, test to write | `DESIGN.md` section 3 |
| Guarantee: overhead under 10 ms p95 at 200 rps; one bottleneck fixed | To do (week 3) | `PERF.md` |
| Fixed contract (`/v1/quote`, create-key, `/usage`) | Designed | `DESIGN.md` section 4 |
| Stack, ruff and mypy clean, `docker compose up` | Done; CI runs ruff, mypy, pytest | `pyproject.toml`, `docker-compose.yml`, `.github/workflows/ci.yml` |
| DESIGN.md (assumptions, open questions, rejected alternatives) | Reviewed; changes applied 16 Dec | `DESIGN.md` sections 5, 6, 7, 8 |
| Tests proving each guarantee | To do (week 3) | `tests/` |
| README, CI workflow | CI done; README to do (week 7) | `.github/workflows/ci.yml` |
| LIMITATIONS.md | To do (week 4) | |
| Live walkthrough with an on-the-spot change | To do | |
| Mid-month requirement change | Not received yet | |
