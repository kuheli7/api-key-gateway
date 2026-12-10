"""POST /admin/keys: who may call it, which org the key belongs to, and what is stored."""

import asyncio
import hashlib
import hmac
import uuid

from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from tests.conftest import TEST_DATABASE_URL, TEST_PEPPER


async def stored_key_row(key_id: str) -> tuple[bytes, str]:
    engine = create_async_engine(TEST_DATABASE_URL)
    async with engine.connect() as conn:
        row = (
            await conn.execute(
                text("SELECT secret_hash, org_id::text FROM api_keys WHERE key_id = :k"),
                {"k": key_id},
            )
        ).one()
    await engine.dispose()
    return bytes(row[0]), row[1]


def test_needs_admin_token(client: TestClient) -> None:
    assert client.post("/admin/keys").status_code == 401
    assert client.post("/admin/keys", headers={"X-Admin-Token": "wrong"}).status_code == 401


def test_empty_body_makes_a_new_org_on_the_default_plan(
    client: TestClient, admin_headers: dict[str, str]
) -> None:
    first = client.post("/admin/keys", headers=admin_headers)
    second = client.post("/admin/keys", headers=admin_headers)
    assert first.status_code == second.status_code == 201
    body = first.json()
    assert body["plan"] == "standard"
    assert body["api_key"] == f"qk_{body['key_id']}_" + body["api_key"].split("_", 2)[2]
    # Each empty-body call gets its own org, so callers never share limits.
    assert first.json()["org_id"] != second.json()["org_id"]


def test_org_name_creates_the_org_once(client: TestClient, admin_headers: dict[str, str]) -> None:
    body = {"org_name": "acme", "plan": "free"}
    first = client.post("/admin/keys", headers=admin_headers, json=body).json()
    second = client.post("/admin/keys", headers=admin_headers, json=body).json()
    assert first["plan"] == "free"
    assert first["org_id"] == second["org_id"]
    assert first["key_id"] != second["key_id"]


def test_org_id_adds_a_key_to_an_existing_org(
    client: TestClient, admin_headers: dict[str, str]
) -> None:
    org_id = client.post("/admin/keys", headers=admin_headers, json={"plan": "pro"}).json()[
        "org_id"
    ]
    response = client.post("/admin/keys", headers=admin_headers, json={"org_id": org_id})
    assert response.status_code == 201
    assert response.json()["org_id"] == org_id
    assert response.json()["plan"] == "pro"


def test_bad_requests(client: TestClient, admin_headers: dict[str, str]) -> None:
    def post(body: dict[str, str]) -> int:
        response = client.post("/admin/keys", headers=admin_headers, json=body)
        return int(response.status_code)

    assert post({"org_id": str(uuid.uuid4())}) == 404
    assert post({"plan": "platinum"}) == 422
    assert post({"org_id": str(uuid.uuid4()), "org_name": "x"}) == 422
    client.post("/admin/keys", headers=admin_headers, json={"org_name": "acme", "plan": "free"})
    assert post({"org_name": "acme", "plan": "pro"}) == 409  # creating a key never changes a plan


def test_only_a_hash_of_the_secret_is_stored(
    client: TestClient, admin_headers: dict[str, str]
) -> None:
    body = client.post("/admin/keys", headers=admin_headers).json()
    secret = body["api_key"].split("_", 2)[2]
    secret_hash, org_id = asyncio.run(stored_key_row(body["key_id"]))
    assert org_id == body["org_id"]
    assert secret.encode() not in secret_hash
    assert secret_hash == hmac.new(TEST_PEPPER.encode(), secret.encode(), hashlib.sha256).digest()
