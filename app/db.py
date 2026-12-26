import os
from collections.abc import AsyncIterator

from fastapi import Request
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

DEFAULT_DATABASE_URL = "postgresql+asyncpg://gateway:gateway@localhost:5434/gateway"


def database_url() -> str:
    """Where Postgres is. Compose sets DATABASE_URL; the default is for running on the host."""
    return os.environ.get("DATABASE_URL", DEFAULT_DATABASE_URL)


# DESIGN.md section 2.3. A request waits at most POOL_TIMEOUT for a free connection, and
# Postgres stops any statement after STATEMENT_TIMEOUT_MS (the counter rebuild raises it for
# its own query). Opening a new connection gets a little longer on a slow machine.
POOL_TIMEOUT = 0.5
CONNECT_TIMEOUT = 2.0
STATEMENT_TIMEOUT_MS = 500


def make_engine() -> AsyncEngine:
    return create_async_engine(
        database_url(),
        pool_timeout=POOL_TIMEOUT,
        hide_parameters=True,  # no values from a query in error texts, which end up in logs
        connect_args={
            "timeout": CONNECT_TIMEOUT,
            "server_settings": {"statement_timeout": str(STATEMENT_TIMEOUT_MS)},
        },
    )


async def get_session(request: Request) -> AsyncIterator[AsyncSession]:
    """One database session per request (FastAPI dependency). The engine is made at startup."""
    maker: async_sessionmaker[AsyncSession] = request.app.state.sessionmaker
    async with maker() as session:
        yield session
