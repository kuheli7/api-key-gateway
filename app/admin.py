"""Operator endpoints. Every route here needs the X-Admin-Token header."""

import hmac
import uuid
from datetime import datetime, timedelta
from typing import Annotated, Self

from fastapi import APIRouter, Depends, Header
from pydantic import AfterValidator, BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import func, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth import KEY_IS_ACTIVE
from app.config import admin_token, key_pepper
from app.db import get_session
from app.errors import ApiError
from app.keys import NewKey, generate_key, hash_secret
from app.models import ApiKey, Org, Plan

DEFAULT_PLAN = "standard"
MAX_INTEGER = 2_147_483_647
DEFAULT_GRACE_SECONDS = 24 * 3600
MAX_GRACE_SECONDS = 7 * 24 * 3600


def require_admin(x_admin_token: Annotated[str | None, Header()] = None) -> None:
    # compare_digest takes the same time however many characters match.
    if x_admin_token is None or not hmac.compare_digest(
        x_admin_token.encode(), admin_token().encode()
    ):
        raise ApiError(401, "invalid_admin_token", "Invalid or missing admin token")


router = APIRouter(prefix="/admin", dependencies=[Depends(require_admin)])
Session = Annotated[AsyncSession, Depends(get_session)]


def reject_zero(value: str) -> str:
    # Postgres cannot store zero characters in text.
    if "\x00" in value:
        raise ValueError("text cannot contain a zero character")
    return value


Text = Annotated[str, AfterValidator(reject_zero)]


class CreateKeyRequest(BaseModel):
    """Give org_id (existing org), or org_name and/or plan (org made if missing), or nothing."""

    org_id: uuid.UUID | None = None
    org_name: Text | None = Field(default=None, min_length=1, max_length=100)
    plan: Text | None = None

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


class RotateKeyRequest(BaseModel):
    # A typo in the field name must not quietly give a leaked key the default 24 hours.
    model_config = ConfigDict(extra="forbid")

    grace_seconds: int = Field(default=DEFAULT_GRACE_SECONDS, ge=0, le=MAX_GRACE_SECONDS)


class RotateKeyResponse(CreateKeyResponse):
    rotated_from: str
    old_key_expires_at: datetime


class CreateOrgRequest(BaseModel):
    name: Text = Field(min_length=1, max_length=100)
    plan: Text | None = None


class OrgResponse(BaseModel):
    id: uuid.UUID
    name: str
    plan: str
    created_at: datetime


class MoveOrgRequest(BaseModel):
    plan: Text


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


class PlanChanges(BaseModel):
    """Only the numbers given are changed. Anything else (a typo, a new name) is refused."""

    model_config = ConfigDict(extra="forbid")

    rate_per_sec: int | None = Field(default=None, ge=1, le=MAX_INTEGER)
    burst: int | None = Field(default=None, ge=1, le=MAX_INTEGER)
    monthly_quota: int | None = Field(default=None, ge=0, le=MAX_INTEGER)

    @model_validator(mode="after")
    def something_to_change(self) -> Self:
        if not self.model_dump(exclude_none=True):
            raise ValueError("give at least one of rate_per_sec, burst and monthly_quota")
        return self


async def plan_by_name(session: AsyncSession, name: str) -> Plan:
    plan = (await session.execute(select(Plan).where(Plan.name == name))).scalar_one_or_none()
    if plan is None:
        raise ApiError(422, "invalid_request", f"Unknown plan: {name}")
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
        raise ApiError(409, "org_plan_conflict", "The org exists on a different plan")
    return org


async def add_key(
    session: AsyncSession, org_id: uuid.UUID, rotated_from: str | None = None
) -> tuple[NewKey, ApiKey]:
    new = generate_key()
    row = ApiKey(
        key_id=new.key_id,
        org_id=org_id,
        secret_hash=hash_secret(new.secret, key_pepper()),
        rotated_from=rotated_from,
    )
    session.add(row)
    await session.flush()
    await session.refresh(row)  # load created_at, set by Postgres
    return new, row


@router.post("/keys", status_code=201)
async def create_key(session: Session, body: CreateKeyRequest | None = None) -> CreateKeyResponse:
    request = body or CreateKeyRequest()
    if request.org_id is not None:
        found = await session.get(Org, request.org_id)
        if found is None:
            raise ApiError(404, "not_found", "Org not found")
        org = found
    else:
        org = await find_or_create_org(session, request.org_name, request.plan)

    new, row = await add_key(session, org.id)
    plan = await session.get_one(Plan, org.plan_id)
    await session.commit()
    return CreateKeyResponse(
        key_id=row.key_id,
        api_key=new.api_key,
        org_id=org.id,
        plan=plan.name,
        created_at=row.created_at,
    )


