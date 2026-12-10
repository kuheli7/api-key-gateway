import os
from collections.abc import AsyncIterator

from fastapi import Request
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

DEFAULT_DATABASE_URL = "postgresql+asyncpg://gateway:gateway@localhost:5434/gateway"


def database_url() -> str:
    """Where Postgres is. Compose sets DATABASE_URL; the default is for running on the host."""
    return os.environ.get("DATABASE_URL", DEFAULT_DATABASE_URL)


async def get_session(request: Request) -> AsyncIterator[AsyncSession]:
    """One database session per request (FastAPI dependency). The engine is made at startup."""
    maker: async_sessionmaker[AsyncSession] = request.app.state.sessionmaker
    async with maker() as session:
        yield session
