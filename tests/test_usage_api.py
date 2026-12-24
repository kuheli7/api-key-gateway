"""GET /usage (DESIGN.md section 4.1)."""

import asyncio
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from app.limiter import month_start, next_month
from tests.conftest import MakeKey, bearer, month_count, run_sql


def add_usage(org_id: uuid.UUID, key: str, *times: datetime) -> None:
    """Usage rows at chosen times, written straight to the table."""
    for ts in times:
        sql = "INSERT INTO usage_events (request_id, org_id, key_id, ts) VALUES (:id, :o, :k, :ts)"
        row = {"id": uuid.uuid4(), "o": org_id, "k": key.split("_")[1], "ts": ts}
        asyncio.run(run_sql(sql, row))


def test_customer_sees_this_month(
    client: TestClient, make_key: MakeKey, admin_headers: dict[str, str]
) -> None:
    key, org_id = make_key(100, 100, 1000)
    second = client.post("/admin/keys", headers=admin_headers, json={"org_id": str(org_id)}).json()
    for k in (key, key, second["api_key"]):
        assert client.get("/v1/quote", headers=bearer(k)).status_code == 200

    response = client.get("/usage", headers=bearer(key))
    assert response.status_code == 200
    body = response.json()
    now = datetime.now(UTC)
    assert body["org_id"] == str(org_id)
    assert body["month"] == f"{now:%Y-%m}"
    assert (body["allowance"], body["used"], body["remaining"]) == (1000, 3, 997)
    assert datetime.fromisoformat(body["resets_at"]) == next_month(now)
    # Per key, so an operator can see when a rotated key goes quiet.
    assert {k["key_id"]: k["used"] for k in body["by_key"]} == {
        key.split("_")[1]: 2,
        second["key_id"]: 1,
    }
    # Default period: the start of this month until now, one bucket a day.
    assert datetime.fromisoformat(body["from"]) == month_start(now)
    assert body["granularity"] == "day"
    assert len(body["series"]) == now.day
    assert body["series"][-1]["used"] == 3
    assert body["total"] == sum(b["used"] for b in body["series"]) == body["used"]


def test_works_when_used_up_and_never_counts(client: TestClient, make_key: MakeKey) -> None:
    key, org_id = make_key(1, 1, 1)
    assert client.get("/v1/quote", headers=bearer(key)).status_code == 200
    assert client.get("/v1/quote", headers=bearer(key)).status_code == 429
    for _ in range(3):  # more calls than the plan's burst: /usage uses no tokens either
        response = client.get("/usage", headers=bearer(key))
        assert response.status_code == 200
        assert (response.json()["used"], response.json()["remaining"]) == (1, 0)
    assert month_count(org_id) == "1"


def test_remaining_is_never_negative(client: TestClient, make_key: MakeKey) -> None:
    key, org_id = make_key(1, 1, 1)
    add_usage(org_id, key, *[datetime.now(UTC)] * 3)  # as after a move to a smaller plan
    body = client.get("/usage", headers=bearer(key)).json()
    assert (body["used"], body["remaining"]) == (3, 0)


def test_who_can_see_what(
    client: TestClient, make_key: MakeKey, admin_headers: dict[str, str]
) -> None:
    key, org_id = make_key(10, 10, 10)
    _, other = make_key(10, 10, 10)

    def status(headers: dict[str, str], **params: str) -> tuple[int, str | None]:
        response = client.get("/usage", headers=headers, params=params)
        return response.status_code, response.json().get("error")

    assert status(bearer(key), org_id=str(org_id)) == (200, None)
    assert status(bearer(key), org_id=str(other)) == (403, "forbidden")
    assert status(bearer(key), org_id=str(uuid.uuid4())) == (403, "forbidden")
    assert status(admin_headers, org_id=str(other)) == (200, None)
    assert status(admin_headers, org_id=str(uuid.uuid4())) == (404, "not_found")
    assert status(admin_headers) == (422, "invalid_request")
    assert status({}) == (401, "invalid_api_key")
    # A wrong admin token is refused, even next to a good key.
    assert status({"X-Admin-Token": "no", **bearer(key)}) == (401, "invalid_admin_token")
    # The key is checked before the parameters.
    assert status({}, granularity="week", org_id="junk") == (401, "invalid_api_key")


