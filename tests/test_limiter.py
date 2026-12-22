"""Rate limit and monthly allowance (DESIGN.md section 1, step 2, and section 2.1)."""

import asyncio
import math
import time
import uuid
from collections.abc import Awaitable, Callable, Iterator
from datetime import UTC, datetime, timedelta
from typing import TypeVar

import pytest
import redis
from fastapi.testclient import TestClient
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.errors import ApiError
from app.limiter import Admission, Limiter, Limits, month_start, next_month, quota_key
from app.main import app
from tests.conftest import TEST_DATABASE_URL, TEST_REDIS_URL, run_sql

MakeKey = Callable[[int, int, int], tuple[str, uuid.UUID]]
T = TypeVar("T")


@pytest.fixture
def make_key(client: TestClient, admin_headers: dict[str, str]) -> Iterator[MakeKey]:
    """A key on a new plan with the given rate, burst and monthly allowance."""
    plans: list[str] = []

    def make(rate_per_sec: int, burst: int, monthly_quota: int) -> tuple[str, uuid.UUID]:
        name = f"test-{uuid.uuid4().hex[:8]}"
        plan = {
            "name": name,
            "rate_per_sec": rate_per_sec,
            "burst": burst,
            "monthly_quota": monthly_quota,
        }
        assert client.post("/admin/plans", headers=admin_headers, json=plan).status_code == 201
        plans.append(name)
        body = client.post("/admin/keys", headers=admin_headers, json={"plan": name}).json()
        return body["api_key"], uuid.UUID(body["org_id"])

    yield make
    # The shared fixture keeps plans, so remove these and everything that uses them.
    asyncio.run(run_sql("TRUNCATE usage_events, api_keys, orgs"))
    for name in plans:
        asyncio.run(run_sql("DELETE FROM plans WHERE name = :name", {"name": name}))


