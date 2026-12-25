"""Rotating and revoking keys, moving an org to another plan, editing a plan (DESIGN.md 2, 4.2)."""

import asyncio
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.ext.asyncio import AsyncSession

from app import admin
from app.keys import NewKey
from app.main import app
from app.models import ApiKey
from app.usage import insert_usage
from tests.conftest import MakeKey, bearer, fetch_sql, run_sql

DAY = 24 * 3600


def key_id(key: str) -> str:
    return key.split("_")[1]


def quote(client: TestClient, key: str) -> int:
    status: int = client.get("/v1/quote", headers=bearer(key)).status_code
    return status


def end_grace(key: str) -> None:
    sql = "UPDATE api_keys SET expires_at = now() WHERE key_id = :key_id"
    asyncio.run(run_sql(sql, {"key_id": key_id(key)}))


def test_needs_admin_token(client: TestClient) -> None:
    assert client.post("/admin/keys/abc/rotate").status_code == 401
    assert client.post("/admin/keys/abc/revoke").status_code == 401
    assert client.put(f"/admin/orgs/{uuid.uuid4()}/plan", json={"plan": "pro"}).status_code == 401
    assert client.patch("/admin/plans/free", json={"burst": 1}).status_code == 401


def test_both_keys_work_until_the_grace_period_ends(
    client: TestClient, make_key: MakeKey, admin_headers: dict[str, str]
) -> None:
    old, org_id = make_key(100, 100, 1000)
    response = client.post(f"/admin/keys/{key_id(old)}/rotate", headers=admin_headers)
    assert response.status_code == 201
    body = response.json()
    new = body["api_key"]
    assert (body["org_id"], body["rotated_from"]) == (str(org_id), key_id(old))
    grace = datetime.fromisoformat(body["old_key_expires_at"]) - datetime.now(UTC)
    assert timedelta(hours=23, minutes=59) < grace <= timedelta(hours=24, seconds=5)

    assert (quote(client, old), quote(client, new)) == (200, 200)
    # One org, one allowance: rotating never gives a customer more.
    usage = client.get("/usage", headers=bearer(new)).json()
    assert usage["used"] == 2
    assert {k["key_id"] for k in usage["by_key"]} == {key_id(old), key_id(new)}

    end_grace(old)
    assert (quote(client, old), quote(client, new)) == (401, 200)


def test_no_grace_stops_the_old_key_at_once(
    client: TestClient, make_key: MakeKey, admin_headers: dict[str, str]
) -> None:
    old, _ = make_key(100, 100, 1000)
    url = f"/admin/keys/{key_id(old)}/rotate"
    new = client.post(url, headers=admin_headers, json={"grace_seconds": 0}).json()["api_key"]
    assert (quote(client, old), quote(client, new)) == (401, 200)


def test_rotating_twice_makes_only_one_key(
    client: TestClient, make_key: MakeKey, admin_headers: dict[str, str]
) -> None:
    old, _ = make_key(100, 100, 1000)
    url = f"/admin/keys/{key_id(old)}/rotate"
    first = client.post(url, headers=admin_headers).json()
    again = client.post(url, headers=admin_headers)
    assert again.status_code == 409
    assert again.json()["error"] == "key_already_rotated"
    # The answer names the new key, so if the first response was lost, that one can be rotated.
    assert again.json()["details"] == {"key_id": first["key_id"]}
    next_url = f"/admin/keys/{first['key_id']}/rotate"
    assert client.post(next_url, headers=admin_headers).status_code == 201


@pytest.mark.parametrize("grace", [0, DAY])
def test_parallel_rotations_make_only_one_key(
    client: TestClient, make_key: MakeKey, admin_headers: dict[str, str], grace: int
) -> None:
    old, org_id = make_key(100, 100, 1000)
    url = f"/admin/keys/{key_id(old)}/rotate"
    with ThreadPoolExecutor(5) as pool:
        calls = [
            pool.submit(client.post, url, headers=admin_headers, json={"grace_seconds": grace})
            for _ in range(5)
        ]
        statuses = sorted(call.result().status_code for call in calls)
    assert statuses == [201, 409, 409, 409, 409]
    keys = asyncio.run(fetch_sql("SELECT 1 FROM api_keys WHERE org_id = :o", {"o": org_id}))
    assert len(keys) == 2


