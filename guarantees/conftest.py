"""Tests that prove the guarantees in DESIGN.md section 3 against the real stack: nginx, three API
instances, Postgres and Redis. They stop and restart containers, so they are not part of `pytest`.

    docker compose up -d --build --wait
    pytest guarantees
"""

import os
import subprocess
import time
import uuid
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path

import httpx
import pytest

from app.config import DEV_ADMIN_TOKEN

BASE_URL = os.environ.get("GATEWAY_URL", "http://localhost:8000")
ADMIN = {"X-Admin-Token": DEV_ADMIN_TOKEN}
ROOT = Path(__file__).parent.parent
INSTANCES = 3
# One client for all single requests. verify=False: this is plain http on this machine, and loading
# the TLS certificates for nothing takes seconds on Windows.
gateway = httpx.Client(base_url=BASE_URL, timeout=10, verify=False)


def docker(*args: str) -> str:
    done = subprocess.run(
        ["docker", *args], cwd=ROOT, capture_output=True, encoding="utf-8", timeout=60
    )
    assert done.returncode == 0, f"docker {' '.join(args)}: {done.stderr}"
    return done.stdout


def compose(*args: str) -> str:
    return docker("compose", *args)


def sql(statement: str) -> list[str]:
    """Run SQL in the stack's own database; one string per row."""
    command = ["exec", "-T", "postgres", "psql", "-U", "gateway", "-d", "gateway", "-qAtc"]
    return compose(*command, statement).split()


def wait_for_every_instance() -> None:
    """Until nginx has answered from all three (it skips a dead one for 10 s)."""
    seen: set[str] = set()
    give_up_at = time.monotonic() + 40
    while len(seen) < INSTANCES:
        assert time.monotonic() < give_up_at, f"only saw instances {seen}; is the stack up?"
        try:
            response = gateway.get("/healthz")
            if response.status_code == 200:
                seen.add(response.json()["instance"])
        except httpx.TransportError:
            pass
        time.sleep(0.05)


@pytest.fixture(autouse=True)
def stack() -> None:
    wait_for_every_instance()


@dataclass(frozen=True)
class Org:
    id: uuid.UUID
    key: str

    @property
    def key_id(self) -> str:
        return self.key.split("_", 2)[1]

    @property
    def secret(self) -> str:
        return self.key.split("_", 2)[2]


MakeOrg = Callable[[int, int, int], Org]


@pytest.fixture
def make_org() -> Iterator[MakeOrg]:
    """An org with one key, on a plan of its own: rate, burst, monthly allowance."""
    plans: list[str] = []

    def make(rate_per_sec: int, burst: int, monthly_quota: int) -> Org:
        name = f"guarantee-{uuid.uuid4().hex[:8]}"
        plan = {"rate_per_sec": rate_per_sec, "burst": burst, "monthly_quota": monthly_quota}
        created = gateway.post("/admin/plans", headers=ADMIN, json={"name": name, **plan})
        created.raise_for_status()
        plans.append(name)
        response = gateway.post("/admin/keys", headers=ADMIN, json={"plan": name})
        body = response.raise_for_status().json()
        return Org(uuid.UUID(body["org_id"]), body["api_key"])

    yield make
    for name in plans:  # only what this test made
        orgs = f"SELECT o.id FROM orgs o JOIN plans p ON p.id = o.plan_id WHERE p.name = '{name}'"
        sql(
            f"DELETE FROM usage_events WHERE org_id IN ({orgs});"
            f"DELETE FROM api_keys WHERE org_id IN ({orgs});"
            f"DELETE FROM orgs WHERE id IN ({orgs});"
            f"DELETE FROM plans WHERE name = '{name}'"
        )


@dataclass(frozen=True)
class Answer:
    """What a client knows about one request."""

    status: int  # 0: no answer at all (the connection broke or timed out)
    error: str  # our error code, "" on a 200 or when the answer is not ours (nginx)
    request_id: str | None
    sent: float
    received: float


async def ask(client: httpx.AsyncClient, key: str) -> Answer:
    sent = time.perf_counter()
    try:
        response = await client.get("/v1/quote", headers={"X-API-Key": key})
    except httpx.TransportError:
        return Answer(0, "", None, sent, time.perf_counter())
    received = time.perf_counter()
    is_json = response.headers.get("content-type", "").startswith("application/json")
    error = str(response.json().get("error", "")) if is_json else ""
    return Answer(response.status_code, error, response.headers.get("X-Request-ID"), sent, received)


def gateway_client(connections: int) -> httpx.AsyncClient:
    limits = httpx.Limits(max_connections=connections)
    return httpx.AsyncClient(base_url=BASE_URL, timeout=10, limits=limits, verify=False)
