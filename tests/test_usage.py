"""Usage rows, the 3 s limit and Postgres outages (DESIGN.md sections 1, 2.1 and 2.3)."""

import asyncio
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime

import asyncpg
import pytest
from fastapi import FastAPI
from fastapi.responses import StreamingResponse
from fastapi.testclient import TestClient
from sqlalchemy.exc import InternalError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app import errors, usage
from app.errors import install_error_handling
from app.keys import generate_key
from app.limiter import Admission, Limits
from app.main import app
from tests.conftest import MakeKey, bearer, fetch_sql, month_count


def usage_rows(org_id: uuid.UUID) -> list[tuple[object, ...]]:
    sql = "SELECT request_id, key_id, ts FROM usage_events WHERE org_id = :org ORDER BY ts"
    return asyncio.run(fetch_sql(sql, {"org": org_id}))


def test_served_requests_are_recorded(client: TestClient, make_key: MakeKey) -> None:
    key, org_id = make_key(20, 40, 1000)
    served = [client.get("/v1/quote", headers=bearer(key)) for _ in range(3)]
    assert [r.status_code for r in served] == [200, 200, 200]

    rows = usage_rows(org_id)
    # One row per 200, under the id the client got in X-Request-ID, for the key that was used.
    assert {str(r[0]) for r in rows} == {r.headers["X-Request-ID"] for r in served}
    assert {r[1] for r in rows} == {key.split("_")[1]}
    assert month_count(org_id) == "3"  # Redis and Postgres agree


def test_rejected_requests_are_not_recorded(client: TestClient, make_key: MakeKey) -> None:
    key, org_id = make_key(1000, 1000, 1)
    assert client.get("/v1/quote", params={"symbol": "1"}, headers=bearer(key)).status_code == 422
    assert client.get("/v1/quote", headers=bearer(key)).status_code == 200
    assert client.get("/v1/quote", headers=bearer(key)).status_code == 429
    assert client.get("/v1/quote", headers=bearer(key + "x")).status_code == 401
    assert len(usage_rows(org_id)) == 1


