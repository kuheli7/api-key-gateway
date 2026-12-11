import socket
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app import admin, quotes
from app.config import key_pepper
from app.db import database_url


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    key_pepper()  # fail at startup, not at the first request, if KEY_PEPPER is missing
    engine = create_async_engine(database_url())
    app.state.sessionmaker = async_sessionmaker(engine, expire_on_commit=False)
    yield
    await engine.dispose()


app = FastAPI(title="API-key gateway", lifespan=lifespan)
app.include_router(admin.router)
app.include_router(quotes.router)

# The container's hostname, so a response shows which instance behind nginx served it.
INSTANCE = socket.gethostname()


@app.get("/healthz")
def healthz() -> dict[str, str]:
    """Liveness check: the process is up and answering."""
    return {"status": "ok", "instance": INSTANCE}
