# DESIGN

API-key gateway for a read-only quotes API. Several identical FastAPI instances sit behind nginx. Postgres is the record of orgs, plans, keys and usage. Redis holds only the limiter counters.

Status: **draft for week-1 review.** Nothing is built yet.

## 1. The core idea (read this first)

Every `GET /v1/quote` goes through these steps in order:

1. **Key check.** Read the key from `Authorization: Bearer <key>` or `X-API-Key`. A key looks like `qk_<key_id>_<secret>`. Load the key, its org and the org's plan by `key_id` (Postgres). Compare `HMAC-SHA256(KEY_PEPPER, secret)` with the stored hash in constant time. Reject the key if it is revoked or past its `expires_at`. Every failure gets the same `401`.
2. **Limit check.** One Lua script call to Redis handles both limits. Redis runs scripts one at a time, so all instances see a single consistent counter. The script:
   * refills the org's token bucket using Redis's own clock;
   * returns `429 monthly_quota_exceeded` if this month's count is already at the allowance;
   * returns `429 rate_limited` if the bucket is empty;
   * otherwise takes one token, adds 1 to the month count and admits the request.
3. **Serve.** Build the dummy quote.
4. **Record.** Insert one row into `usage_events` (primary key `request_id`) and commit it **before** the response is sent. If the insert fails, return `503` and take the 1 back off the month count, because we don't serve what we can't record.
5. Return `200`. If anything after step 2 ends without a 2xx, the month count is given back. The rate token is not given back.

**Postgres is the record of usage; Redis only enforces.** If Redis loses its counters, they are rebuilt from Postgres.

## 2. Decisions where the brief is silent

| Topic | Decision |
|---|---|
| Who the limits apply to | The **organization**. All keys of an org share one token bucket and one monthly allowance, so rotating a key or creating more keys never raises the limit. |
| Short-term limit | Token bucket per org: `rate_per_sec` refill and a `burst` capacity. One Redis hash per org. |
| Monthly allowance | Calendar month in UTC. Resets at 00:00 UTC on the 1st. Month counter key: `quota:{org_id}:{YYYY-MM}`. |
| What counts as usage | Only `2xx` responses from `/v1/quote`. `401`, `422`, `429` and `5xx` never count. Calls to `/usage` and `/admin/*` never count. |
| Going over a limit | `429` in both cases. `Retry-After` is in whole seconds, rounded **up** (minimum 1). The body gives the exact value: `{"error": "rate_limited" or "monthly_quota_exceeded", "retry_after_ms": ..., "resets_at": ...}`. Successful responses carry `X-RateLimit-Remaining` and `X-Quota-Remaining`. |
| Key format and storage | `qk_` + `key_id` (12 random chars, public, indexed) + `_` + secret (32 random bytes, base64url). The DB stores `key_id` and `HMAC-SHA256(KEY_PEPPER, secret)`. The pepper is an environment variable and is never in the DB. The full key is returned once, at creation. |
| Where the key goes | Header only (`Authorization: Bearer` or `X-API-Key`). A key in the query string is not accepted, because URLs end up in logs. |
| Rotation | `rotate` creates a new key for the same org and sets the old key's `expires_at = now + grace`. Grace defaults to 24 h, with a range of 0 to 7 days. Both keys work during the grace period, and usage is shown per key, so the operator can see when the old key stops being used. |
| Revocation | Sets `revoked_at`. **Every instance rejects the key within 5 s.** I allow 5 s, not zero, so an instance may keep a short cache of key lookups. Tested. |
| Changing a plan | Move an org to another plan (`PUT /admin/orgs/{id}/plan`) or edit a plan's numbers (`PATCH /admin/plans/{name}`). Takes effect within 5 s, like revocation. Usage already counted this month carries over: after a downgrade below what was used, the org is blocked until the 1st. |
| Operators | One shared admin token in the `X-Admin-Token` header (env `ADMIN_TOKEN`, dev default `dev-admin-token`). No per-operator accounts. |
| Customers seeing usage | `GET /usage` with their own API key shows only their own org. |
| Several instances | nginx in front of 3 API containers. No instance keeps state that affects correctness. nginx has `proxy_next_upstream off`, so it never re-sends a request to a second instance, which would serve and count it twice. The client retries instead, and a retry is a new request. |
| Redis or Postgres down | **Fail closed**: `503` with `Retry-After: 1`. Limits are a guarantee, so we don't serve without them. |
| Redis restart | A missing month counter is rebuilt from the Postgres count (`SET NX`, so the first instance wins). Token buckets start full. |
| Default setup | The migration seeds the plans `free` (5/s, burst 10, 1,000 a month), `standard` (20/s, burst 40, 100,000 a month) and `pro` (100/s, burst 200, 2,000,000 a month). There are no seeded orgs. `standard` is the default plan when none is given. |
| Quote data | Dummy: a price derived from the symbol and the current minute. `symbol` is optional (default `ACME`), 1 to 5 letters. |
| Time | The bucket uses Redis server time. Usage timestamps use Postgres `now()`. Month names are UTC. |
| Code style | Async FastAPI with async SQLAlchemy (asyncpg) and `redis.asyncio`. The request path is almost all waiting on Postgres or Redis. |

