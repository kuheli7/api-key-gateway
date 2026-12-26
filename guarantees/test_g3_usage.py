"""G3. Reported usage matches the requests served, across restarts and retries."""

import asyncio
from collections import Counter

import httpx

from guarantees.conftest import (
    Answer,
    MakeOrg,
    ask,
    compose,
    docker,
    gateway,
    gateway_client,
    sql,
    wait_for_every_instance,
)


def may_have_counted(answer: Answer) -> bool:
    """No clear answer: the row may or may not have been committed (DESIGN.md G3)."""
    return answer.status in (0, 502, 504) or answer.error == "usage_unconfirmed"


def test_usage_matches_what_clients_received(make_org: MakeOrg) -> None:
    """12 clients keep asking, and try again after every failure, while an API instance is
    killed and Redis and Postgres are restarted."""
    org = make_org(150, 50, 1_000_000)
    answers: list[Answer] = []
    done = asyncio.Event()

    async def client_loop(client: httpx.AsyncClient) -> None:
        while not done.is_set():
            answer = await ask(client, org.key)
            answers.append(answer)
            await asyncio.sleep(0.03 if answer.status == 200 else 0.1)

    async def break_things() -> None:
        victim = compose("ps", "-q", "api").split()[0]
        try:
            await asyncio.sleep(1.5)
            await asyncio.to_thread(docker, "kill", victim)  # SIGKILL: nothing is finished off
            await asyncio.sleep(1.5)
            await asyncio.to_thread(compose, "restart", "-t", "2", "redis")
            await asyncio.sleep(1.5)
            await asyncio.to_thread(compose, "restart", "-t", "2", "postgres")
        finally:
            await asyncio.to_thread(docker, "start", victim)
        await asyncio.sleep(3)

    async def run() -> None:
        async with gateway_client(12) as client:
            loops = [asyncio.create_task(client_loop(client)) for _ in range(12)]
            try:
                await break_things()
            finally:
                done.set()
                await asyncio.gather(*loops)

    asyncio.run(run())
    wait_for_every_instance()

    seen = Counter((a.status, a.error) for a in answers)
    print(dict(seen))
    # The failures really happened, and none of them was an unexplained 500.
    assert {a.status for a in answers} <= {0, 200, 429, 502, 503, 504}, seen
    assert any(a.status not in (200, 429) for a in answers), seen

    served = {a.request_id for a in answers if a.status == 200}
    unclear = [a for a in answers if may_have_counted(a)]
    not_counted = {a.request_id for a in answers if a.status != 200 and not may_have_counted(a)}
    rows = set(sql(f"SELECT request_id FROM usage_events WHERE org_id = '{org.id}'"))

    assert served <= rows  # everything a client received was counted
    assert rows.isdisjoint(not_counted)  # nothing we refused was counted
    assert len(rows - served) <= len(unclear)  # any extra row belongs to an unclear answer
    # GET /usage reports exactly those rows: one per request, never two.
    usage = gateway.get("/usage", headers={"X-API-Key": org.key}).json()
    assert usage["used"] == usage["total"] == len(rows)
