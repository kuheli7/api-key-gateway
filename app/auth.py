"""Checking the API key on protected endpoints (DESIGN.md section 1, step 1)."""

import hmac
import uuid
from dataclasses import dataclass
from typing import Annotated

from fastapi import Depends, Header
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import key_pepper
from app.db import get_session
from app.errors import ApiError
from app.keys import hash_secret, parse_key
from app.models import ApiKey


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
    session: Annotated[AsyncSession, Depends(get_session)],
    authorization: Annotated[str | None, Header()] = None,
    x_api_key: Annotated[str | None, Header()] = None,
) -> Caller:
    api_key = key_from_headers(authorization, x_api_key)
    parsed = parse_key(api_key) if api_key is not None else None
    if parsed is None:
        raise invalid_key()
    key_id, secret = parsed

    # Revoked and expired keys are filtered here. now() is Postgres's clock, the same clock
    # that rotation uses to set expires_at, so the instances' own clocks never matter.
    query = select(ApiKey.secret_hash, ApiKey.org_id).where(
        ApiKey.key_id == key_id,
        ApiKey.revoked_at.is_(None),
        (ApiKey.expires_at.is_(None)) | (ApiKey.expires_at > func.now()),
    )
    row = (await session.execute(query)).one_or_none()
    # compare_digest takes the same time however many bytes match.
    if row is None or not hmac.compare_digest(row.secret_hash, hash_secret(secret, key_pepper())):
        raise invalid_key()
    return Caller(key_id=key_id, org_id=row.org_id)