## 3. Guarantees, stated so a test can check them

**G1. Limits are correct with several instances.**
* (a) For one org, requests admitted in any window of T seconds ≤ `burst + rate_per_sec × T`.
* (b) For one org, `2xx` responses in a calendar month ≤ the plan's allowance.
* Why: every instance uses the same Redis keys, and check-and-take is one atomic script.
* Test: 3 instances behind nginx, many concurrent clients on one org, counting `200`s against (a) and (b). For (b), the test uses its own plan with a burst bigger than the allowance, so only the monthly limit applies: with an allowance of 100 and 300 requests sent, exactly 100 get `200`.
* Known gap: after a Redis restart, requests in flight at that moment can push (b) over by at most that number. This goes in LIMITATIONS.

**G2. A stolen database dump reveals no usable keys.**
* The DB holds only `key_id` (not secret) and an HMAC of the secret. Without the pepper, the hash can't even be used to test guesses, and the secret is 256 random bits.
* Redis holds no key material, and keys are never logged.
* Test: create keys, run `pg_dump`, and check that no full key or secret appears in it. Then check that sending a `key_id` or a stored hash as a key returns `401`. Do the same scan on Redis.

**G3. Reported usage matches requests served, across restarts and retries.**
* For any period: `2xx received by clients ≤ GET /usage total ≤ 2xx received + ambiguous outcomes`.
* An ambiguous outcome is a connection error, or a `502`/`504` from nginx when an instance dies mid-request. The row may or may not have been committed, and the client can't tell which, so the bound counts all of them.
* Why: the row commits before a `2xx` leaves. `request_id` is the primary key, so retrying the insert can't count twice. Rejected requests are never written, and nginx never re-sends.
* Test: load with clients that retry on `429`, `502` and `503`. During the run, kill one API instance and restart Redis. The client counts `2xx` and ambiguous outcomes, and the totals are compared with `GET /usage`.

**G4. Overhead under 10 ms p95 at 200 rps.**
* "Overhead" = everything the gateway adds to a request: key check + limit check + usage write. This is the stricter reading, because it includes the write. Building the quote is not included.
* Measured on the server: each instance times those steps and returns them in a `Server-Timing: gw;dur=<ms>` header.
* A Python load script sends at a fixed 200 rps through nginx to 3 instances. It is open loop: each request leaves on schedule even if earlier ones are slow, so slow responses can't hide.
* Each run is 10 s of warm-up, then 60 s measured. I report p50, p95 and p99 of gateway time and of end-to-end time, plus the machine used.
* Week 3: measure a baseline, find one real bottleneck, fix it, measure again. The numbers go in `PERF.md`.

## 4. API

Fixed contract:
* `GET /v1/quote?symbol=ACME` (needs a key; `symbol` is optional) → `200 {symbol, price, currency, as_of}` / `401` / `429` / `503`.
* `POST /admin/keys` (`X-Admin-Token`) → `201 {key_id, api_key, org_id, created_at}`. `api_key` is shown only here.
  * With `{"org_id": ...}`: a key for that org.
  * With `{"org_name": ..., "plan": ...}`: creates the org if it is missing.
  * With an empty body: creates a new org (auto-named, on the default plan) with one key. This way the endpoint works with no setup, and two callers never share limits or usage.
