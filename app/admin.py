"""Operator endpoints. Every route here needs the X-Admin-Token header."""

import hmac
import uuid
from datetime import datetime
from typing import Annotated, Self

from fastapi import APIRouter, Depends, Header, HTTPException
from pydantic import BaseModel, Field, model_validator
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import admin_token, key_pepper
from app.db import get_session
from app.keys import generate_key, hash_secret
from app.models import ApiKey, Org, Plan

DEFAULT_PLAN = "standard"


def require_admin(x_admin_token: Annotated[str | None, Header()] = None) -> None:
    # compare_digest takes the same time however many characters match.
    if x_admin_token is None or not hmac.compare_digest(
        x_admin_token.encode(), admin_token().encode()
    ):
        raise HTTPException(status_code=401, detail="invalid admin token")


router = APIRouter(prefix="/admin", dependencies=[Depends(require_admin)])
Session = Annotated[AsyncSession, Depends(get_session)]


class CreateKeyRequest(BaseModel):
    """Give org_id (existing org), or org_name and/or plan (org made if missing), or nothing."""

    org_id: uuid.UUID | None = None
    org_name: str | None = Field(default=None, min_length=1, max_length=100)
    plan: str | None = None

    @model_validator(mode="after")
    def org_id_alone(self) -> Self:
        if self.org_id is not None and (self.org_name is not None or self.plan is not None):
            raise ValueError("give org_id on its own, or org_name and plan")
        return self


class CreateKeyResponse(BaseModel):
    key_id: str
    api_key: str
    org_id: uuid.UUID
    plan: str
    created_at: datetime


async def plan_by_name(session: AsyncSession, name: str) -> Plan:
    plan = (await session.execute(select(Plan).where(Plan.name == name))).scalar_one_or_none()
    if plan is None:
        raise HTTPException(status_code=422, detail=f"unknown plan: {name}")
    return plan


async def find_or_create_org(session: AsyncSession, name: str | None, plan_name: str | None) -> Org:
    plan = await plan_by_name(session, plan_name or DEFAULT_PLAN)
    if name is None:
        # Empty body: a new org of its own, so two callers never share limits or usage.
        org = Org(name=f"org-{uuid.uuid4().hex}", plan_id=plan.id)
        session.add(org)
        await session.flush()
        return org
    # ON CONFLICT DO NOTHING: two requests creating the same org at once both end up with it.
    await session.execute(
        insert(Org)
        .values(name=name, plan_id=plan.id)
        .on_conflict_do_nothing(index_elements=["name"])
    )
    org = (await session.execute(select(Org).where(Org.name == name))).scalar_one()
    if plan_name is not None and org.plan_id != plan.id:
        # Creating a key never changes a plan; that is a separate operator action.
        raise HTTPException(status_code=409, detail="org exists on a different plan")
    return org


@router.post("/keys", status_code=201)
async def create_key(session: Session, body: CreateKeyRequest | None = None) -> CreateKeyResponse:
    request = body or CreateKeyRequest()
    if request.org_id is not None:
        found = await session.get(Org, request.org_id)
        if found is None:
            raise HTTPException(status_code=404, detail="org not found")
        org = found
    else:
        org = await find_or_create_org(session, request.org_name, request.plan)

    new = generate_key()
    row = ApiKey(
        key_id=new.key_id, org_id=org.id, secret_hash=hash_secret(new.secret, key_pepper())
    )
    session.add(row)
    await session.flush()
    await session.refresh(row)  # load created_at, set by Postgres
    plan = await session.get_one(Plan, org.plan_id)
    await session.commit()
    return CreateKeyResponse(
        key_id=row.key_id,
        api_key=new.api_key,
        org_id=org.id,
        plan=plan.name,
        created_at=row.created_at,
    )
