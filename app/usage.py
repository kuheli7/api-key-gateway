"""Usage: one row per 2xx from /v1/quote, committed before the response leaves.

DESIGN.md section 1 (step 5) and section 2.1 ("Commit result unknown").
"""

import asyncio
import logging
import uuid

from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.errors import ApiError
from app.limiter import Admission
from app.models import UsageEvent

log = logging.getLogger(__name__)


async def insert_usage(maker: async_sessionmaker[AsyncSession], row: dict[str, object]) -> None:
    # ON CONFLICT: if an earlier try did commit, writing the row again changes nothing.
    statement = (
        insert(UsageEvent).values(**row).on_conflict_do_nothing(index_elements=["request_id"])
    )
    async with maker() as session:
        await session.execute(statement)
        # With app.state.autocommit the row is already committed here, and this does nothing.
        await session.commit()


async def record_usage(
    maker: async_sessionmaker[AsyncSession],
    request_id: uuid.UUID,
    key_id: str,
    admission: Admission,
) -> None:
    """Write the usage row, or raise 503 usage_unconfirmed. The month count is never given
    back here: the row may have been committed even when we got an error."""
    row: dict[str, object] = {
        "request_id": request_id,  # made by the server, never taken from the client
        "org_id": admission.org_id,
        "key_id": key_id,
        "ts": admission.admitted_at,  # the same instant the month counter used
    }
    try:
        await insert_usage(maker, row)
        return
    except (Exception, asyncio.CancelledError) as exc:
        # The connection can break after Postgres commits but before we hear back, and the
        # request's 3 s limit can end in the middle of the commit. Either way the result is
        # unknown, so try once more on a new connection instead of stopping half-way.
        log.warning("usage write failed (%s), retrying once", type(exc).__name__)
    try:
        await insert_usage(maker, row)
    except (Exception, asyncio.CancelledError) as exc:
        # Also when the 3 s end here: this row may be committed too, so never "unavailable".
        log.error("usage write failed twice (%s)", type(exc).__name__)
        raise ApiError(
            503,
            "usage_unconfirmed",
            "The request may or may not have been counted; try again shortly",
            headers={"Retry-After": "1"},
        ) from exc
