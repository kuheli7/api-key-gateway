# PERF

Guarantee G4: the gateway adds less than 10 ms (p95) to a request at 200 requests per second.

**Result, 29 Dec 2026: 2.1 to 4.4 ms.** With Postgres one network hop away (1 ms) it is 4.1 to 9.8 ms; before the fix it was 8.9 to 11.4 ms. It does not hold on a machine with a slow disk, see below.

## How it is measured

* The full stack from `docker compose` on GitHub's machines (4 CPUs, 16 GB): nginx, 3 API instances, Postgres and Redis.
* 200 orgs with one key each, 200 requests per second in total: 10 s of warm-up, then 60 s measured (12,000 requests).
* Every request leaves on schedule, even if earlier ones have no answer yet. So a slow gateway can't slow the test down and look faster than it is.
* Each API instance times its own steps and returns them in a `Server-Timing` header (only with `DEBUG_TIMING=1`). "Gateway" is the key check, the limit check and the usage write added up.
* A run fails if any answer is not a `200`, or if the load script itself falls behind schedule.
* To compare two versions, both run on the same machine, each on a fresh stack. Half of the machines start with the new version.

To run it: `gh workflow run load.yml`, with `-f postgres_delay_ms=1` for the network delay. On your own machine, see the top of `guarantees/g4_overhead.py`.

## Baseline (28 Dec, commit `de7d308`)

[Three machines](https://github.com/kuheli7/api-key-gateway/actions/runs/52299513800): gateway p95 of 2.71, 4.45 and 3.30 ms. About 50% was the usage write, 40% the key check and 10% the limit check. So nearly all of it is Postgres, not Redis.

## The bottleneck: three trips to Postgres for one statement

The key check is one `SELECT` and the usage write is one `INSERT`. SQLAlchemy puts each in a transaction, so each took three trips: `BEGIN`, the statement, then `ROLLBACK` or `COMMIT`. That is six trips per request.

**The fix:** these two run in autocommit, so each takes one trip (`app.state.autocommit` in `app/main.py`). G3 still holds: Postgres commits the row before it replies, exactly as before. The guarantee tests pass, and `test_a_quote_opens_no_transaction` keeps it this way.

## Before and after

**Postgres on the same machine** ([run](https://github.com/kuheli7/api-key-gateway/actions/runs/52498507098)). A trip costs almost nothing here, so the gain is small and close to normal variation:

| Gateway p95 in ms | Before | After |
|---|---|---|
| EPYC 7763 | 3.09 | 2.61 |
| Xeon 6975P-C | 2.31 | 2.14 |
| Xeon 6975P-C | 2.31 | 2.06 |
| EPYC 9V45 | 4.15 | 4.38 |

**Postgres 1 ms away**, as if it were on another machine ([run 1](https://github.com/kuheli7/api-key-gateway/actions/runs/52500124255), [run 2](https://github.com/kuheli7/api-key-gateway/actions/runs/52500974985)). This is closer to real use:

| Gateway in ms | p50 before | p50 after | p95 before | p95 after |
|---|---|---|---|---|
| Xeon 6975P-C | 8.32 | 3.92 | 8.85 | 4.30 |
| EPYC 9V45 | 7.89 | 3.44 | 8.81 | 4.10 |
| EPYC 7763 | 9.64 | 5.10 | **11.40** | 6.10 |
| EPYC 7763 | 9.41 | 4.79 | **11.00** | 5.87 |
| Xeon 8573C | 9.00 | 4.35 | 9.85 | 9.81 |

The time halves, which matches four fewer trips of about 1.1 ms each. The old version missed the 10 ms on two machines. On the last one the disk was slower while the new version ran (0.47 ms per flush instead of 0.17 ms), which is why its p95 did not improve.

## Where it does not hold

4 of the 16 machines I got had an EPYC 9V74 processor, and on all four the gateway's p95 was over 10 ms, whichever version ran (12.6 to 160 ms). Every request still got a `200`. Only the usage write was much slower, not the reads, so I think the cause is a slow disk: the write waits until the row is safely on disk. I had not added the disk timing yet when I got these machines, so this is not proven.

I won't stop waiting for the disk (`synchronous_commit = off`, or writing the row after the answer). It would be faster, but a crash could lose usage that was already served, which breaks G3.

## What this does not show

* The database was almost empty. A usage table with millions of rows may be slower to write to.
* The network delay is simulated, and only between the API and Postgres.
