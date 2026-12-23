"""Shared test setup. Tests run against the gateway_test database, never the app's own data."""

import asyncio
import os
import uuid
from collections.abc import Callable, Iterator
from datetime import UTC, datetime

import pytest
import redis
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from app.limiter import quota_key
from app.main import app

TEST_DATABASE_URL = os.environ.get(
    "TEST_DATABASE_URL", "postgresql+asyncpg://gateway:gateway@localhost:5434/gateway_test"
)
# Redis database 1, so the tests never touch the app's counters in database 0.
TEST_REDIS_URL = os.environ.get("TEST_REDIS_URL", "redis://localhost:6380/1")
TEST_PEPPER = "test-pepper"
TEST_ADMIN_TOKEN = "test-admin-token"

# The app reads these at startup and per request (not at import), so setting them here works.
os.environ["DATABASE_URL"] = TEST_DATABASE_URL
os.environ["REDIS_URL"] = TEST_REDIS_URL
os.environ["KEY_PEPPER"] = TEST_PEPPER
os.environ["ADMIN_TOKEN"] = TEST_ADMIN_TOKEN
os.environ["APP_ENV"] = "dev"


async def empty_tables() -> None:
    """Remove orgs, keys and usage; keep the seeded plans."""
    engine = create_async_engine(TEST_DATABASE_URL)
    async with engine.begin() as conn:
        await conn.execute(text("TRUNCATE usage_events, api_keys, orgs"))
    await engine.dispose()


@pytest.fixture
def client() -> Iterator[TestClient]:
    command.upgrade(Config("alembic.ini"), "head")
    asyncio.run(empty_tables())
    with redis.Redis.from_url(TEST_REDIS_URL) as r:
        r.flushdb()
    with TestClient(app) as test_client:  # "with" runs startup, which makes the DB engine
        yield test_client


@pytest.fixture
def admin_headers() -> dict[str, str]:
    return {"X-Admin-Token": TEST_ADMIN_TOKEN}


async def run_sql(sql: str, params: dict[str, object] | None = None) -> None:
    """Change the test database directly (e.g. revoke a key before there is an endpoint for it)."""
    engine = create_async_engine(TEST_DATABASE_URL)
    async with engine.begin() as conn:
        await conn.execute(text(sql), params or {})
    await engine.dispose()


async def fetch_sql(sql: str, params: dict[str, object] | None = None) -> list[tuple[object, ...]]:
    """Read from the test database directly."""
    engine = create_async_engine(TEST_DATABASE_URL)
    async with engine.connect() as conn:
        rows = [tuple(row) for row in await conn.execute(text(sql), params or {})]
    await engine.dispose()
    return rows


MakeKey = Callable[[int, int, int], tuple[str, uuid.UUID]]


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
