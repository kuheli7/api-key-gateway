# PERF

Guarantee G4: the gateway adds less than 10 ms (p95) to a request at 200 requests per second.

Status, 28 Dec 2026: **baseline measured, fix pending.** Next: fix the slowest part, then measure before and after on the same machine.

## How it is measured

* The full stack from `docker compose`: nginx, 3 API instances, Postgres and Redis.
* 200 orgs with one key each, 200 requests per second in total: 10 s of warm-up, then 60 s measured (12,000 requests).
* Every request leaves on schedule, even if earlier ones have no answer yet. So a slow gateway can't slow the test down and look faster than it is.
* Each API instance times its own steps and returns them in a `Server-Timing` header (only with `DEBUG_TIMING=1`). "Gateway" is the key check, the limit check and the usage write added up.
* "End to end" is what the client sees. It also includes nginx, FastAPI and the load script itself.
* The run fails if any answer is not a `200`, because a `429` skips the usage write and would make the numbers look better.

To run it: `gh workflow run load.yml` (on GitHub's machines), or see the top of `guarantees/g4_overhead.py`.

## Baseline (commit `de7d308`)

[Three runs](https://github.com/kuheli7/api-key-gateway/actions/runs/52299513800) on three GitHub machines with 4 CPUs and 16 GB each. All 36,000 answers were `200`.

| p95 in ms | Run 1 | Run 2 | Run 3 |
|---|---|---|---|
| Key check | 0.79 | 1.80 | 1.24 |
| Limit check | 0.23 | 0.46 | 0.33 |
| Usage write | 1.53 | 2.15 | 1.64 |
| **Gateway** | **2.71** | **4.45** | **3.30** |
| End to end | 5.36 | 9.53 | 7.59 |

| Gateway in ms | Run 1 | Run 2 | Run 3 |
|---|---|---|---|
| p50 | 1.55 | 3.27 | 2.45 |
| p99 | 9.35 | 6.01 | 4.86 |

Run 1 had a faster processor (EPYC 9V45) than run 2 (EPYC 7763), so runs on different machines can't be compared to show that a fix works.

## Where the time goes

At p50, about 50% is the usage write, 40% the key check and 10% the limit check. So nearly all of it is Postgres, not Redis.

* **Key check:** a single read, but it runs inside a transaction, so it should cost three trips to Postgres (begin, read, roll back) where one is enough. This is the first thing to try.
* **Usage write:** it waits until Postgres has the row safely on disk. Turning that off, or writing the row after the answer, would be faster but would break G3 (usage matches requests served), so I won't do either.

## What this does not show

* The database was almost empty. A usage table with millions of rows may be slower to write to.
* Everything ran on one machine, so there is no real network time between the parts.
