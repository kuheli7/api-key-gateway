"""The first migration creates the tables and seeds the plans, and can be undone.

Needs Postgres: `docker compose up -d postgres` locally; CI starts its own.
"""

import asyncio
import os
from collections.abc import Iterator

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import inspect, text
from sqlalchemy.engine import Connection
from sqlalchemy.ext.asyncio import create_async_engine

TEST_DATABASE_URL = os.environ.get(
    "TEST_DATABASE_URL", "postgresql+asyncpg://gateway:gateway@localhost:5434/gateway_test"
)


@pytest.fixture
def alembic_config(monkeypatch: pytest.MonkeyPatch) -> Iterator[Config]:
    monkeypatch.setenv("DATABASE_URL", TEST_DATABASE_URL)
    config = Config("alembic.ini")
    command.downgrade(config, "base")
    yield config
    command.downgrade(config, "base")


def table_names(connection: Connection) -> set[str]:
    return set(inspect(connection).get_table_names())


async def read_db() -> tuple[set[str], list[tuple[str, int, int, int]]]:
    engine = create_async_engine(TEST_DATABASE_URL)
    async with engine.connect() as conn:
        tables = await conn.run_sync(table_names)
        plans: list[tuple[str, int, int, int]] = []
        if "plans" in tables:
            result = await conn.execute(
                text("SELECT name, rate_per_sec, burst, monthly_quota FROM plans ORDER BY id")
            )
            plans = [(r[0], r[1], r[2], r[3]) for r in result]
    await engine.dispose()
    return tables, plans


def test_upgrade_creates_tables_and_seeds_plans(alembic_config: Config) -> None:
    command.upgrade(alembic_config, "head")
    tables, plans = asyncio.run(read_db())
    assert {"plans", "orgs", "api_keys", "usage_events"} <= tables
    assert plans == [
        ("free", 5, 10, 1_000),
        ("standard", 20, 40, 100_000),
        ("pro", 100, 200, 2_000_000),
    ]


def test_downgrade_removes_tables(alembic_config: Config) -> None:
    command.upgrade(alembic_config, "head")
    command.downgrade(alembic_config, "base")
    tables, _ = asyncio.run(read_db())
    assert not {"plans", "orgs", "api_keys", "usage_events"} & tables
