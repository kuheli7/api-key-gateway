# LIMITATIONS

How the system can still fail, as built on 27 Dec 2026. The speed guarantee (G4) has a first measurement in `PERF.md`; one fix and a second measurement are still to come.

## 1. Limits and usage

| What can happen | Why | What I would do |
|---|---|---|
| After a Redis restart, an org can use one extra burst. | Token buckets are only in Redis and start full. | Accept it: it is one burst per restart. |
| After a Redis restart, an org can go over its monthly allowance by the few requests in flight at that moment. | Their usage rows are not in Postgres yet when the count is rebuilt. | Accept it, or wait a few seconds before rebuilding. |
| A customer gets `monthly_quota_exceeded` while `/usage` still shows some left. | The Redis count can be higher than the rows in Postgres: a limiter call timed out, an instance died after counting, or a write ended as `usage_unconfirmed`. Only a Redis restart corrects it, through the rebuild. | A job that compares the two counts and corrects Redis. |
| A request is counted, but the customer never got the answer. | The row is saved before the answer is sent. If the connection breaks in between, the row stays. | Accept it: the other order would serve requests that are never counted. |

## 2. Outages

| What can happen | Why | What I would do |
|---|---|---|
| When Postgres is down, `/v1/quote`, `/usage` and the admin endpoints answer `503`. When Redis is down, only `/v1/quote` does. | There is one of each, and we never serve without checking the limits. | A standby for each, with automatic failover. |
| Nothing is reachable when nginx is down. | There is one nginx. | Two load balancers. |
| When one instance dies and traffic is low, some calls fail until it is back (5 of 25 in my test). | nginx skips an instance only after 3 failures within 2 s, which low traffic does not reach. It never re-sends a failed request, because that could count it twice. | Active health checks, which free nginx does not have. |
| A crashed container stays down. | Compose has no `restart:` setting. | `restart: unless-stopped`. |
| `docker compose down` and then `up` starts with an empty database. `restart` keeps the data. | Postgres has no named volume, and there are no backups. | A named volume and daily backups. |
| New or replaced instances may get no traffic. | nginx looks up the instances only when it starts. | Run `docker compose restart nginx` after scaling. |

## 3. Load and growth

| What can happen | Why | What I would do |
|---|---|---|
| A flood of calls, even with wrong keys, slows down every customer. | The key is looked up in Postgres before the rate limit. There is no limit per IP address, and `/usage` has no rate limit. | `limit_req` per IP address in nginx. |
| More than 6 instances can run out of database connections. | Each instance opens up to 15, and Postgres allows 100 by default. | PgBouncer, or smaller pools. |
| `/usage` for a whole year of a very busy org answers `503`. | It counts single rows. 2 million rows took about 0.8 s; a full year on `pro` is about 24 million, and the limit is 2 s. | A table of hourly totals. |
| The disk fills up. | There is one row per served request, and old rows are never deleted. | Monthly partitions, and delete old ones after the agreed time. |

## 4. Security

| What can happen | Why | What I would do |
|---|---|---|
| Someone on the network can read a key. | nginx serves plain HTTP. | HTTPS in front. |
| The Postgres and Redis ports are open on the host, with a dev password and no password. | `docker-compose.yml` is for development. | Don't publish them in production. |
| A leaked admin token gives full control, and we can't tell which operator did what. | All operators share one token, and admin actions are not recorded. | A login per operator and an audit log. |
| If the pepper leaks or changes, every key has to be issued again. | There is only one pepper. | Several pepper versions (designed, see below). |

## 5. Designed but not built

Cut to meet the 2 Jan deadline. `DESIGN.md` describes them.

- Several pepper versions (`KEY_PEPPERS`).
- `GET /metrics` and JSON request logs. nginx's access log is there.
- Our JSON error shape for nginx's own `502` and `504`. They are plain HTML and have no `X-Request-ID`.
- The 5 s key cache. Without it, a revoked key or a changed plan applies from the next request. I will add it only if the load test shows the key lookup is the bottleneck.

## 6. Known small bug

- An org name that contains a zero character (`\u0000`) answers `500` instead of `422`, because Postgres can't store it. Nothing is saved.
