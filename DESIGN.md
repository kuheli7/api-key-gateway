# DESIGN

API-key gateway for a read-only quotes API. Several identical FastAPI instances sit behind nginx. Postgres is the record of orgs, plans, keys and usage. Redis holds only the limiter counters.

Status: **updated on 16 Dec 2026 after the design review.** Section 8 shows where each review point went. Built so far (30 Dec): every endpoint in section 4 except `GET /metrics`. The key cache was dropped on 29 Dec after the load test (2.3), so a revoked key or a changed plan applies from the very next request.

## 1. The core idea (read this first)

The instance gives every request a new `request_id` (UUID). Then `GET /v1/quote` goes through these steps, always in this order:

1. **Key check → `401`.** Read the key from `Authorization: Bearer <key>` or `X-API-Key`. A key looks like `qk_<key_id>_<secret>`. Look up the key, its org and the org's plan by `key_id`. Compare the HMAC of the secret with the stored hash in constant time. Reject the key if it is revoked or past its `expires_at`. Every failure gets the same `401`.
2. **Limit check → `429`.** The instance reads the UTC time once (`admitted_at`) and builds `quota_key = quota:{org_id}:{YYYY-MM}` from it. Both values are kept for the rest of the request. One Lua script call to Redis then handles both limits. Redis runs scripts one at a time, so all instances see a single consistent counter. The script:
   * reports "counter missing" if `quota_key` does not exist, which starts a rebuild (section 2.1);
   * refills the org's token bucket using Redis's own clock;
   * returns `monthly_quota_exceeded` if this month's count is already at the allowance;
   * returns `rate_limited` if the bucket is empty;
   * otherwise takes one token, adds 1 to the month count and admits the request.
3. **Validate → `422`.** Only now is `symbol` checked. A bad parameter can't be used to skip the key check or the rate limit.
4. **Serve.** Build the dummy quote.
5. **Record.** Insert one row into `usage_events` (primary key `request_id`, `ts = admitted_at`) and commit it **before** the `200` is sent, because we don't serve what we can't record.

**Giving back the month count.** If a request fails after step 2, its 1 is taken back off the month count. The rate token is not given back. Two rules keep this safe:
* It uses the **exact `quota_key` saved in step 2**. A request admitted at 23:59:59 that fails at 00:00:01 corrects the old month, not the new one.
* It is a small Lua script that subtracts 1 **only if the count is above 0**. If Redis restarted in between, the key is missing and nothing happens, so the count can never become -1.

**Postgres is the record of usage; Redis only enforces.** If Redis loses its counters, they are rebuilt from Postgres.

## 2. Decisions where the brief is silent

### 2.1 Limits and usage

| Topic | Decision |
|---|---|
| Who the limits apply to | The **organization**. All keys of an org share one token bucket and one monthly allowance, so rotating a key or creating more keys never raises the limit. |
| Short-term limit | Token bucket per org: `rate_per_sec` refill and a `burst` capacity. One Redis hash per org. |
| Monthly allowance | Calendar month in UTC. Resets at 00:00 UTC on the 1st. |
| What counts as usage | Only `2xx` responses from `/v1/quote`. `401`, `422`, `429` and `5xx` never count. Calls to `/usage` and `/admin/*` never count. A `422` does use up a rate token. |
| Time | The bucket uses Redis server time. The month in `quota_key` and the usage row's `ts` both come from the same `admitted_at`, so Redis and Postgres always put a request in the same month. |
| Request id | Made by the server only (UUID4). An id sent by the client is ignored, because a repeated one would hide usage. Returned in the `X-Request-ID` header. |
| Missing month counter (Redis restart, new month, new org) | Only one request rebuilds it. It takes a Redis lock (`SET NX`, 6 s expiry), runs the `COUNT(*)` for that org and month (5 s limit), and stores the result with `SET NX`. The others check again every 50 ms for up to 1 s, then return `503`. The rebuild runs as its own task, so a request timing out does not cancel it. Token buckets start full. |
| Redis memory | Every key expires. A bucket expires once it would be full again (plus 60 s), which is the same as a missing bucket. A month counter expires 2 days after its month ends. `maxmemory-policy noeviction`: when memory is full, Redis refuses writes and we return `503`. It never silently deletes a counter. Redis keeps **no snapshots** (`--save ""`, no AOF): a snapshot could bring back an old, lower count after a crash, and the rebuild would not run because the key exists. Without one, every counter is missing after a restart and is rebuilt from Postgres. |
| Redis or Postgres down | **Fail closed**: `503` with `Retry-After: 1`. Limits are a guarantee, so we don't serve without them. |
| Commit result unknown | The connection can break after Postgres commits but before we hear back. We retry the insert once on a new connection with `ON CONFLICT (request_id) DO NOTHING`, which can't count twice. If that fails too, return `503 usage_unconfirmed` and do **not** give the month count back, so the allowance is never exceeded. |
| Changing a plan | Move an org to another plan (`PUT /admin/orgs/{id}/plan`) or edit a plan's numbers (`PATCH /admin/plans/{name}`). Takes effect from the next request. Usage already counted this month carries over: after a downgrade below what was used, the org is blocked until the 1st. |