def test_lost_commit_reply_is_not_counted_twice(
    client: TestClient, make_key: MakeKey, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Postgres commits, but the reply never arrives: the retry must not add a second row."""
    key, org_id = make_key(20, 40, 1000)
    real_insert = usage.insert_usage
    calls = 0

    async def reply_lost_once(
        maker: async_sessionmaker[AsyncSession], row: dict[str, object]
    ) -> None:
        nonlocal calls
        calls += 1
        await real_insert(maker, row)
        if calls == 1:
            raise ConnectionResetError("connection broke after the commit")

    monkeypatch.setattr(usage, "insert_usage", reply_lost_once)
    assert client.get("/v1/quote", headers=bearer(key)).status_code == 200
    assert calls == 2
    assert len(usage_rows(org_id)) == 1


def test_write_that_fails_twice_is_unconfirmed(
    client: TestClient, make_key: MakeKey, monkeypatch: pytest.MonkeyPatch
) -> None:
    key, org_id = make_key(20, 40, 1000)

    async def always_fails(maker: async_sessionmaker[AsyncSession], row: dict[str, object]) -> None:
        raise ConnectionResetError("Postgres went away")

    monkeypatch.setattr(usage, "insert_usage", always_fails)
    response = client.get("/v1/quote", headers=bearer(key))
    assert response.status_code == 503
    assert response.json()["error"] == "usage_unconfirmed"
    assert response.headers["Retry-After"] == "1"
    # The row may exist in a real failure, so the month count is not given back.
    assert month_count(org_id) == "1"


def test_deadline_answers_503(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(errors, "REQUEST_DEADLINE", 0.2)
    slow_app = FastAPI()
    install_error_handling(slow_app)

    @slow_app.get("/slow")
    async def slow() -> None:
        await asyncio.sleep(5)

    with TestClient(slow_app) as slow_client:
        response = slow_client.get("/slow")
    assert response.status_code == 503
    assert response.json()["error"] == "unavailable"
    assert response.headers["Retry-After"] == "1"
    assert response.headers["X-Request-ID"] == response.json()["request_id"]


def test_deadline_does_not_cut_off_a_started_answer(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(errors, "REQUEST_DEADLINE", 0.2)
    app_with_slow_body = FastAPI()
    install_error_handling(app_with_slow_body)

    async def body() -> AsyncIterator[str]:
        yield "first "
        await asyncio.sleep(0.5)
        yield "last"

    @app_with_slow_body.get("/slow-body")
    async def slow_body() -> StreamingResponse:
        return StreamingResponse(body())

    with TestClient(app_with_slow_body) as slow_client:
        response = slow_client.get("/slow-body")
    assert (response.status_code, response.text) == (200, "first last")


@pytest.mark.parametrize(
    "error",
    [
        asyncpg.CannotConnectNowError("the database system is starting up"),
        asyncpg.TooManyConnectionsError("too many clients already"),
        InternalError("SELECT 1", None, Exception("another operation is in progress")),
        ConnectionRefusedError(),
    ],
    ids=lambda error: type(error).__name__,
)
def test_postgres_restarting_is_a_503(error: Exception) -> None:
    broken_app = FastAPI()
    install_error_handling(broken_app)

    @broken_app.get("/broken")
    async def broken() -> None:
        raise error

    with TestClient(broken_app) as broken_client:
        response = broken_client.get("/broken")
    assert (response.status_code, response.json()["error"]) == (503, "unavailable")
    assert response.headers["Retry-After"] == "1"


def test_deadline_during_the_usage_write(
    client: TestClient, make_key: MakeKey, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Time runs out in the middle of the write: the write is retried, never left half-way,
    so the client never gets "unavailable" (which means "not counted") for a counted request."""
    key, org_id = make_key(20, 40, 1000)
    assert client.get("/v1/quote", headers=bearer(key)).status_code == 200  # warm up
    real_insert = usage.insert_usage
    calls = 0

    async def first_write_hangs(
        maker: async_sessionmaker[AsyncSession], row: dict[str, object]
    ) -> None:
        nonlocal calls
        calls += 1
        if calls == 1:
            await asyncio.sleep(10)
        await real_insert(maker, row)

    monkeypatch.setattr(usage, "insert_usage", first_write_hangs)
    monkeypatch.setattr(errors, "REQUEST_DEADLINE", 1.0)
    response = client.get("/v1/quote", headers=bearer(key))
    assert response.status_code == 200
    assert calls == 2
    assert len(usage_rows(org_id)) == 2


def test_deadline_during_the_retry_is_unconfirmed(monkeypatch: pytest.MonkeyPatch) -> None:
    """The first write fails and time runs out in the retry. That row may be committed, so the
    client must not get "unavailable", which means "not counted"."""
    calls = 0

    async def fails_then_hangs(
        maker: async_sessionmaker[AsyncSession], row: dict[str, object]
    ) -> None:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise ConnectionResetError("connection broke")
        await asyncio.sleep(5)

    monkeypatch.setattr(usage, "insert_usage", fails_then_hangs)
    monkeypatch.setattr(errors, "REQUEST_DEADLINE", 0.2)
    writing_app = FastAPI()
    install_error_handling(writing_app)

    @writing_app.get("/write")
    async def write() -> None:
        admission = Admission(uuid.uuid4(), Limits(1, 1, 1), datetime.now(UTC), "quota", 0, 1, 0)
        await usage.record_usage(async_sessionmaker(), uuid.uuid4(), "key", admission)

    with TestClient(writing_app) as writing_client:
        response = writing_client.get("/write")
    assert (response.status_code, response.json()["error"]) == (503, "usage_unconfirmed")
    assert calls == 2


def test_postgres_down_fails_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DATABASE_URL", "postgresql+asyncpg://gateway:gateway@localhost:5499/x")
    with TestClient(app) as no_postgres:
        response = no_postgres.get("/v1/quote", headers=bearer(generate_key().api_key))
    assert response.status_code == 503
    assert response.json()["error"] == "unavailable"
    assert response.headers["Retry-After"] == "1"
