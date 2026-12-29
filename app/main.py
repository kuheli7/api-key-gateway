import socket
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI
from redis.asyncio import Redis
from redis.asyncio.retry import Retry
from redis.backoff import NoBackoff
from sqlalchemy.ext.asyncio import async_sessionmaker

from app import admin, quotes, usage_api
from app.config import check_settings, redis_url
from app.db import make_engine
from app.errors import install_error_handling
from app.limiter import Limiter
from app.logs import set_up_logging

REDIS_TIMEOUT = 0.25  # seconds (DESIGN.md section 2.3)


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    check_settings()  # stop at once if a secret is missing
    engine = make_engine()
    app.state.sessionmaker = async_sessionmaker(engine, expire_on_commit=False)
    # For a single statement on its own: the key check and the usage write. One trip to Postgres
    # instead of three (BEGIN, statement, COMMIT), see PERF.md. The same connection pool. Not for
    # anything with SET LOCAL or several statements: those need a real transaction.
    app.state.autocommit = async_sessionmaker(
        engine.execution_options(isolation_level="AUTOCOMMIT")
    )
    redis = Redis.from_url(
        redis_url(),
        decode_responses=True,
        socket_timeout=REDIS_TIMEOUT,
        socket_connect_timeout=REDIS_TIMEOUT,
        # No retries: a retried limiter call could count the same request twice.
        retry=Retry(NoBackoff(), 0),
    )
    app.state.limiter = Limiter(redis, app.state.sessionmaker)
    yield
    await redis.aclose()
    await engine.dispose()


set_up_logging()
app = FastAPI(title="API-key gateway", lifespan=lifespan)
install_error_handling(app)
app.include_router(admin.router)
app.include_router(quotes.router)
app.include_router(usage_api.router)

# The container's hostname, so a response shows which instance behind nginx served it.
INSTANCE = socket.gethostname()


@app.get("/healthz")
def healthz() -> dict[str, str]:
    """Liveness check: the process is up and answering."""
    return {"status": "ok", "instance": INSTANCE}