### 2.2 Keys and secrets

| Topic | Decision |
|---|---|
| Key format | `qk_` + `key_id` + `_` + secret. `key_id` is 12 random characters from `a-z0-9`, public and indexed. The secret is 32 random bytes in base64url, which **can contain `_`**. `key_id` never does, so `split("_", 2)` always gives the right three parts. |
| Key storage | The DB stores `key_id`, `HMAC-SHA256(pepper, secret)` and `pepper_version`. The full key is returned once, at creation. |
| Pepper and its rotation | `KEY_PEPPERS` holds one or more versions (`1:<secret>,2:<secret>`). `KEY_PEPPER_VERSION` says which one new keys use. To rotate: add version 2 on all instances, switch new keys to it, and remove version 1 when no live key uses it. Customers' keys keep working throughout. |
| Missing secrets | Startup **fails** if `ADMIN_TOKEN` or the pepper is not set. `APP_ENV` is `prod` unless set to `dev`, and in `prod` the dev values from `docker-compose.yml` are refused too. Compose, CI and the tests set `APP_ENV=dev`, so `docker compose up` works with no setup. |
| Operators | One shared admin token in the `X-Admin-Token` header, compared in constant time (`hmac.compare_digest`). No per-operator accounts. |
| Where the key goes | Header only (`Authorization: Bearer` or `X-API-Key`). A key in the query string is not accepted, because URLs end up in logs. |
| Secrets in logs | Headers and query strings are never logged, by the app or by nginx. As a second safety net, the app's log formatter replaces anything shaped like a key with `qk_<key_id>_***`, and the admin token and the pepper with `***`, also inside tracebacks. nginx does the same for a key pasted into a path. |
| Rotation | `rotate` creates a new key for the same org and sets the old key's `expires_at = now + grace`. Grace defaults to 24 h, with a range of 0 to 7 days. Both keys work during the grace period, and usage is shown per key, so the operator can see when the old key stops being used. |
| Revocation | Sets `revoked_at`. **Every instance rejects the key from the next request**, because the key is looked up every time. Tested. |
| Customers seeing usage | `GET /usage` with their own API key shows only their own org. |

### 2.3 Performance and resilience

