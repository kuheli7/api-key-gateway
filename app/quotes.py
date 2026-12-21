"""The product being sold: a read-only quotes API with dummy data."""

import hashlib
import re
from datetime import UTC, datetime
from typing import Annotated

from fastapi import APIRouter, Depends
from pydantic import BaseModel

from app.auth import Caller, require_api_key
from app.errors import ApiError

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
    caller: Annotated[Caller, Depends(require_api_key)], symbol: str = "ACME"
) -> Quote:
    # The symbol is checked here, after the key, so a request without a valid key always gets
    # 401 (FastAPI's own validation would answer 422 before looking at the key).
    if not SYMBOL.fullmatch(symbol):
        raise ApiError(422, "invalid_request", "symbol must be 1 to 5 letters")
    return dummy_quote(symbol.upper(), datetime.now(UTC))
