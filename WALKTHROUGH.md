# My 15-minute walkthrough

## Before I start

I activate the README environment in Bash (Git Bash on Windows) and wait for `/healthz`.

```bash
docker compose up -d --build --wait
docker compose restart nginx
curl -fsS --retry 10 --retry-all-errors --retry-delay 1 -m 3 http://localhost:8000/healthz
pytest tests/test_limiter.py -k headers_on_success
base=http://localhost:8000
admin='X-Admin-Token: dev-admin-token'
quote="$base/v1/quote?symbol=ACME"
```

## Demo (5 minutes)

1. **Make a key.** I show `key_id` and `plan`. “Omitting the name and ID gives me a fresh organization.”

   ```bash
   field() { grep -o "\"$1\":\"[^\"]*\"" | cut -d'"' -f4; }
   first=$(curl -s "$base/admin/keys" -H "$admin" \
     -H 'Content-Type: application/json' -d '{"plan":"free"}')
   echo "$first"
   old=$(field api_key <<< "$first")
   id=$(field key_id <<< "$first")
   ```

2. **Get a quote.** I show `RateLimit-Remaining` and `X-Quota-Remaining`. “One quote draws from both limits.”

   ```bash
   curl -si "$quote" -H "X-API-Key: $old"
   ```

3. **Empty the bucket.** I request symbols A to T and show `200`, then `429` with `Retry-After`. “Free allows a burst of 10 and refills 5 tokens per second.”

   ```bash
   curl -sS -D - -o /dev/null "$base/v1/quote?symbol=[A-T]" -H "X-API-Key: $old" \
     | grep -iE '^(HTTP/|retry-after:)'
   ```

4. **Check usage.** I compare `used` and `by_key` with all prior `200` quotes. “Only successful quotes count here.”

   ```bash
   curl -s "$base/usage" -H "X-API-Key: $old"
   ```

5. **Rotate.** I show `old_key_expires_at` and both `200`s. “I can migrate clients gradually while both keys share one allowance.”

   ```bash
   rotated=$(curl -sX POST "$base/admin/keys/$id/rotate" -H "$admin")
   echo "$rotated"
   new=$(field api_key <<< "$rotated")
   both() {
     for key in "$old" "$new"; do
       curl -s -o /dev/null -w '%{http_code}\n' "$quote" -H "X-API-Key: $key"
     done
   }
   sleep 1
   both
   ```

6. **Revoke.** I show `401` for the old key and `200` for the new one. “Revocation ends grace immediately.”

   ```bash
   curl -sX POST "$base/admin/keys/$id/revoke" -H "$admin"
   echo
   both
   ```

7. **Show the instances.** I show 3 distinct `instance` values. “One address reaches all three.”

   ```bash
   docker compose ps
   for i in $(seq 6); do
     curl -s "$base/healthz"
     echo
   done
   ```

8. **Prove the guarantees.** I run G1–G3 and open `PERF.md` for G4. “This kills an instance and restarts Redis and Postgres while clients keep calling.”

   ```bash
   pytest guarantees -v
   ```

## Where things are in the code (4 minutes)

File | Why I do it here
---|---
`nginx/nginx.conf` | Disabling retries prevents nginx from forwarding a request twice.
`app/auth.py` | I verify the HMAC with a pepper outside Postgres so a dump contains no usable keys.
`app/limiter.py` | One Redis Lua script checks and updates both limits so two instances cannot spend the last token.
`app/quotes.py` | I validate the symbol after admission so even an invalid symbol costs a rate token.
`app/usage.py` | Committing before `200` leaves a record of every delivered quote.

## Changes I can make live

I rebuild after editing.

```bash
docker compose up -d --build --wait
docker compose restart nginx
curl -fsS --retry 10 --retry-all-errors --retry-delay 1 -m 3 http://localhost:8000/healthz
```

### A. Shorten the default grace period