| Topic | Decision |
|---|---|
| Several instances | nginx in front of 3 API containers. No instance keeps state that affects correctness. nginx has `proxy_next_upstream off`, so it never re-sends a request to a second instance, which would serve and count it twice. The client retries instead, and a retry is a new request. nginx stops using an instance for 2 s after 3 failures. Its default (10 s after 1) turned one broken connection per instance into a 6 s outage when Postgres restarted. |
| Key cache | **Not built.** The plan was to keep successful key lookups in memory for up to 5 s. The load test showed G4 holds without it, and a revoked key would have kept working for those 5 s. |
| Transactions | The key check and the usage write are one statement each, so they run in autocommit: one trip to Postgres instead of three (`BEGIN`, statement, `COMMIT`). The row is still committed before the reply. Everything with several statements or `SET LOCAL` keeps a real transaction. Measured in `PERF.md`. |
| Timeouts | Redis call 250 ms. Postgres: 500 ms to wait for a free connection in the pool (2 s to open a new one), 500 ms per statement. Two exceptions: the rebuild's `COUNT(*)` (5 s), which runs outside the request, and the counting queries of `GET /usage` (2 s each), because a full `pro` month is 2 million rows. Whole request in the app: **3 s**, then `503`. nginx: **5 s**, then `504`. The app always gives up first, so the client gets our `503` and not a `504`. If the 3 s run out during the usage write, the write is retried once instead of being dropped half-way, so `unavailable` always means "not counted". If they run out during that retry, the answer is `usage_unconfirmed`. |
| No limiter retry | A limiter call that times out is not retried and not given back, because it may already have counted. This can only make the limit slightly stricter. |
| nginx keepalive | nginx keeps 32 idle connections to the API open (HTTP/1.1, empty `Connection` header) and closes them after 30 s. uvicorn keeps them for 75 s. nginx must close first; otherwise it could send a request on a connection the API is closing, and the client would get a `502`. |
| Logs | One JSON line per request: `request_id`, instance, method, path, status, error code, `org_id`, `key_id`, duration. |
| Metrics | `GET /metrics` (Prometheus format) on each instance: requests by status, `429`s by reason, gateway time, Redis and Postgres errors, rebuilds, unconfirmed commits. Not reachable through nginx. |

### 2.4 Other

| Topic | Decision |
|---|---|
| Default setup | The migration seeds the plans `free` (5/s, burst 10, 1,000 a month), `standard` (20/s, burst 40, 100,000 a month) and `pro` (100/s, burst 200, 2,000,000 a month). There are no seeded orgs. `standard` is the default plan when none is given. |
| Quote data | Dummy: a price derived from the symbol and the current minute. `symbol` is optional (default `ACME`), 1 to 5 letters. |
| Code style | Async FastAPI with async SQLAlchemy (asyncpg) and `redis.asyncio`. The request path is almost all waiting on Postgres or Redis. |

## 3. Guarantees, stated so a test can check them

The tests for G1, G2 and G3 are in `guarantees/`. They run against the real stack: `docker compose up -d --build --wait`, then `pytest guarantees`. CI runs them too.

**G1. Limits are correct with several instances.**
* (a) For one org, requests admitted in any window of T seconds ≤ `burst + rate_per_sec × T`.
* (b) For one org, `2xx` responses in a calendar month ≤ the plan's allowance.
* Why: every instance uses the same Redis keys, and check-and-take is one atomic script.
* Test: 3 instances behind nginx, many concurrent clients on one org, counting `200`s against (a) and (b). For (b), the test uses its own plan with a burst bigger than the allowance, so only the monthly limit applies: with an allowance of 100 and 300 requests sent, exactly 100 get `200`. If a request fails, it can be one fewer, never one more: a limiter call that times out may already have counted (2.3). The same after a Redis restart: 60 of 100 used before, 40 left after.
* More tests: a give-back across midnight changes only the old month; a give-back after a Redis flush leaves no -1; after a flush, 100 parallel requests cause one `COUNT(*)`.
* Known gaps, for LIMITATIONS: after a Redis restart, (a) allows one extra burst, and (b) can go over by at most the number of requests in flight at that moment (they are missing from the rebuilt count, and one that then fails is still subtracted from it).

**G2. A stolen database dump reveals no usable keys.**
* The DB holds only `key_id` (not secret), an HMAC of the secret and a pepper version number. Without the pepper, the hash can't even be used to test guesses, and the secret is 256 random bits.
* Redis holds no key material, and keys are never logged.
* Test: create keys, run `pg_dump`, and check that no full key or secret appears in it. Then check that sending a `key_id` or a stored hash as a key returns `401`. Do the same scan on Redis and on the logs.

