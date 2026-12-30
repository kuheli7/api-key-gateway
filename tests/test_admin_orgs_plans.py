"""Operator access, organization details, and plan limits."""

import asyncio
import uuid

import pytest
from fastapi.testclient import TestClient

from tests.conftest import run_sql

FREE = {"name": "free", "rate_per_sec": 5, "burst": 10, "monthly_quota": 1_000}


def test_needs_admin_token(client: TestClient) -> None:
    assert client.post("/admin/orgs", json={"name": "acme"}).status_code == 401
    assert client.get(f"/admin/orgs/{uuid.uuid4()}").status_code == 401
    assert client.get("/admin/plans").status_code == 401
    assert client.post("/admin/plans", json=FREE).status_code == 401


@pytest.mark.parametrize(
    ("method", "path", "body"),
    [
        ("POST", "/admin/keys", {"org_name": "ac\x00me"}),
        ("POST", "/admin/keys", {"plan": "fr\x00ee"}),
        ("POST", "/admin/orgs", {"name": "ac\x00me"}),
        ("POST", "/admin/orgs", {"name": "acme", "plan": "fr\x00ee"}),
        ("PUT", f"/admin/orgs/{uuid.uuid4()}/plan", {"plan": "fr\x00ee"}),
        ("POST", "/admin/keys/k%00ey/rotate", None),
        ("POST", "/admin/keys/k%00ey/revoke", None),
        ("PATCH", "/admin/plans/fr%00ee", {"burst": 10}),
    ],
)
def test_zero_character(
    client: TestClient,
    admin_headers: dict[str, str],
    method: str,
    path: str,
    body: dict[str, str | int] | None,
) -> None:
    response = client.request(method, path, headers=admin_headers, json=body)
    assert response.status_code == 422
    assert response.json()["error"] == "invalid_request"


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        ({"name": "acme"}, "standard"),
        ({"name": "beta", "plan": "free"}, "free"),
        ({"name": "gamma", "plan": None}, "standard"),
    ],
)
def test_create_org(
    client: TestClient, admin_headers: dict[str, str], body: dict[str, str | None], expected: str
) -> None:
    response = client.post("/admin/orgs", headers=admin_headers, json=body)
    assert response.status_code == 201
    org = response.json()
    assert set(org) == {"id", "name", "created_at", "plan"}
    assert org["name"] == body["name"]
    assert org["plan"] == expected


def test_duplicate_org_and_unknown_plan(client: TestClient, admin_headers: dict[str, str]) -> None:
    body = {"name": "acme"}
    assert client.post("/admin/orgs", headers=admin_headers, json=body).status_code == 201
    duplicate = client.post("/admin/orgs", headers=admin_headers, json=body)
    assert duplicate.status_code == 409
    assert duplicate.json()["error"] == "name_taken"
    unknown = client.post("/admin/orgs", headers=admin_headers, json={"name": "beta", "plan": "x"})
    assert unknown.status_code == 422


def test_org_lists_public_keys_in_order(client: TestClient, admin_headers: dict[str, str]) -> None:
    org = client.post("/admin/orgs", headers=admin_headers, json={"name": "acme"}).json()
    keys = []
    for _ in range(2):
        created = client.post("/admin/keys", headers=admin_headers, json={"org_id": org["id"]})
        assert created.status_code == 201
        keys.append(created.json())
    assert client.post("/admin/keys", headers=admin_headers).status_code == 201

    response = client.get(f"/admin/orgs/{org['id']}", headers=admin_headers)
    assert response.status_code == 200
    assert response.json() == {
        **org,
        "keys": [
            {
                "key_id": key["key_id"],
                "created_at": key["created_at"],
                "expires_at": None,
                "revoked_at": None,
                "rotated_from": None,
            }
            for key in keys
        ],
    }
    assert "secret" not in response.text
    for key in keys:
        assert key["api_key"].split("_", 2)[2] not in response.text


def test_unknown_org(client: TestClient, admin_headers: dict[str, str]) -> None:
    response = client.get(f"/admin/orgs/{uuid.uuid4()}", headers=admin_headers)
    assert response.status_code == 404
    assert response.json()["error"] == "not_found"


def test_seeded_plans(client: TestClient, admin_headers: dict[str, str]) -> None:
    response = client.get("/admin/plans", headers=admin_headers)
    assert response.status_code == 200
    assert response.json() == [
        FREE,
        {"name": "standard", "rate_per_sec": 20, "burst": 40, "monthly_quota": 100_000},
        {"name": "pro", "rate_per_sec": 100, "burst": 200, "monthly_quota": 2_000_000},
    ]


def test_new_plan_can_be_assigned(client: TestClient, admin_headers: dict[str, str]) -> None:
    name = f"custom-{uuid.uuid4().hex}"
    body = {"name": name, "rate_per_sec": 1, "burst": 2, "monthly_quota": 0}
    try:
        response = client.post("/admin/plans", headers=admin_headers, json=body)
        assert response.status_code == 201
        assert response.json() == body
        assert client.get("/admin/plans", headers=admin_headers).json()[-1] == body
        org = client.post("/admin/orgs", headers=admin_headers, json={"name": name, "plan": name})
        assert org.status_code == 201
        assert org.json()["plan"] == name
    finally:
        # The shared fixture keeps plans, so remove this plan and its dependent org.
        asyncio.run(run_sql("DELETE FROM orgs WHERE name = :name", {"name": name}))
        asyncio.run(run_sql("DELETE FROM plans WHERE name = :name", {"name": name}))


def test_duplicate_plan(client: TestClient, admin_headers: dict[str, str]) -> None:
    response = client.post("/admin/plans", headers=admin_headers, json=FREE)
    assert response.status_code == 409
    assert response.json()["error"] == "name_taken"


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("rate_per_sec", 0),
        ("burst", 0),
        ("monthly_quota", -1),
        ("name", "Big Plan"),
        ("rate_per_sec", 3_000_000_000),
        ("burst", 3_000_000_000),
        ("monthly_quota", 3_000_000_000),
    ],
)
def test_invalid_plan(
    client: TestClient, admin_headers: dict[str, str], field: str, value: str | int
) -> None:
    body = {**FREE, "name": "custom", field: value}
    assert client.post("/admin/plans", headers=admin_headers, json=body).status_code == 422
