"""Checking the API key on protected endpoints (DESIGN.md section 1, step 1)."""

import hmac
import uuid
from dataclasses import dataclass
from typing import Annotated

from fastapi import Header, Request
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.config import key_pepper
from app.errors import ApiError
from app.keys import hash_secret, parse_key
from app.limiter import Limits
from app.models import ApiKey, Org, Plan
from app.timing import timed

# The one rule for "this key works", used here and by rotation. now() is Postgres's clock, the
# same clock that rotation uses to set expires_at, so the instances' own clocks never matter.
KEY_IS_ACTIVE = ApiKey.revoked_at.is_(None) & (
    ApiKey.expires_at.is_(None) | (ApiKey.expires_at > func.now())
)


def invalid_key() -> ApiError:
    """One answer for every failure (missing, malformed, unknown, wrong secret, revoked, expired),
    so a caller cannot learn which part of a key was right."""
    return ApiError(
        401, "invalid_api_key", "Invalid or missing API key", headers={"WWW-Authenticate": "Bearer"}
    )


@dataclass(frozen=True)
class Caller:
    key_id: str
    org_id: uuid.UUID
    limits: Limits


def key_from_headers(authorization: str | None, x_api_key: str | None) -> str | None:
    """The key from `Authorization: Bearer <key>` or `X-API-Key`. Never from the URL."""
    bearer = None
    if authorization is not None:
        scheme, _, value = authorization.partition(" ")
        if scheme.lower() != "bearer" or not value.strip():
            return None
        bearer = value.strip()
    if bearer is not None and x_api_key is not None and bearer != x_api_key:
        return None  # two different keys: we will not guess which one was meant
    return bearer or x_api_key


async def require_api_key(
    request: Request,
    authorization: Annotated[str | None, Header()] = None,
    x_api_key: Annotated[str | None, Header()] = None,
) -> Caller:
    api_key = key_from_headers(authorization, x_api_key)
    parsed = parse_key(api_key) if api_key is not None else None
    if parsed is None:
        raise invalid_key()
    key_id, secret = parsed

    query = (
        select(ApiKey.secret_hash, ApiKey.org_id, Plan.rate_per_sec, Plan.burst, Plan.monthly_quota)
        .join(Org, Org.id == ApiKey.org_id)
        .join(Plan, Plan.id == Org.plan_id)
        .where(ApiKey.key_id == key_id, KEY_IS_ACTIVE)
    )
    # A short session of its own, so the connection goes back to the pool before the limit
    # check (which may wait up to 1 s for a counter rebuild that needs a connection itself).
    maker: async_sessionmaker[AsyncSession] = request.app.state.sessionmaker
    with timed(request, "key"):
        async with maker() as session:
            row = (await session.execute(query)).one_or_none()
        # compare_digest takes the same time however many bytes match.
        given = hash_secret(secret, key_pepper())
        if row is None or not hmac.compare_digest(row.secret_hash, given):
            raise invalid_key()
    limits = Limits(row.rate_per_sec, row.burst, row.monthly_quota)
    return Caller(key_id=key_id, org_id=row.org_id, limits=limits)