def bearer(key: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {key}"}


def month_count(org_id: uuid.UUID) -> str | None:
    with redis.Redis.from_url(TEST_REDIS_URL, decode_responses=True) as r:
        value: str | None = r.get(quota_key(org_id, datetime.now(UTC)))
        return value


class CountingLimiter(Limiter):
    """Counts how many times the month counter is rebuilt from Postgres."""

    rebuilds_run = 0

    async def count_usage(self, org_id: uuid.UUID, admitted_at: datetime) -> int:
        self.rebuilds_run += 1
        return await super().count_usage(org_id, admitted_at)


async def with_limiter(
    use: Callable[[CountingLimiter], Awaitable[T]],
) -> T:
    """Run `use` with a limiter of its own (the app's one lives in TestClient's thread)."""
    client = Redis.from_url(TEST_REDIS_URL, decode_responses=True)
    engine = create_async_engine(TEST_DATABASE_URL)
    try:
        return await use(CountingLimiter(client, async_sessionmaker(engine)))
    finally:
        await client.aclose()
        await engine.dispose()


async def outcome(limiter: Limiter, org_id: uuid.UUID, limits: Limits) -> str:
    try:
        await limiter.admit(org_id, limits)
    except ApiError as e:
        return e.code
    return "ok"


def test_headers_on_success(client: TestClient, make_key: MakeKey) -> None:
    key, org_id = make_key(20, 40, 1000)
    response = client.get("/v1/quote", headers=bearer(key))
    assert response.status_code == 200
    h = response.headers
    assert (h["RateLimit-Limit"], h["RateLimit-Remaining"]) == ("40", "39")
    assert (h["X-Quota-Limit"], h["X-Quota-Remaining"]) == ("1000", "999")
    seconds_left = (next_month(datetime.now(UTC)) - datetime.now(UTC)).total_seconds()
    assert abs(int(h["X-Quota-Reset"]) - seconds_left) < 60
    assert month_count(org_id) == "1"


def test_monthly_allowance(client: TestClient, make_key: MakeKey) -> None:
    key, _ = make_key(1000, 1000, 3)
    for _ in range(3):
        assert client.get("/v1/quote", headers=bearer(key)).status_code == 200
    response = client.get("/v1/quote", headers=bearer(key))
    assert response.status_code == 429
    body = response.json()
    assert body["error"] == "monthly_quota_exceeded"
    resets_at = next_month(datetime.now(UTC)).isoformat().replace("+00:00", "Z")
    assert body["details"] == {"resets_at": resets_at}
    assert response.headers["X-Quota-Remaining"] == "0"
    assert response.headers["Retry-After"] == response.headers["X-Quota-Reset"]


def test_rate_limit_under_concurrency(client: TestClient) -> None:
    """20 requests at once with a burst of 5 and 1 token a second: no more than the bucket
    allows gets through, however the requests interleave."""
    org_id, limits = uuid.uuid4(), Limits(rate_per_sec=1, burst=5, monthly_quota=1000)
    with redis.Redis.from_url(TEST_REDIS_URL) as r:
        r.set(quota_key(org_id, datetime.now(UTC)), 0)  # skip the rebuild in this test

    async def burst(limiter: Limiter) -> tuple[list[str], float]:
        start = time.monotonic()
        results = await asyncio.gather(*(outcome(limiter, org_id, limits) for _ in range(20)))
        return results, time.monotonic() - start

    results, elapsed = asyncio.run(with_limiter(burst))
    admitted = results.count("ok")
    assert limits.burst <= admitted <= limits.burst + math.floor(limits.rate_per_sec * elapsed)
    assert results.count("rate_limited") == 20 - admitted


def test_rate_limited_answer(client: TestClient) -> None:
    org_id, limits = uuid.uuid4(), Limits(rate_per_sec=1, burst=1, monthly_quota=1000)
    with redis.Redis.from_url(TEST_REDIS_URL) as r:
        r.set(quota_key(org_id, datetime.now(UTC)), 0)

    async def twice(limiter: Limiter) -> ApiError:
        await limiter.admit(org_id, limits)
        with pytest.raises(ApiError) as caught:
            await limiter.admit(org_id, limits)
        return caught.value

    error = asyncio.run(with_limiter(twice))
    assert (error.status, error.code) == (429, "rate_limited")
    retry_after_ms = error.details["retry_after_ms"]
    assert isinstance(retry_after_ms, int) and 0 < retry_after_ms <= 1000
    assert error.headers["Retry-After"] == "1"  # rounded up, at least 1
    assert error.headers["RateLimit-Remaining"] == "0"


def test_counter_rebuilt_from_postgres(client: TestClient, make_key: MakeKey) -> None:
    """A missing counter (Redis restarted) is rebuilt from usage_events, this month only."""
    key, org_id = make_key(1000, 1000, 3)
    key_id = key.split("_")[1]
    now = datetime.now(UTC)
    for ts in (now, now, month_start(now) - timedelta(seconds=1)):  # 2 this month, 1 before
        sql = "INSERT INTO usage_events VALUES (gen_random_uuid(), :org, :key, :ts)"
        asyncio.run(run_sql(sql, {"org": org_id, "key": key_id, "ts": ts}))

    assert client.get("/v1/quote", headers=bearer(key)).status_code == 200  # 2 + 1 = 3
    assert month_count(org_id) == "3"
    response = client.get("/v1/quote", headers=bearer(key))
    assert response.json()["error"] == "monthly_quota_exceeded"


def test_only_one_request_rebuilds(client: TestClient, make_key: MakeKey) -> None:
    _, org_id = make_key(1000, 1000, 3)
    limits = Limits(rate_per_sec=1000, burst=1000, monthly_quota=3)
    sql = "INSERT INTO usage_events SELECT gen_random_uuid(), org_id, key_id, now() FROM api_keys"
    for _ in range(2):
        asyncio.run(run_sql(sql))

    async def five_at_once(limiter: CountingLimiter) -> tuple[list[str], int]:
        results = await asyncio.gather(*(outcome(limiter, org_id, limits) for _ in range(5)))
        return list(results), limiter.rebuilds_run

    results, rebuilds_run = asyncio.run(with_limiter(five_at_once))
    assert rebuilds_run == 1
    assert sorted(results) == ["monthly_quota_exceeded"] * 4 + ["ok"]
    assert month_count(org_id) == "3"


def test_failed_request_gives_the_count_back(client: TestClient, make_key: MakeKey) -> None:
    key, org_id = make_key(20, 40, 1000)
    assert client.get("/v1/quote", headers=bearer(key)).status_code == 200
    response = client.get("/v1/quote", params={"symbol": "1"}, headers=bearer(key))
    assert response.status_code == 422
    assert response.headers["X-Quota-Remaining"] == "999"  # given back
    assert response.headers["RateLimit-Remaining"] == "38"  # the rate token stays used
    assert month_count(org_id) == "1"


def test_give_back_never_goes_below_zero(client: TestClient) -> None:
    org_id, now = uuid.uuid4(), datetime.now(UTC)
    admission = Admission(org_id, Limits(1, 1, 1), now, quota_key(org_id, now), 0, 1, 0)

    async def give_back(limiter: Limiter) -> None:
        await limiter.give_back(admission)

    asyncio.run(with_limiter(give_back))  # Redis restarted: the counter is missing
    assert month_count(org_id) is None
    with redis.Redis.from_url(TEST_REDIS_URL) as r:
        r.set(admission.quota_key, 0)
    asyncio.run(with_limiter(give_back))
    assert month_count(org_id) == "0"


def test_redis_down_fails_closed(
    client: TestClient, make_key: MakeKey, monkeypatch: pytest.MonkeyPatch
) -> None:
    key, _ = make_key(20, 40, 1000)
    monkeypatch.setenv("REDIS_URL", "redis://localhost:6399/1")  # nothing listens there
    with TestClient(app) as no_redis:
        response = no_redis.get("/v1/quote", headers=bearer(key))
    assert response.status_code == 503
    assert response.json()["error"] == "unavailable"
    assert response.headers["Retry-After"] == "1"