def test_orgs_do_not_see_each_other(client: TestClient, make_key: MakeKey) -> None:
    key, org_id = make_key(10, 10, 10)
    other_key, other = make_key(10, 10, 10)
    add_usage(org_id, key, datetime.now(UTC))
    body = client.get("/usage", headers=bearer(other_key)).json()
    assert (body["org_id"], body["used"], body["total"], body["by_key"]) == (str(other), 0, 0, [])


def test_last_month_is_history_not_this_months_usage(client: TestClient, make_key: MakeKey) -> None:
    key, org_id = make_key(10, 10, 10)
    this_month = month_start(datetime.now(UTC))
    add_usage(org_id, key, this_month - timedelta(microseconds=1), this_month)
    params = {"from": (this_month - timedelta(days=1)).isoformat()}
    body = client.get("/usage", headers=bearer(key), params=params).json()
    assert (body["used"], body["remaining"]) == (1, 9)
    assert body["total"] == 2
    assert [b["used"] for b in body["series"][:2]] == [1, 1]


def test_period_is_rounded_to_whole_buckets(client: TestClient, make_key: MakeKey) -> None:
    key, org_id = make_key(10, 10, 10)
    add_usage(
        org_id,
        key,
        datetime(2026, 3, 1, 9, 59, 59, tzinfo=UTC),  # just before
        datetime(2026, 3, 1, 10, 0, tzinfo=UTC),  # "from" is included
        datetime(2026, 3, 1, 12, 59, 59, tzinfo=UTC),
        datetime(2026, 3, 1, 13, 0, tzinfo=UTC),  # "to" is not
    )
    # No timezone means UTC; 18:15 +05:30 is 12:45 UTC.
    params = {"from": "2026-03-01T10:20", "to": "2026-03-01T18:15+05:30", "granularity": "hour"}
    body = client.get("/usage", headers=bearer(key), params=params).json()
    assert (body["from"], body["to"]) == ("2026-03-01T10:00:00Z", "2026-03-01T13:00:00Z")
    assert body["series"] == [
        {"start": "2026-03-01T10:00:00Z", "used": 1},
        {"start": "2026-03-01T11:00:00Z", "used": 0},  # empty buckets are 0, not missing
        {"start": "2026-03-01T12:00:00Z", "used": 1},
    ]
    assert body["total"] == 2
    assert body["used"] == 0  # the current month, whatever the period

    # Days, in the short ISO form that is easy to mistake for a Unix timestamp.
    params = {"from": "20260301", "to": "20260303"}
    body = client.get("/usage", headers=bearer(key), params=params).json()
    assert [b["used"] for b in body["series"]] == [4, 0]


@pytest.mark.parametrize(
    ("params", "buckets"),
    [
        ({"from": "2024-01-01", "to": "2025-01-01"}, 366),  # a leap year is allowed
        ({"from": "2024-01-01", "to": "2025-01-01T00:00:01"}, None),
        ({"from": "2026-01-01", "to": "2026-02-01", "granularity": "hour"}, 744),
        # 31 days that don't start on the hour: accepted, one bucket longer after rounding
        ({"from": "2026-01-01T00:30", "to": "2026-02-01T00:30", "granularity": "hour"}, 745),
        ({"from": "2026-01-01", "to": "2026-02-01T00:00:01", "granularity": "hour"}, None),
        ({"from": "2026-01-02", "to": "2026-01-02"}, None),
        ({"from": "2026-01-02", "to": "2026-01-01"}, None),
        ({"from": "yesterday"}, None),
        ({"granularity": "week"}, None),
        ({"org_id": "junk"}, None),
        ({"from": "9999-12-30", "to": "9999-12-31T12:00"}, None),  # rounding up overflows
        ({"from": "0001-01-01T00:00+05:00"}, None),  # so does the change to UTC
    ],
)
def test_allowed_periods(
    client: TestClient, make_key: MakeKey, params: dict[str, str], buckets: int | None
) -> None:
    key, _ = make_key(10, 10, 10)
    response = client.get("/usage", headers=bearer(key), params=params)
    if buckets is None:
        assert response.status_code == 422
        assert response.json()["error"] == "invalid_request"
    else:
        assert response.status_code == 200
        assert len(response.json()["series"]) == buckets
