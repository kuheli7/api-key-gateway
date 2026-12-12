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
MAX_INTEGER = 2_147_483_647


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


class CreateOrgRequest(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    plan: str | None = None


class OrgResponse(BaseModel):
    id: uuid.UUID
    name: str
    plan: str
    created_at: datetime


class KeyInfo(BaseModel):
    key_id: str
    created_at: datetime
    expires_at: datetime | None
    revoked_at: datetime | None
    rotated_from: str | None


class OrgDetail(OrgResponse):
    keys: list[KeyInfo]


class PlanInfo(BaseModel):
    name: str = Field(pattern=r"^[a-z0-9-]{1,50}$")
    rate_per_sec: int = Field(ge=1, le=MAX_INTEGER)
    burst: int = Field(ge=1, le=MAX_INTEGER)
    monthly_quota: int = Field(ge=0, le=MAX_INTEGER)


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


@router.post("/orgs", status_code=201)
async def create_org(session: Session, body: CreateOrgRequest) -> OrgResponse:
    plan = await plan_by_name(session, DEFAULT_PLAN if body.plan is None else body.plan)
    stmt = (
        insert(Org)
        .values(name=body.name, plan_id=plan.id)
        .on_conflict_do_nothing(index_elements=[Org.name])
        .returning(Org)
    )
    org = (await session.execute(stmt)).scalar_one_or_none()
    if org is None:
        raise HTTPException(status_code=409, detail="org name already taken")
    await session.commit()
    return OrgResponse(id=org.id, name=org.name, plan=plan.name, created_at=org.created_at)


@router.get("/orgs/{org_id}")
async def get_org(session: Session, org_id: uuid.UUID) -> OrgDetail:
    stmt = select(Org, Plan.name).join(Plan).where(Org.id == org_id)
    row = (await session.execute(stmt)).one_or_none()
    if row is None:
        raise HTTPException(status_code=404, detail="org not found")
    org, plan = row
    keys = await session.execute(
        select(
            ApiKey.key_id,
            ApiKey.created_at,
            ApiKey.expires_at,
            ApiKey.revoked_at,
            ApiKey.rotated_from,
        )
        .where(ApiKey.org_id == org_id)
        .order_by(ApiKey.created_at, ApiKey.key_id)
    )
    return OrgDetail(
        id=org.id,
        name=org.name,
        plan=plan,
        created_at=org.created_at,
        keys=[KeyInfo.model_validate(key) for key in keys.mappings()],
    )


@router.get("/plans")
async def list_plans(session: Session) -> list[PlanInfo]:
    plans = await session.scalars(select(Plan).order_by(Plan.id))
    return [PlanInfo.model_validate(plan, from_attributes=True) for plan in plans]


@router.post("/plans", status_code=201)
async def create_plan(session: Session, body: PlanInfo) -> PlanInfo:
    stmt = (
        insert(Plan)
        .values(**body.model_dump())
        .on_conflict_do_nothing(index_elements=[Plan.name])
        .returning(Plan)
    )
    plan = (await session.execute(stmt)).scalar_one_or_none()
    if plan is None:
        raise HTTPException(status_code=409, detail="plan name already taken")
    await session.commit()
    return PlanInfo.model_validate(plan, from_attributes=True)