```diff
--- a/app/admin.py
+++ b/app/admin.py
@@ -22,3 +22,3 @@
 MAX_INTEGER = 2_147_483_647
-DEFAULT_GRACE_SECONDS = 24 * 3600
+DEFAULT_GRACE_SECONDS = 3600
 MAX_GRACE_SECONDS = 7 * 24 * 3600
@@ -71,3 +71,3 @@
 class RotateKeyRequest(BaseModel):
-    # A typo in the field name must not quietly give a leaked key the default 24 hours.
+    # Reject typos so a leaked key cannot silently get the default grace period.
     model_config = ConfigDict(extra="forbid")
```

I run `pytest tests/test_lifecycle.py -k grace` with tests unchanged. `test_both_keys_work_until_the_grace_period_ends` fails on the expiry check. “This test protects the time I promised clients.”

```diff
--- a/tests/test_lifecycle.py
+++ b/tests/test_lifecycle.py
@@ -52,3 +52,3 @@
     grace = datetime.fromisoformat(body["old_key_expires_at"]) - datetime.now(UTC)
-    assert timedelta(hours=23, minutes=59) < grace <= timedelta(hours=24, seconds=5)
+    assert timedelta(minutes=59) < grace <= timedelta(hours=1, seconds=5)

```

I rerun, rebuild and repeat steps 1 and 5. `old_key_expires_at` is one hour after `created_at` in the rotation reply.

### B. Show the monthly count

```diff
--- a/tests/test_limiter.py
+++ b/tests/test_limiter.py
@@ -60,2 +60,3 @@
     h = response.headers
+    assert h["X-Quota-Used"] == "1"
     assert (h["RateLimit-Limit"], h["RateLimit-Remaining"]) == ("40", "39")
```

I run `pytest tests/test_limiter.py -k test_headers_on_success`. It fails because the header is missing.

```diff
--- a/app/limiter.py
+++ b/app/limiter.py
@@ -132,2 +132,3 @@
             "X-Quota-Limit": str(self.limits.monthly_quota),
+            "X-Quota-Used": str(self.month_count),
             "X-Quota-Remaining": str(max(0, self.limits.monthly_quota - self.month_count)),
```

Once it passes, I rebuild and repeat step 2 with `$new` replacing `$old`. “One edit covers `200`, `422` and `429` because all three call `Admission.headers()`.”

### C. Show a whole percentage in `GET /usage`

```diff
--- a/app/usage_api.py
+++ b/app/usage_api.py
@@ -62,2 +62,3 @@
     used: int
+    used_percent: int
     remaining: int
@@ -182,2 +183,3 @@
         used=used,
+        used_percent=used * 100 // plan.monthly_quota if plan.monthly_quota else 0,
         remaining=max(0, plan.monthly_quota - used),  # below 0 after a downgrade
--- a/tests/test_usage_api.py
+++ b/tests/test_usage_api.py
@@ -106,6 +106,12 @@
     assert (body["used"], body["remaining"]) == (1, 9)
+    assert body["used_percent"] == 10
     assert body["total"] == 2
     assert [b["used"] for b in body["series"][:2]] == [1, 1]


+def test_zero_allowance(client: TestClient, make_key: MakeKey) -> None:
+    key, _ = make_key(1, 1, 0)
+    assert client.get("/usage", headers=bearer(key)).json()["used_percent"] == 0
+
+
 def test_period_is_rounded_to_whole_buckets(client: TestClient, make_key: MakeKey) -> None:
```

I run `pytest tests/test_usage_api.py`, rebuild and repeat step 4 with `$new`. “I round down and return zero for a zero allowance.”

## Questions I expect

**Why Redis and Postgres?** Redis makes one decision across instances. Postgres keeps the history I need for reporting and recovery.

**What if Redis goes down or restarts?** Quotes return `503` during an outage. After restart buckets start full and I rebuild monthly counts from Postgres, which can miss requests still in flight.

**Why write before answering?** A crash after sending could lose usage. I accept that a lost reply can leave a counted request.

**What does a stolen dump give someone?** It contains key IDs and HMACs. Neither works as a key.

**What slowed it down?** Each lookup and insert took three Postgres trips. Autocommit cut each to one, though some machines still missed 10 ms p95 at 200 rps.

**What would I do before production?** I'd add HTTPS, hide database ports, back up Postgres and give each operator a login with an audit trail.
