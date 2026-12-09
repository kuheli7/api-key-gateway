"""Database tables. See DESIGN.md section 4."""

import uuid
from datetime import datetime

from sqlalchemy import DateTime, ForeignKey, Index, Integer, LargeBinary, String, Uuid, func
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


class Base(DeclarativeBase):
    pass


class Plan(Base):
    __tablename__ = "plans"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(50), unique=True)
    rate_per_sec: Mapped[int] = mapped_column(Integer)  # token bucket refill
    burst: Mapped[int] = mapped_column(Integer)  # token bucket capacity
    monthly_quota: Mapped[int] = mapped_column(Integer)  # 2xx responses per calendar month (UTC)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class Org(Base):
    __tablename__ = "orgs"

    id: Mapped[uuid.UUID] = mapped_column(
        Uuid, primary_key=True, server_default=func.gen_random_uuid()
    )
    name: Mapped[str] = mapped_column(String(100), unique=True)
    plan_id: Mapped[int] = mapped_column(ForeignKey("plans.id"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class ApiKey(Base):
    __tablename__ = "api_keys"

    # The public part of the key (qk_<key_id>_<secret>). The secret itself is never stored.
    key_id: Mapped[str] = mapped_column(String(12), primary_key=True)
    org_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("orgs.id"), index=True)
    # HMAC-SHA256(KEY_PEPPER, secret): 32 bytes. Useless without the pepper, which is not in the DB.
    secret_hash: Mapped[bytes] = mapped_column(LargeBinary(32))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))  # set by rotation
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    rotated_from: Mapped[str | None] = mapped_column(ForeignKey("api_keys.key_id"))


class UsageEvent(Base):
    """One row per 2xx response from /v1/quote. This table is the record of usage."""

    __tablename__ = "usage_events"
    __table_args__ = (Index("ix_usage_events_org_ts", "org_id", "ts"),)

    # Primary key, so writing the same request twice can never count it twice.
    request_id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True)
    org_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("orgs.id"))
    key_id: Mapped[str] = mapped_column(ForeignKey("api_keys.key_id"))
    ts: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
