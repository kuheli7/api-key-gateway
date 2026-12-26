"""G1. Limits are correct with several instances running."""

import asyncio
import re
import time
from collections import Counter

import httpx
import pytest

from guarantees.conftest import (
    INSTANCES,
    Answer,
    MakeOrg,
    ask,
    compose,
    gateway_client,
)


def at_once(key: str, requests: int) -> list[Answer]:
    """Send them all at the same time; each one tries again after a 503. Returns every answer."""
    answers: list[Answer] = []

    async def one(client: httpx.AsyncClient) -> None:
        while True:
            answers.append(await ask(client, key))
            if answers[-1].status != 503:
                return
            await asyncio.sleep(0.2)

    async def run() -> None:
        async with gateway_client(50) as client:
            await asyncio.gather(*(one(client) for _ in range(requests)))

    asyncio.run(run())
    return answers


def check_allowance(answers: list[Answer], left: int) -> None:
    """Never more than what was left. Fewer only if a failed request explains it: when a limiter
    call times out, Redis may have counted it already, and it is not given back (DESIGN.md 2.3)."""
    seen = Counter((a.status, a.error) for a in answers)
    served, refused = seen[200, ""], seen[429, "monthly_quota_exceeded"]
    failed = len(answers) - served - refused
    assert left - failed <= served <= left, seen
    print("served", served, "of", left, "refused", refused, "failed", failed)


def instances_used(requests: int) -> int:
    """How many different API instances nginx sent the last requests to."""
    lines = compose("logs", "--no-log-prefix", "--tail", str(requests), "nginx").splitlines()
    return len({m[1] for line in lines if (m := re.search(r"/v1/quote.*upstream=(\S+)", line))})


def check_every_window(served: list[Answer], rate: int, burst: int) -> None:
    """A request was let in somewhere between "sent" and "received". So all the requests that fit
    inside a window were let in during it, and the limit must hold for every possible window."""
    for first in served:
        inside = sorted(a.received for a in served if a.sent >= first.sent)
        for count, end in enumerate(inside, start=1):
            window = end - first.sent + 0.001  # Redis counts in whole milliseconds
            assert count <= burst + rate * window


def test_rate_limit_holds_in_every_window(make_org: MakeOrg) -> None:
    """40 clients of one org ask as fast as they can for 4 s. In any window of T seconds, no more
    than burst + rate x T get through, although three instances share the work."""
    rate, burst, seconds = 20, 20, 4
    org = make_org(rate, burst, 1_000_000)

    async def keep_asking(client: httpx.AsyncClient, until: float) -> list[Answer]:
        answers = []
        while time.perf_counter() < until:
            answers.append(await ask(client, org.key))
        return answers

    async def run() -> list[Answer]:
        async with gateway_client(40) as client:
            until = time.perf_counter() + seconds
            groups = await asyncio.gather(*(keep_asking(client, until) for _ in range(40)))
        return [answer for group in groups for answer in group]

    answers = asyncio.run(run())
    assert instances_used(len(answers)) == INSTANCES

    served = [a for a in answers if a.status == 200]
    check_every_window(served, rate, burst)
    # And it is not much stricter than promised: nearly everything the plan allows was served.
    assert len(served) >= 0.8 * (burst + rate * seconds)
    # The check itself works: it fails when twice the limit is served. A limiter that counted per
    # instance would serve three times the limit.
    with pytest.raises(AssertionError):
        check_every_window(served, rate // 2, burst // 2)


def test_monthly_allowance_is_exact(make_org: MakeOrg) -> None:
    """300 requests at once with an allowance of 100: exactly 100 are served."""
    org = make_org(1000, 1000, 100)
    answers = at_once(org.key, 300)
    check_allowance(answers, left=100)
    assert instances_used(len(answers)) == INSTANCES


def test_monthly_allowance_survives_a_redis_restart(make_org: MakeOrg) -> None:
    """Redis loses every counter. 60 of 100 were used before, so 40 are left, not 100."""
    org = make_org(1000, 1000, 100)
    before = Counter(a.status for a in at_once(org.key, 60))
    assert before[200] == 60
    compose("restart", "-t", "2", "redis")
    check_allowance(at_once(org.key, 150), left=40)