* `GET /usage`
  * With an API key: the caller's own org. With `X-Admin-Token` and `?org_id=`: any org.
  * With no parameters, it returns this month: `{org_id, plan, month, allowance, used, remaining, resets_at, by_key, series}`.
  * `?from=&to=&granularity=hour|day` picks the period for `series`.

My additions: `POST /admin/orgs`, `GET /admin/orgs/{id}` (keys without secrets), `PUT /admin/orgs/{id}/plan`, `GET|POST /admin/plans`, `PATCH /admin/plans/{name}`, `POST /admin/keys/{key_id}/rotate {grace_seconds?}` (→ `201` with the new key), `POST /admin/keys/{key_id}/revoke`, `GET /healthz`.

Tables: `plans`, `orgs` (with `plan_id`), `api_keys` (`key_id`, `org_id`, `secret_hash`, `expires_at`, `revoked_at`, `rotated_from`), `usage_events` (`request_id` PK, `org_id`, `key_id`, `ts`; index on `(org_id, ts)`).

## 5. Assumptions

* Hundreds of orgs with a few keys each, and about 200 rps at peak in total. One Postgres and one Redis, with no clustering.
* Callers are server-side programs, not browsers, so there is no CORS.
* The quote data is fake. What is being built is the access control.
* Operators are trusted staff sharing one token.
* All containers have synced clocks. In docker compose they share the host clock.
* Postgres is durable (fsync on). Redis may lose data on restart, and the design does not depend on it keeping data.

## 6. Open questions I would ask the client

1. **Exactly how will your tests call the three fixed endpoints?** Which header carries the API key, how do they authenticate as admin, what body do they send to create a key, and do they create an org first?
2. Should limits apply per organization (my choice) or per key?
3. Is "monthly" the calendar month in UTC (my choice), or each customer's billing date?
4. Which responses are billable: only `2xx` (my choice), or `4xx` as well?
5. When the allowance runs out: hard block (my choice), or allow paid overage?
6. If an org is downgraded mid-month and is already over the new allowance, should it be blocked now (my choice) or keep the old plan until the month ends?
7. Is up to 5 s acceptable for a revocation to take effect, or must it be instant?
8. Is a rotation grace of 24 h by default and 7 days at most right? Should customers be able to rotate their own keys?
9. If Redis is down, should we fail closed (my choice) or keep serving without limits?
10. Does "limiter overhead" include the usage write? Should it be measured on the server or at the client, and on what hardware?
11. Do operators need their own logins and an audit trail of admin actions?
12. How long must usage history be kept, and at what granularity?

## 7. Alternatives I rejected

* **Limiter counters in each instance's memory:** with N instances, the real limit becomes N times the plan.
* **Sticky sessions (one org always goes to one instance):** breaks on failover and scaling, and spreads load unevenly.
* **Limiter counters in Postgres:** one row lock per request on a hot row is too slow for the 10 ms budget.
* **Fixed-window counter:** lets up to 2× the limit through around a window boundary. **Sliding-window log:** stores every request time, so memory grows with traffic. The token bucket has neither problem.
* **Separate Redis `GET`/`INCR`/`EXPIRE` calls:** two instances can both read "1 left" and both serve. The Lua script makes check-and-take one step.
* **Redis as the record of usage:** a Redis crash loses counts. Postgres is the record.
* **Counting usage at admission:** this would bill `5xx` responses and requests lost in a crash.
* **One counter row per org, updated on each request:** every request of an org waits on the same row lock. Append-only rows have no hot row.
* **bcrypt or argon2 for key hashes:** these are built for weak passwords and cost tens of ms per check. A 256-bit random secret can't be brute-forced anyway.
* **Encrypting keys (reversible):** the dump plus the encryption key reveals every key, and we never need to show a key again.
* **JWTs or other signed, self-contained keys:** they can't be revoked without a deny-list lookup on every request anyway, which is the same cost as our key lookup.
* **Rotating in place (replacing the secret):** breaks every running client at once.
* **Fail open when Redis is down:** limits would silently stop working.
* **Sync SQLAlchemy in a thread pool:** the pool size caps concurrency and adds a thread hop to every request. The request path is pure I/O, so async fits.
* **An off-the-shelf gateway (Kong, Envoy):** the brief asks us to build it, on a fixed stack.