**G3. Reported usage matches requests served, across restarts and retries.**
* For any period: `2xx received by clients ≤ GET /usage total ≤ 2xx received + ambiguous outcomes`.
* An ambiguous outcome is one where the row may or may not have been committed: a connection error or client timeout, a `502`/`504` from nginx, or our `503 usage_unconfirmed` (Postgres's reply to the commit was lost). Every other error means the request was not counted.
* Why: the row commits before a `2xx` leaves. `request_id` is made by the server and is the primary key, so retrying the insert can't count twice. Rejected requests are never written, and nginx never re-sends.
* Test: load with clients that retry on `429`, `502` and `503`. During the run, kill one API instance and restart Redis and Postgres. Then compare every answer's `X-Request-ID` with the rows in `usage_events`: every `2xx` has a row, no refused request has one, and any extra row belongs to an ambiguous outcome. `GET /usage` must report exactly those rows.

**G4. Overhead under 10 ms p95 at 200 rps.**
* "Overhead" = everything the gateway adds to a request: key check + limit check + usage write. This is the stricter reading, because it includes the write. Building the quote is not included.
* Measured on the server: each instance times those steps and returns them in a `Server-Timing` header: `gw` (the sum), `key`, `limit` and `write`, in ms. The header is sent only with `DEBUG_TIMING=1`, which is off by default and on for the load test.
* A Python load script sends at a fixed 200 rps through nginx to 3 instances. It is open loop: each request leaves on schedule even if earlier ones are slow, so slow responses can't hide.
* Each run is 10 s of warm-up, then 60 s measured. I report p50, p95 and p99 of gateway time and of end-to-end time, plus the machine used.
* Then: measure a baseline, find one real bottleneck, fix it, measure again: before and after on the same machine, also with a 1 ms network delay to Postgres. The numbers are in `PERF.md`.

## 4. API

### 4.1 Fixed contract

* `GET /v1/quote?symbol=ACME` (needs a key; `symbol` is optional) → `200 {symbol, price, currency, as_of}` / `401` / `429` / `422` / `503`.
* `POST /admin/keys` (`X-Admin-Token`) → `201 {key_id, api_key, org_id, plan, created_at}`. `api_key` is shown only here. Every call makes a new key.

  | Body | Result |
  |---|---|
  | empty | New org (auto-named, default plan) with one key. Works with no setup, and two callers never share limits or usage. |
  | `org_id` | Key for that org. Unknown org → `404`. |
  | `org_name`, new | Creates the org on `plan` (or the default plan) and a key. |
  | `org_name`, exists, `plan` missing or the same | Key for the existing org. |
  | `org_name`, exists, **different** `plan` | `409 org_plan_conflict`. Nothing is created: making a key never changes a plan. |
  | `org_id` together with `org_name` or `plan`; unknown `plan` | `422` |

* `GET /usage`
  * With an API key: the caller's own org (`org_id` for another org → `403`). With `X-Admin-Token` and `?org_id=`: any org. It still works when the allowance is used up.
  * Returns `{org_id, plan, month, allowance, used, remaining, resets_at, by_key, from, to, granularity, total, series}`. `month` to `by_key` always describe the current month, counted from Postgres. `total` and `series` cover the chosen period. All of them are read from one database snapshot, so they agree with each other under live traffic.
  * `by_key` is a list of `{key_id, used, last_used_at}` for the keys used this month. `series` is a list of `{start, used}`.
  * `from` is included and `to` is not. Both are ISO 8601; no timezone means UTC. Default: the start of this month until now.
  * `granularity` is `day` (default, at most 366 days) or `hour` (at most 31 days). Buckets are in UTC. `from` is rounded down and `to` is rounded up to a whole bucket, and the response shows the rounded values. Empty buckets are returned as 0.
  * `from` not before `to`, or a period that is too long → `422`. The length is checked before rounding, so "the last 31 days" by hour is accepted.
  * If `X-Admin-Token` is sent, only that is checked: a wrong one is `401`, even next to a good API key. Admin without `org_id` → `422`. Unknown org → `404`.
  * Known limit: 366 days of an org that uses the whole `pro` allowance is about 24 million rows, which would pass the 2 s and answer `503`. The fix would be a table of hourly totals.

### 4.2 My additions

`POST /admin/orgs` (name taken → `409`), `GET /admin/orgs/{id}` (keys without secrets), `PUT /admin/orgs/{id}/plan`, `GET|POST /admin/plans`, `PATCH /admin/plans/{name}`, `GET /healthz`, `GET /metrics`, and:

* `POST /admin/keys/{key_id}/rotate {grace_seconds?}` → `201` with the new key, plus `rotated_from` and `old_key_expires_at`.
  * Unknown key → `404`. Grace outside 0 to 7 days, or an unknown field → `422`.
  * Revoked or expired key → `409 key_not_active`.
  * Already rotated and still in grace → `409 key_already_rotated`, with the new `key_id` in `details`. So a repeated or parallel call can't create extra keys (the row is locked while rotating, with `FOR NO KEY UPDATE`, so the customer's usage writes for that key don't wait). If the first response was lost, rotate that new key. If the new key was revoked while the old one is in grace, neither can be rotated: make a key with `POST /admin/keys {org_id}`.
* `POST /admin/keys/{key_id}/revoke` → `200`.
  * Revoking twice is fine and keeps the first `revoked_at`. Unknown key → `404`.
  * Revoking a key in grace ends its grace. It never affects the org's other keys, including the one that replaced it.
* `PUT /admin/orgs/{id}/plan {plan}` → `200` with the org. Unknown org → `404`. Unknown plan → `422`.
* `PATCH /admin/plans/{name}` with any of `rate_per_sec`, `burst`, `monthly_quota` → `200` with the plan. It applies to every org on that plan. Unknown plan → `404`. Nothing to change, or any other field (a typo, a new `name`) → `422`.

### 4.3 Headers

* `RateLimit-Limit` (burst), `RateLimit-Remaining` (whole tokens left) and `RateLimit-Reset` (seconds until the bucket is full).
* `X-Quota-Limit`, `X-Quota-Remaining` and `X-Quota-Reset` (seconds) for the month.
* Both sets are sent on every `/v1/quote` response that got as far as the limit check: `200`, `422` and `429`.
* `Retry-After` on every `429` and `503`: whole seconds, rounded **up**, minimum 1.

### 4.4 Errors

Every error has the same JSON shape, including FastAPI's own `404` and `422`, and nginx's `502` and `504` (where `request_id` is null):

```json
{"error": "rate_limited", "message": "Too many requests", "request_id": "...", "details": {"retry_after_ms": 180}}
```

`error` is a fixed code for programs, `message` is for people, and `details` depends on the code (`{}` if there is nothing to add). A `monthly_quota_exceeded` also has `resets_at`. A `422` lists each problem as `{loc, msg, type}` in `details.problems`, without echoing the input. Every response, error or not, has an `X-Request-ID` header.

| Status | Codes |
|---|---|
| `401` | `invalid_api_key`, `invalid_admin_token` |
| `403` | `forbidden` |
| `404` | `not_found` |
| `405` | `method_not_allowed` |
| `409` | `org_plan_conflict`, `name_taken`, `key_not_active`, `key_already_rotated` |
| `422` | `invalid_request` |
| `429` | `rate_limited`, `monthly_quota_exceeded` |
| `500` | `internal_error` |
| `502`, `504` | `upstream_error` |
| `503` | `unavailable` (not counted), `usage_unconfirmed` (may have been counted) |

### 4.5 Tables

`plans`, `orgs` (with `plan_id`), `api_keys` (`key_id`, `org_id`, `secret_hash`, `pepper_version`, `expires_at`, `revoked_at`, `rotated_from`), `usage_events` (`request_id` PK, `org_id`, `key_id`, `ts`; index on `(org_id, ts)`).

## 5. Assumptions

* Hundreds of orgs with a few keys each, and about 200 rps at peak in total. One Postgres and one Redis, with no clustering.
* Callers are server-side programs, not browsers, so there is no CORS.
* The quote data is fake. What is being built is the access control.
* Operators are trusted staff sharing one token.
* All containers have synced clocks. In docker compose they share the host clock.
* Postgres is durable (fsync on). Redis may lose data on restart, and the design does not depend on it keeping data.

## 6. Open questions I would ask the client

The review had no objection to the choices marked "my choice", so they stand unless the client says otherwise.

1. **Exactly how will your tests call the three fixed endpoints?** Which header carries the API key, how do they authenticate as admin, what body do they send to create a key, and do they create an org first?
2. Should limits apply per organization (my choice) or per key?
3. Is "monthly" the calendar month in UTC (my choice), or each customer's billing date?
4. Which responses are billable: only `2xx` (my choice), or `4xx` as well?
5. When the allowance runs out: hard block (my choice), or allow paid overage?
6. If an org is downgraded mid-month and is already over the new allowance, should it be blocked now (my choice) or keep the old plan until the month ends?
7. Must a revocation be instant (my choice, at the cost of one key lookup per request), or are a few seconds acceptable?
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
* **Redis eviction (`allkeys-lru`):** it would delete a counter under memory pressure, and a limit would quietly reset.
* **Redis as the record of usage:** a Redis crash loses counts. Postgres is the record.
* **Using the client's request id:** two requests with the same id would be counted once.
* **Counting usage at admission:** this would bill `5xx` responses and requests lost in a crash.
* **One counter row per org, updated on each request:** every request of an org waits on the same row lock. Append-only rows have no hot row.
* **bcrypt or argon2 for key hashes:** these are built for weak passwords and cost tens of ms per check. A 256-bit random secret can't be brute-forced anyway.
* **Encrypting keys (reversible):** the dump plus the encryption key reveals every key, and we never need to show a key again.
* **JWTs or other signed, self-contained keys:** they can't be revoked without a deny-list lookup on every request anyway, which is the same cost as our key lookup.
* **Rotating in place (replacing the secret):** breaks every running client at once.
* **Fail open when Redis is down:** limits would silently stop working.
* **Sync SQLAlchemy in a thread pool:** the pool size caps concurrency and adds a thread hop to every request. The request path is pure I/O, so async fits.
* **An off-the-shelf gateway (Kong, Envoy):** the brief asks us to build it, on a fixed stack.

## 8. Changes after the design review (16 Dec 2026)

| # | Review point | Where |
|---|---|---|
| 1 | Safe quota give-back: saved `quota_key`, only above 0 | 1 |
| 2 | Key expiry, `noeviction`, one rebuild at a time | 2.1 |
| 3 | Server-side `request_id`; lost commit reply | 2.1, G3 |
| 4 | Order `401` → `429` → `422` | 1 |
| 5 | No `_` in `key_id`; `split("_", 2)` | 2.2 |
| 6 | Fail at startup, constant-time compare, `pepper_version`, log redaction, `Server-Timing` behind a flag | 2.2, G4 |
| 7 | Duplicate orgs, rotate/revoke edge cases, `/usage` ranges, `RateLimit-*` headers, one error shape | 4 |
| 8 | Key cache, timeouts, nginx keepalive, logs and metrics | 2.3 |

Code that was already written and had to change to match:
* the error shape (done 22 Dec);
* startup checks: no default admin token, and `APP_ENV=dev` in compose and the tests (done 17 Dec);
* uvicorn's and nginx's default access logs, which include the query string (done 18 Dec);
* nginx keepalive and timeouts (done 18 Dec);
* `pepper_version` and `KEY_PEPPERS`: **cut** for the 2 Jan deadline and listed in LIMITATIONS.md. With one pepper, changing it means re-issuing every key.
