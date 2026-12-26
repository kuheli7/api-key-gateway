"""G2. A stolen database dump reveals no usable keys. The same for Redis and the logs."""

import base64
import hashlib

import redis

from app.config import DEFAULT_REDIS_URL, DEV_ADMIN_TOKEN, DEV_KEY_PEPPER
from app.keys import hash_secret
from guarantees.conftest import ADMIN, MakeOrg, compose, gateway


def status(key: str) -> int:
    return gateway.get("/v1/quote", headers={"X-API-Key": key}).status_code


def redis_content() -> str:
    with redis.Redis.from_url(DEFAULT_REDIS_URL, decode_responses=True) as r:
        return repr([(k, r.hgetall(k) if r.type(k) == "hash" else r.get(k)) for k in r.scan_iter()])


def test_no_usable_key_in_the_dump_redis_or_logs(make_org: MakeOrg) -> None:
    org = make_org(1000, 1000, 1000)
    assert status(org.key) == 200
    rotated = gateway.post(f"/admin/keys/{org.key_id}/rotate", headers=ADMIN).json()["api_key"]
    # Mistakes that could put a key in a log: in the query string, in a path, and in a field that
    # makes Postgres refuse the statement (it can't store a zero character).
    gateway.get("/v1/quote", params={"api_key": org.key})
    gateway.post(f"/admin/keys/{org.key}/revoke", headers=ADMIN)
    gateway.post("/admin/orgs", headers=ADMIN, json={"name": f"{org.key}\0"})
    secrets = [org.secret, rotated.split("_", 2)[2]]

    dump = compose("exec", "-T", "postgres", "pg_dump", "-U", "gateway", "gateway")
    in_redis = redis_content()
    logs = compose("logs", "--no-color")
    # First, that we are looking in the right places: each of them mentions this org or key.
    assert org.key_id in dump and str(org.id) in in_redis and f"qk_{org.key_id}_***" in logs

    for secret in secrets:
        raw = secret.encode()
        for form in (secret, raw.hex(), base64.b64encode(raw).decode()):
            assert form not in dump
            assert form not in in_redis
            assert form not in logs
    for ours in (DEV_ADMIN_TOKEN, DEV_KEY_PEPPER):
        assert ours not in dump and ours not in in_redis and ours not in logs


def test_what_the_dump_does_hold_is_useless(make_org: MakeOrg) -> None:
    org = make_org(1000, 1000, 1000)
    dump = compose("exec", "-T", "postgres", "pg_dump", "-U", "gateway", "gateway")
    stored = hash_secret(org.secret, DEV_KEY_PEPPER.encode())
    assert stored.hex() in dump  # the HMAC is there ...
    # ... but sending it, or the key_id, is not a key.
    in_base64 = base64.urlsafe_b64encode(stored).decode().rstrip("=")
    for stolen in (org.key_id, f"qk_{org.key_id}_{stored.hex()}", f"qk_{org.key_id}_{in_base64}"):
        assert status(stolen) == 401
    assert status(org.key) == 200
    # And without the pepper a guessed secret can't even be checked against the dump.
    assert hashlib.sha256(org.secret.encode()).hexdigest() not in dump
    assert hash_secret(org.secret, b"").hex() not in dump
