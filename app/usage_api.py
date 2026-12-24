"""GET /usage: what an org has used, over time and this month (DESIGN.md section 4.1).

Everything is counted from usage_events, the record of usage, and never from Redis.
"""

import uuid
from datetime import UTC, datetime, timedelta
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Header, Query, Request
from pydantic import BaseModel, BeforeValidator, Field
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.admin import require_admin
from app.auth import Caller, require_api_key
from app.errors import ApiError
from app.limiter import month_start, next_month
from app.models import Org, Plan, UsageEvent

router = APIRouter()

# Longer than the normal 500 ms: a full month on the pro plan is 2 million rows to count.
USAGE_STATEMENT_TIMEOUT_MS = 2_000

Granularity = Literal["day", "hour"]
BUCKET: dict[Granularity, timedelta] = {"day": timedelta(days=1), "hour": timedelta(hours=1)}
LONGEST: dict[Granularity, timedelta] = {"day": timedelta(days=366), "hour": timedelta(days=31)}
EPOCH = datetime(1970, 1, 1, tzinfo=UTC)


def parse_time(value: object) -> datetime:
    """ISO 8601 only; no timezone means UTC. Not left to pydantic, which would read 20261224
    as a Unix timestamp (a day in 1970) and answer with zeros."""
    try:
        parsed = datetime.fromisoformat(str(value))
        return (parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)).astimezone(UTC)
    except (ValueError, OverflowError):
        raise ValueError("must be an ISO 8601 date or time") from None


Time = Annotated[datetime, BeforeValidator(parse_time)]


class KeyUsage(BaseModel):
    key_id: str
    used: int
    last_used_at: datetime  # shows when an old key has gone quiet after a rotation


class Bucket(BaseModel):
    start: datetime
    used: int


class UsageResponse(BaseModel):
    org_id: uuid.UUID
    plan: str
    # The current month.
    month: str
    allowance: int
    used: int
    remaining: int
    resets_at: datetime
    by_key: list[KeyUsage]
    # The chosen period. "from" is a Python keyword, so only the JSON uses that name.
    from_: datetime = Field(serialization_alias="from")
    to: datetime
    granularity: Granularity
    total: int
    series: list[Bucket]


async def customer_or_operator(
    request: Request,
    x_admin_token: Annotated[str | None, Header()] = None,
    authorization: Annotated[str | None, Header()] = None,
    x_api_key: Annotated[str | None, Header()] = None,
) -> Caller | None:
    """The customer's key, or None for an operator. A dependency, so it runs before the
    parameters are checked (401 before 422)."""
    if x_admin_token is not None:
        require_admin(x_admin_token)
        return None
    return await require_api_key(request, authorization, x_api_key)


def org_to_show(caller: Caller | None, org_id: uuid.UUID | None) -> uuid.UUID:
    if caller is None:
        if org_id is None:
            raise ApiError(422, "invalid_request", "org_id is required with the admin token")
        return org_id
    if org_id is not None and org_id != caller.org_id:
        # The same answer whether or not that org exists.
        raise ApiError(403, "forbidden", "An API key can only see its own organization")
    return caller.org_id


def whole_buckets(start: datetime, end: datetime, granularity: Granularity) -> list[datetime]:
    """The start of every bucket that touches the period, or 422.

    The length limit applies to the period as asked, so "the last 31 days" is accepted even
    though rounding makes it a bucket longer.
    """
    if start >= end:
        raise ApiError(422, "invalid_request", "from must be before to")
    if end - start > LONGEST[granularity]:
        days = LONGEST[granularity].days
        raise ApiError(
            422, "invalid_request", f"At most {days} days with granularity {granularity}"
        )
    step = BUCKET[granularity]
    first = start - (start - EPOCH) % step
    count = -((first - end) // step)  # rounded up, so the last bucket holds the end
    return [first + i * step for i in range(count)]


@router.get("/usage")
async def get_usage(
    request: Request,
    caller: Annotated[Caller | None, Depends(customer_or_operator)],
    org_id: uuid.UUID | None = None,
    from_: Annotated[Time | None, Query(alias="from")] = None,
    to: Time | None = None,
    granularity: Granularity = "day",
) -> UsageResponse:
    # No limiter here: a customer who has used everything up must still be able to see it.
    org = org_to_show(caller, org_id)
    now = datetime.now(UTC)
    month, resets_at = month_start(now), next_month(now)
    step = BUCKET[granularity]
    # "to" is not included, so the default is just after now: never an empty period, even at
    # midnight on the 1st.
    starts = whole_buckets(from_ or month, to or now + timedelta(microseconds=1), granularity)
    try:
        end = starts[-1] + step
    except OverflowError:
        raise ApiError(422, "invalid_request", "to is too far in the future") from None

    by_key_query = (
        select(UsageEvent.key_id, func.count().label("used"), func.max(UsageEvent.ts).label("last"))
        .where(UsageEvent.org_id == org, UsageEvent.ts >= month, UsageEvent.ts < resets_at)
        .group_by(UsageEvent.key_id)
        .order_by(UsageEvent.key_id)
    )
    # date_bin, not date_trunc: the same UTC days and hours, about 3 times faster.
    bucket = func.date_bin(step, UsageEvent.ts, starts[0]).label("bucket")
    series_query = (
        select(bucket, func.count().label("used"))
        .where(UsageEvent.org_id == org, UsageEvent.ts >= starts[0], UsageEvent.ts < end)
        .group_by(text("bucket"))
    )

    maker: async_sessionmaker[AsyncSession] = request.app.state.sessionmaker
    async with maker() as session:
        # One snapshot for all the queries, so the month and the series agree with each other
        # even while new requests are being recorded.
        await session.connection(execution_options={"isolation_level": "REPEATABLE READ"})
        await session.execute(text(f"SET LOCAL statement_timeout = {USAGE_STATEMENT_TIMEOUT_MS}"))
        plan = (
            await session.execute(
                select(Plan.name, Plan.monthly_quota)
                .join(Org, Org.plan_id == Plan.id)
                .where(Org.id == org)
            )
        ).one_or_none()
        if plan is None:
            raise ApiError(404, "not_found", "Org not found")
        keys = [
            KeyUsage(key_id=row.key_id, used=row.used, last_used_at=row.last)
            for row in await session.execute(by_key_query)
        ]
        counted = {row.bucket: row.used for row in await session.execute(series_query)}

    used = sum(key.used for key in keys)
    series = [Bucket(start=start, used=counted.get(start, 0)) for start in starts]
    return UsageResponse(
        org_id=org,
        plan=plan.name,
        month=f"{month:%Y-%m}",
        allowance=plan.monthly_quota,
        used=used,
        remaining=max(0, plan.monthly_quota - used),  # below 0 after a downgrade
        resets_at=resets_at,
        by_key=keys,
        from_=starts[0],
        to=end,
        granularity=granularity,
        total=sum(b.used for b in series),
        series=series,
    )
