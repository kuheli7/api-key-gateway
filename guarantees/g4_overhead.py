"""G4: the gateway adds less than 10 ms (p95) to a request at 200 requests per second.

Not collected by `pytest guarantees`, because the result depends on the machine. Run it alone, with
nothing else running:

    DEBUG_TIMING=1 docker compose up -d --build --wait
    pytest guarantees/g4_overhead.py -s
"""

import asyncio
import random
import time
from dataclasses import dataclass
from statistics import quantiles

import httpx
import pytest

from guarantees.conftest import ADMIN, MakeOrg, gateway, gateway_client

RATE = 200  # requests per second, all orgs together
WARM_UP = 10  # seconds, not measured: connections open and month counters are built
MEASURED = 60  # seconds
ORGS = 200  # one request per second each, on average
LIMIT_MS = 10


@dataclass(frozen=True)
class Sample:
    status: int  # 0: no answer
    late_ms: float  # how late our own sender was
    end_to_end_ms: float  # from when the request was due, so a late start can't hide
    steps: dict[str, float]  # from the Server-Timing header, in ms


def parse_timing(header: str) -> dict[str, float]:
    """'gw;dur=4.10, key;dur=1.20' -> {'gw': 4.1, 'key': 1.2}"""
    pairs = (part.split(";dur=") for part in header.split(", ") if part)
    return {name: float(ms) for name, ms in pairs}


async def send_one(client: httpx.AsyncClient, key: str, due: float) -> Sample:
    late = time.monotonic() - due
    try:
        response = await client.get("/v1/quote", headers={"X-API-Key": key})
        status, header = response.status_code, response.headers.get("Server-Timing", "")
    except httpx.TransportError:
        status, header = 0, ""
    done = time.monotonic() - due
    return Sample(status, late * 1000, done * 1000, parse_timing(header))


async def send_at_a_fixed_rate(keys: list[str]) -> list[Sample]:
    """Every request leaves on schedule, even if earlier ones have no answer yet. Waiting for
    answers would send less when the gateway is slow, and make it look faster than it is."""
    async with gateway_client(RATE) as client:
        start = time.monotonic() + 0.5
        tasks = []
        for i in range(RATE * (WARM_UP + MEASURED)):
            due = start + i / RATE
            await asyncio.sleep(max(0.0, due - time.monotonic()))
            tasks.append(asyncio.create_task(send_one(client, random.choice(keys), due)))
        samples = await asyncio.gather(*tasks)
    return samples[RATE * WARM_UP :]


def p50_p95_p99(values: list[float]) -> tuple[float, float, float]:
    cuts = quantiles(values, n=100, method="inclusive")
    return cuts[49], cuts[94], cuts[98]


@pytest.fixture
def keys(make_org: MakeOrg) -> list[str]:
    """One key for each of many orgs, all on one plan whose limits are never reached."""
    first = make_org(100, 200, 1_000_000)
    org = gateway.get(f"/admin/orgs/{first.id}", headers=ADMIN).raise_for_status().json()
    others = [
        gateway.post("/admin/keys", headers=ADMIN, json={"plan": org["plan"]}).raise_for_status()
        for _ in range(ORGS - 1)
    ]
    return [first.key, *(response.json()["api_key"] for response in others)]


def test_overhead_under_10_ms_p95(keys: list[str]) -> None:
    samples = asyncio.run(send_at_a_fixed_rate(keys))

    # A 429 or an error skips steps, so it would make the numbers look better.
    failed = [s.status for s in samples if s.status != 200]
    assert not failed, f"{len(failed)} of {len(samples)} failed: {sorted(set(failed))}"
    assert all(s.steps for s in samples), "no Server-Timing header: start with DEBUG_TIMING=1"

    rows = {
        "key check": [s.steps["key"] for s in samples],
        "limit check": [s.steps["limit"] for s in samples],
        "usage write": [s.steps["write"] for s in samples],
        "gateway, all three": [s.steps["gw"] for s in samples],
        "end to end": [s.end_to_end_ms for s in samples],
        "sender late by": [s.late_ms for s in samples],
    }
    print(f"\n{len(samples)} requests in {MEASURED} s, all 200\n")
    print("| ms | p50 | p95 | p99 |\n|---|---|---|---|")
    for name, values in rows.items():
        p50, p95, p99 = p50_p95_p99(values)
        print(f"| {name} | {p50:.2f} | {p95:.2f} | {p99:.2f} |")

    assert p50_p95_p99(rows["sender late by"])[1] < 10, "this machine is too busy for a fair test"
    assert p50_p95_p99(rows["gateway, all three"])[1] < LIMIT_MS
