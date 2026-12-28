"""The product being sold: a read-only quotes API with dummy data."""

import hashlib
import re
import uuid
from datetime import UTC, datetime
from typing import Annotated

from fastapi import APIRouter, Depends, Request, Response
from pydantic import BaseModel

from app.auth import Caller, require_api_key
from app.errors import ApiError
from app.limiter import Limiter
from app.timing import add_timing_header, timed
from app.usage import record_usage

router = APIRouter(prefix="/v1")

SYMBOL = re.compile(r"[A-Za-z]{1,5}")


class Quote(BaseModel):
    symbol: str
    price: float
    currency: str
    as_of: datetime


def dummy_quote(symbol: str, now: datetime) -> Quote:
    """A made-up price that depends on the symbol and the minute, so it moves but is repeatable."""
    minute = now.astimezone(UTC).replace(second=0, microsecond=0)
    digest = hashlib.sha256(f"{symbol}:{minute.isoformat()}".encode()).digest()
    cents = 1_000 + int.from_bytes(digest[:4], "big") % 99_000  # 10.00 to 999.99
    return Quote(symbol=symbol, price=cents / 100, currency="USD", as_of=minute)


@router.get("/quote")
async def get_quote(
    request: Request,
    response: Response,
    caller: Annotated[Caller, Depends(require_api_key)],
    symbol: str = "ACME",
) -> Quote:
    # DESIGN.md section 1: key (401), then limits (429), then validation (422), then serve.
    limiter: Limiter = request.app.state.limiter
    with timed(request, "limit"):
        admission = await limiter.admit(caller.org_id, caller.limits)
    try:
        # The symbol is checked here, after the key and the limits, so a bad parameter can't
        # skip either check (FastAPI's own validation would answer 422 before both).
        if not SYMBOL.fullmatch(symbol):
            raise ApiError(422, "invalid_request", "symbol must be 1 to 5 letters")
        quote = dummy_quote(symbol.upper(), datetime.now(UTC))
    except BaseException as exc:
        # Not served, so not counted: give the month count back (the rate token stays used).
        await limiter.give_back(admission)
        if isinstance(exc, ApiError):
            exc.headers = {**admission.headers(), **exc.headers}
        raise
    # Step 5, outside the try above: a failed write keeps the month count, because the row
    # may have been committed anyway. The 200 leaves only after the row is committed.
    request_id = uuid.UUID(request.state.request_id)
    with timed(request, "write"):
        await record_usage(request.app.state.sessionmaker, request_id, caller.key_id, admission)
    response.headers.update(admission.headers())
    add_timing_header(request, response)
    return quote