@router.post("/keys/{key_id}/rotate", status_code=201)
async def rotate_key(
    session: Session, key_id: Text, body: RotateKeyRequest | None = None
) -> RotateKeyResponse:
    """A new key for the same org. The old key keeps working until the grace period ends."""
    grace = timedelta(seconds=(body or RotateKeyRequest()).grace_seconds)
    # The row stays locked until the commit, so of two rotations at once the second one waits
    # and then sees the first one's new key. key_share=True (FOR NO KEY UPDATE): usage writes
    # refer to this row too, and with a plain FOR UPDATE the customer's requests would wait.
    found = (
        await session.execute(
            select(ApiKey, KEY_IS_ACTIVE)
            .where(ApiKey.key_id == key_id)
            .with_for_update(key_share=True)
        )
    ).one_or_none()
    if found is None:
        raise ApiError(404, "not_found", "Key not found")
    old, active = found
    if not active:
        raise ApiError(409, "key_not_active", "The key is revoked or expired")
    replacement = await session.scalar(select(ApiKey.key_id).where(ApiKey.rotated_from == key_id))
    if replacement is not None:
        raise ApiError(
            409, "key_already_rotated", "The key was already rotated", {"key_id": replacement}
        )

    new, row = await add_key(session, old.org_id, rotated_from=key_id)
    expires_at = await session.scalar(
        update(ApiKey)
        .where(ApiKey.key_id == key_id)
        .values(expires_at=func.now() + grace)
        .returning(ApiKey.expires_at)
    )
    plan = await session.scalar(select(Plan.name).join(Org).where(Org.id == old.org_id))
    assert expires_at is not None and plan is not None
    await session.commit()
    return RotateKeyResponse(
        key_id=row.key_id,
        api_key=new.api_key,
        org_id=row.org_id,
        plan=plan,
        created_at=row.created_at,
        rotated_from=key_id,
        old_key_expires_at=expires_at,
    )


@router.post("/keys/{key_id}/revoke")
async def revoke_key(session: Session, key_id: Text) -> KeyInfo:
    """Stop a key now, also during its grace period. The org's other keys are not touched."""
    key = await session.scalar(
        update(ApiKey)
        .where(ApiKey.key_id == key_id)
        # Revoking again keeps the first time.
        .values(revoked_at=func.coalesce(ApiKey.revoked_at, func.now()))
        .returning(ApiKey)
    )
    if key is None:
        raise ApiError(404, "not_found", "Key not found")
    await session.commit()
    return KeyInfo.model_validate(key, from_attributes=True)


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
        raise ApiError(409, "name_taken", "Org name already taken")
    await session.commit()
    return OrgResponse(id=org.id, name=org.name, plan=plan.name, created_at=org.created_at)


@router.get("/orgs/{org_id}")
async def get_org(session: Session, org_id: uuid.UUID) -> OrgDetail:
    stmt = select(Org, Plan.name).join(Plan).where(Org.id == org_id)
    row = (await session.execute(stmt)).one_or_none()
    if row is None:
        raise ApiError(404, "not_found", "Org not found")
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


@router.put("/orgs/{org_id}/plan")
async def move_org(session: Session, org_id: uuid.UUID, body: MoveOrgRequest) -> OrgResponse:
    """Usage already counted this month stays, so a smaller plan can block the org at once."""
    plan = await plan_by_name(session, body.plan)
    org = await session.scalar(
        update(Org).where(Org.id == org_id).values(plan_id=plan.id).returning(Org)
    )
    if org is None:
        raise ApiError(404, "not_found", "Org not found")
    await session.commit()
    return OrgResponse(id=org.id, name=org.name, plan=plan.name, created_at=org.created_at)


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
        raise ApiError(409, "name_taken", "Plan name already taken")
    await session.commit()
    return PlanInfo.model_validate(plan, from_attributes=True)


@router.patch("/plans/{name}")
async def change_plan(session: Session, name: Text, body: PlanChanges) -> PlanInfo:
    """Applies to every org on the plan, from its next request."""
    plan = await session.scalar(
        update(Plan)
        .where(Plan.name == name)
        .values(**body.model_dump(exclude_none=True))
        .returning(Plan)
    )
    if plan is None:
        raise ApiError(404, "not_found", "Plan not found")
    await session.commit()
    return PlanInfo.model_validate(plan, from_attributes=True)
