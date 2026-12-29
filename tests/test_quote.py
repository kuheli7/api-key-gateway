"""GET /v1/quote: only a valid, live key gets a quote, and every bad key gets the same 401."""

import asyncio
from datetime import UTC, datetime

import pytest
from asyncpg.transaction import Transaction
from fastapi.testclient import TestClient

from app.quotes import dummy_quote
from tests.conftest import run_sql


@pytest.fixture
def api_key(client: TestClient, admin_headers: dict[str, str]) -> str:
    key: str = client.post("/admin/keys", headers=admin_headers).json()["api_key"]
    return key


def bearer(key: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {key}"}


def test_valid_key_gets_a_quote(client: TestClient, api_key: str) -> None:
    for headers in (bearer(api_key), {"X-API-Key": api_key}):
        response = client.get("/v1/quote", headers=headers)
        assert response.status_code == 200
        body = response.json()
        assert body["symbol"] == "ACME"
        assert body["currency"] == "USD"
        assert 10 <= body["price"] < 1000


def test_timing_header_only_when_asked_for(
    client: TestClient, api_key: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert "Server-Timing" not in client.get("/v1/quote", headers=bearer(api_key)).headers
    monkeypatch.setenv("DEBUG_TIMING", "1")
    header = client.get("/v1/quote", headers=bearer(api_key)).headers["Server-Timing"]
    ms = {part.split(";dur=")[0]: float(part.split(";dur=")[1]) for part in header.split(", ")}
    assert list(ms) == ["gw", "key", "limit", "write"]
    assert ms["gw"] == pytest.approx(ms["key"] + ms["limit"] + ms["write"], abs=0.03)


def test_a_quote_opens_no_transaction(
    client: TestClient, api_key: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """BEGIN and COMMIT are two extra trips to Postgres for each single statement (PERF.md)."""
    assert client.get("/v1/quote", headers=bearer(api_key)).status_code == 200  # rebuild is done
    real_start = Transaction.start
    started = 0

    async def counted_start(transaction: Transaction) -> None:
        nonlocal started
        started += 1
        await real_start(transaction)

    monkeypatch.setattr(Transaction, "start", counted_start)
    assert client.get("/v1/quote", headers=bearer(api_key)).status_code == 200
    assert started == 0
    assert client.get("/usage", headers=bearer(api_key)).json()["used"] == 2  # both were saved
    assert started > 0  # /usage does need a transaction, so the counter works


def test_symbol(client: TestClient, api_key: str) -> None:
    ok = client.get("/v1/quote", params={"symbol": "msft"}, headers=bearer(api_key))
    assert ok.json()["symbol"] == "MSFT"
    for bad in ("TOOLONG", "AB1", ""):
        response = client.get("/v1/quote", params={"symbol": bad}, headers=bearer(api_key))
        assert response.status_code == 422


def test_bad_keys_all_get_the_same_401(client: TestClient, api_key: str) -> None:
    key_id = api_key.split("_", 2)[1]
    other_key_id = "a" * 12 if key_id != "a" * 12 else "b" * 12
    bad_requests: list[dict[str, str]] = [
        {},  # no key
        bearer("not-a-key"),
        bearer(f"qk_{key_id}_wrongsecret"),  # right key_id, wrong secret
        bearer(f"qk_{other_key_id}_{api_key.split('_', 2)[2]}"),  # unknown key_id
        {"Authorization": f"Basic {api_key}"},  # wrong scheme
        {**bearer(api_key), "X-API-Key": api_key + "x"},  # two different keys
    ]
    for headers in bad_requests:
        response = client.get("/v1/quote", headers=headers)
        assert response.status_code == 401, headers
        assert response.json()["error"] == "invalid_api_key"
    # A key in the URL is not accepted (URLs end up in logs).
    assert client.get("/v1/quote", params={"api_key": api_key}).status_code == 401
    # An unauthenticated request with a bad symbol still gets 401, not 422.
    assert client.get("/v1/quote", params={"symbol": "AB1"}).status_code == 401


def test_revoked_and_expired_keys_are_rejected(client: TestClient, api_key: str) -> None:
    key_id = api_key.split("_", 2)[1]
    asyncio.run(run_sql("UPDATE api_keys SET expires_at = now() - interval '1 second'"))
    assert client.get("/v1/quote", headers=bearer(api_key)).status_code == 401

    asyncio.run(run_sql("UPDATE api_keys SET expires_at = now() + interval '1 hour'"))
    assert client.get("/v1/quote", headers=bearer(api_key)).status_code == 200  # still in grace

    asyncio.run(run_sql("UPDATE api_keys SET revoked_at = now() WHERE key_id = :k", {"k": key_id}))
    response = client.get("/v1/quote", headers=bearer(api_key))
    assert response.status_code == 401
    assert response.json()["error"] == "invalid_api_key"


def test_dummy_price_is_stable_within_a_minute() -> None:
    a = dummy_quote("ACME", datetime(2026, 12, 11, 10, 30, 5, tzinfo=UTC))
    b = dummy_quote("ACME", datetime(2026, 12, 11, 10, 30, 55, tzinfo=UTC))
    c = dummy_quote("ACME", datetime(2026, 12, 11, 10, 31, 0, tzinfo=UTC))
    assert a == b
    assert a.as_of == datetime(2026, 12, 11, 10, 30, tzinfo=UTC)
    assert c.as_of != a.as_of