def test_rotation_does_not_hold_up_running_requests(
    client: TestClient,
    make_key: MakeKey,
    admin_headers: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A usage row for the old key is written while the rotation still holds its lock."""
    old, org = make_key(100, 100, 1000)
    real_add_key = admin.add_key

    async def request_in_the_middle(
        session: AsyncSession, org_id: uuid.UUID, rotated_from: str | None = None
    ) -> tuple[NewKey, ApiKey]:
        row: dict[str, object] = {
            "request_id": uuid.uuid4(),
            "org_id": org,
            "key_id": key_id(old),
            "ts": datetime.now(UTC),
        }
        # If this had to wait for the lock, the 500 ms statement limit would stop it.
        await insert_usage(app.state.sessionmaker, row)
        return await real_add_key(session, org_id, rotated_from)

    monkeypatch.setattr(admin, "add_key", request_in_the_middle)
    response = client.post(f"/admin/keys/{key_id(old)}/rotate", headers=admin_headers)
    assert response.status_code == 201
    assert client.get("/usage", headers=bearer(old)).json()["used"] == 1


def test_revoke(client: TestClient, make_key: MakeKey, admin_headers: dict[str, str]) -> None:
    key, org_id = make_key(100, 100, 1000)
    other = client.post("/admin/keys", headers=admin_headers, json={"org_id": str(org_id)}).json()
    assert quote(client, key) == 200
    url = f"/admin/keys/{key_id(key)}/revoke"
    first = client.post(url, headers=admin_headers)
    assert first.status_code == 200
    assert "secret" not in first.text
    assert (quote(client, key), quote(client, other["api_key"])) == (401, 200)
    # Again: fine, and it keeps the time of the first one.
    again = client.post(url, headers=admin_headers)
    assert (again.status_code, again.json()) == (200, first.json())


def test_revoking_one_side_of_a_rotation_leaves_the_other(
    client: TestClient, make_key: MakeKey, admin_headers: dict[str, str]
) -> None:
    for revoke_old in (True, False):
        old, _ = make_key(100, 100, 1000)
        rotated = client.post(f"/admin/keys/{key_id(old)}/rotate", headers=admin_headers).json()
        new = rotated["api_key"]
        target = old if revoke_old else new
        client.post(f"/admin/keys/{key_id(target)}/revoke", headers=admin_headers)
        expected = (401, 200) if revoke_old else (200, 401)
        assert (quote(client, old), quote(client, new)) == expected


def test_keys_that_cannot_be_rotated(
    client: TestClient, make_key: MakeKey, admin_headers: dict[str, str]
) -> None:
    def rotate(key: str, body: dict[str, object] | None = None) -> tuple[int, str]:
        url = f"/admin/keys/{key}/rotate"
        response = client.post(url, headers=admin_headers, json=body)
        return response.status_code, response.json()["error"]

    assert rotate("nosuchkey123") == (404, "not_found")
    missing = client.post("/admin/keys/nosuchkey123/revoke", headers=admin_headers)
    assert (missing.status_code, missing.json()["error"]) == (404, "not_found")

    expired, _ = make_key(100, 100, 1000)
    for grace in (-1, 7 * DAY + 1, "soon"):
        assert rotate(key_id(expired), {"grace_seconds": grace}) == (422, "invalid_request")
    assert rotate(key_id(expired), {"grace": 0}) == (422, "invalid_request")  # wrong field name
    end_grace(expired)
    assert rotate(key_id(expired)) == (409, "key_not_active")

    revoked, _ = make_key(100, 100, 1000)
    client.post(f"/admin/keys/{key_id(revoked)}/revoke", headers=admin_headers)
    assert rotate(key_id(revoked)) == (409, "key_not_active")


def test_longest_grace(
    client: TestClient, make_key: MakeKey, admin_headers: dict[str, str]
) -> None:
    key, _ = make_key(100, 100, 1000)
    body = {"grace_seconds": 7 * DAY}
    url = f"/admin/keys/{key_id(key)}/rotate"
    assert client.post(url, headers=admin_headers, json=body).status_code == 201


def test_moving_an_org_keeps_what_it_used(
    client: TestClient, make_key: MakeKey, admin_headers: dict[str, str]
) -> None:
    key, org_id = make_key(100, 100, 1000)
    small_key, small_org = make_key(100, 100, 2)
    small_plan = client.get("/usage", headers=bearer(small_key)).json()["plan"]
    assert [quote(client, key) for _ in range(3)] == [200, 200, 200]

    url = f"/admin/orgs/{org_id}/plan"
    moved = client.put(url, headers=admin_headers, json={"plan": small_plan})
    assert (moved.status_code, moved.json()["plan"]) == (200, small_plan)
    # 3 used, 2 allowed: blocked until the 1st, on the very next request.
    blocked = client.get("/v1/quote", headers=bearer(key))
    assert (blocked.status_code, blocked.json()["error"]) == (429, "monthly_quota_exceeded")
    usage = client.get("/usage", headers=bearer(key)).json()
    assert (usage["allowance"], usage["used"], usage["remaining"]) == (2, 3, 0)

    # A bigger plan opens it again, and the 3 still count.
    client.put(url, headers=admin_headers, json={"plan": "pro"})
    again = client.get("/v1/quote", headers=bearer(key))
    assert again.status_code == 200
    assert again.headers["X-Quota-Remaining"] == str(2_000_000 - 4)
    assert quote(client, small_key) == 200  # the other org was not touched
    assert small_org != org_id


def test_moving_an_org_bad_requests(client: TestClient, admin_headers: dict[str, str]) -> None:
    org = client.post("/admin/orgs", headers=admin_headers, json={"name": "acme"}).json()
    url = f"/admin/orgs/{org['id']}/plan"
    assert client.put(url, headers=admin_headers, json={"plan": "nope"}).status_code == 422
    assert client.put(url, headers=admin_headers, json={}).status_code == 422
    missing = client.put(
        f"/admin/orgs/{uuid.uuid4()}/plan", headers=admin_headers, json={"plan": "pro"}
    )
    assert missing.status_code == 404
    assert client.get(f"/admin/orgs/{org['id']}", headers=admin_headers).json()["plan"] == (
        "standard"
    )


def test_editing_a_plan(
    client: TestClient, make_key: MakeKey, admin_headers: dict[str, str]
) -> None:
    key, _ = make_key(100, 50, 1000)
    plan = client.get("/usage", headers=bearer(key)).json()["plan"]
    before = client.get("/v1/quote", headers=bearer(key))
    assert (before.headers["RateLimit-Limit"], before.headers["X-Quota-Limit"]) == ("50", "1000")

    url = f"/admin/plans/{plan}"
    body = {"burst": 5, "monthly_quota": 2}
    changed = client.patch(url, headers=admin_headers, json=body)
    assert changed.status_code == 200
    assert changed.json() == {"name": plan, "rate_per_sec": 100, "burst": 5, "monthly_quota": 2}
    # The next request uses the new numbers: at most 5 tokens, and the first request still counts.
    after = client.get("/v1/quote", headers=bearer(key))
    assert (after.status_code, after.headers["RateLimit-Remaining"]) == (200, "4")
    assert after.headers["X-Quota-Remaining"] == "0"
    assert quote(client, key) == 429


@pytest.mark.parametrize(
    "body",
    [
        {},
        {"burst": None},
        {"rate_per_sec": 0},
        {"monthly_quota": -1},
        {"burst": 3_000_000_000},
        {"monthly_qouta": 5},  # a typo must not look like success
        {"burst": 5, "name": "free2"},  # plans can't be renamed
    ],
)
def test_editing_a_plan_bad_requests(
    client: TestClient, admin_headers: dict[str, str], body: dict[str, object]
) -> None:
    before = client.get("/admin/plans", headers=admin_headers).json()
    assert client.patch("/admin/plans/free", headers=admin_headers, json=body).status_code == 422
    assert client.get("/admin/plans", headers=admin_headers).json() == before


def test_editing_an_unknown_plan(client: TestClient, admin_headers: dict[str, str]) -> None:
    response = client.patch("/admin/plans/nope", headers=admin_headers, json={"burst": 5})
    assert (response.status_code, response.json()["error"]) == (404, "not_found")
