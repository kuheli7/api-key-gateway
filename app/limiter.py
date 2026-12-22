"""Rate limit and monthly allowance, shared by all instances through Redis.

DESIGN.md section 1 (step 2 and "Giving back the month count") and section 2.1.
Redis runs one script at a time, so every instance sees the same bucket and the same count.
"""

import asyncio
import contextlib
import logging
import math
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from redis.asyncio import Redis
from redis.exceptions import RedisError
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.errors import ApiError
from app.models import UsageEvent

log = logging.getLogger(__name__)

REBUILD_LOCK_SECONDS = 6
REBUILD_COUNT_TIMEOUT_MS = 5_000
POLL_EVERY = 0.05  # seconds between checks while another request rebuilds the counter
POLL_FOR = 1.0  # then give up with 503
COUNTER_KEPT_AFTER_MONTH = timedelta(days=2)

# KEYS[1] = bucket:{org}, KEYS[2] = quota:{org}:{YYYY-MM}; ARGV = rate_per_sec, burst, quota.
# Returns {status, whole tokens left, month count, ms until a token is back, ms until full}.
# Time is whole milliseconds from Redis's own clock, so the instances' clocks never matter.
ADMIT = """
local count = redis.call('GET', KEYS[2])
if not count then
  return {'missing', 0, 0, 0, 0}
end
count = tonumber(count)
local rate = tonumber(ARGV[1])
local burst = tonumber(ARGV[2])
local quota = tonumber(ARGV[3])

local t = redis.call('TIME')
local now = tonumber(t[1]) * 1000 + math.floor(tonumber(t[2]) / 1000)
local saved = redis.call('HMGET', KEYS[1], 'tokens', 'ts')
local tokens = tonumber(saved[1])
local ts = tonumber(saved[2])
if not tokens or not ts then
  tokens, ts = burst, now
end
-- Refill, but never above the current burst, so a smaller plan applies at once.
tokens = math.min(burst, tokens + math.max(0, now - ts) * rate / 1000)

local status = 'ok'
local retry_ms = 0
if count >= quota then
  status = 'monthly_quota_exceeded'
elseif tokens < 1 then
  status = 'rate_limited'
  retry_ms = math.ceil((1 - tokens) * 1000 / rate)
else
  tokens = tokens - 1
  count = redis.call('INCR', KEYS[2])
end
local full_ms = math.ceil((burst - tokens) * 1000 / rate)
if status == 'ok' then
  redis.call('HSET', KEYS[1], 'tokens', tokens, 'ts', now)
  -- A bucket that would be full again is the same as no bucket, so it can expire then.
  redis.call('PEXPIRE', KEYS[1], full_ms + 60000)
end
return {status, math.floor(tokens), count, retry_ms, full_ms}
"""

# Takes 1 off the month count, but only if it is above 0. A missing key (Redis restarted)
# stays missing, so the count can never go below 0.
GIVE_BACK = """
local count = tonumber(redis.call('GET', KEYS[1]))
if count and count > 0 then
  return redis.call('DECR', KEYS[1])
end
return -1
"""


@dataclass(frozen=True)
class Limits:
    rate_per_sec: int
    burst: int
    monthly_quota: int


def month_start(t: datetime) -> datetime:
    return t.astimezone(UTC).replace(day=1, hour=0, minute=0, second=0, microsecond=0)


def next_month(t: datetime) -> datetime:
    return (month_start(t) + timedelta(days=32)).replace(day=1)


def quota_key(org_id: uuid.UUID, admitted_at: datetime) -> str:
    return f"quota:{org_id}:{admitted_at.astimezone(UTC):%Y-%m}"


def bucket_key(org_id: uuid.UUID) -> str:
    return f"bucket:{org_id}"


def whole_seconds(ms: float) -> int:
    """Seconds for Retry-After and the reset headers: rounded up, at least 1."""
    return max(1, math.ceil(ms / 1000))


@dataclass
class Admission:
    """One request's result from the limiter, kept for the rest of the request."""

    org_id: uuid.UUID
    limits: Limits
    admitted_at: datetime
    quota_key: str  # saved here, so a give-back after midnight still corrects the right month
    tokens_left: int
    month_count: int
    full_ms: int

    def headers(self) -> dict[str, str]:
        quota_reset_ms = (next_month(self.admitted_at) - self.admitted_at).total_seconds() * 1000
        return {
            "RateLimit-Limit": str(self.limits.burst),
            "RateLimit-Remaining": str(self.tokens_left),
            "RateLimit-Reset": str(whole_seconds(self.full_ms)),
            "X-Quota-Limit": str(self.limits.monthly_quota),
            "X-Quota-Remaining": str(max(0, self.limits.monthly_quota - self.month_count)),
            "X-Quota-Reset": str(whole_seconds(quota_reset_ms)),
        }


def unavailable() -> ApiError:
    return ApiError(503, "unavailable", "Try again shortly", headers={"Retry-After": "1"})


class Limiter:
    def __init__(self, redis: Redis, sessionmaker: async_sessionmaker[AsyncSession]) -> None:
        self.redis = redis
        self.sessionmaker = sessionmaker
        self.admit_script = redis.register_script(ADMIT)
        self.give_back_script = redis.register_script(GIVE_BACK)
        # Strong references, so a running rebuild is not garbage-collected.
        self.rebuilds: set[asyncio.Task[None]] = set()

    async def admit(self, org_id: uuid.UUID, limits: Limits) -> Admission:
        """Take one token and add 1 to the month count, or raise 429 (or 503)."""
        admitted_at = datetime.now(UTC)  # read once: the month and the usage row both use it
        key = quota_key(org_id, admitted_at)
        args = [limits.rate_per_sec, limits.burst, limits.monthly_quota]
        give_up_at = asyncio.get_running_loop().time() + POLL_FOR
        while True:
            # No retry on a Redis error: the call may already have counted (DESIGN.md 2.3).
            reply = await self.admit_script(keys=[bucket_key(org_id), key], args=args)
            status, tokens_left, count, retry_ms, full_ms = parse_reply(reply)
            if status != "missing":
                break
            await self.start_rebuild(org_id, admitted_at, key)
            if asyncio.get_running_loop().time() >= give_up_at:
                raise unavailable()
            await asyncio.sleep(POLL_EVERY)

        admission = Admission(org_id, limits, admitted_at, key, tokens_left, count, full_ms)
        if status == "ok":
            return admission
        headers = admission.headers()
        if status == "rate_limited":
            headers["Retry-After"] = str(whole_seconds(retry_ms))
            raise ApiError(
                429, "rate_limited", "Too many requests", {"retry_after_ms": retry_ms}, headers
            )
        resets_at = next_month(admitted_at)
        headers["Retry-After"] = headers["X-Quota-Reset"]
        raise ApiError(
            429,
            "monthly_quota_exceeded",
            "Monthly allowance used up",
            {"resets_at": resets_at.isoformat().replace("+00:00", "Z")},
            headers,
        )

    async def give_back(self, admission: Admission) -> None:
        """Undo the month count of a request that failed after it was admitted. The rate token
        is not given back. Best effort: if Redis fails, the count stays, which is stricter."""
        try:
            reply = await self.give_back_script(keys=[admission.quota_key])
        except RedisError:
            log.warning("give-back failed for %s", admission.quota_key)
            return
        if isinstance(reply, int) and reply >= 0:
            admission.month_count = reply

    async def start_rebuild(self, org_id: uuid.UUID, admitted_at: datetime, key: str) -> None:
        """Only the request that gets the lock rebuilds; the others keep checking the counter."""
        if not await self.redis.set(f"rebuild:{key}", "1", nx=True, ex=REBUILD_LOCK_SECONDS):
            return
        # Its own task, so a request that gives up does not cancel the rebuild.
        task = asyncio.create_task(self.rebuild(org_id, admitted_at, key))
        self.rebuilds.add(task)
        task.add_done_callback(self.rebuilds.discard)

    async def rebuild(self, org_id: uuid.UUID, admitted_at: datetime, key: str) -> None:
        """Set the month counter from Postgres, the record of usage."""
        try:
            count = await self.count_usage(org_id, admitted_at)
            expire_at = next_month(admitted_at) + COUNTER_KEPT_AFTER_MONTH
            # NX: if a counter is there already, keep it.
            await self.redis.set(key, count, nx=True, exat=int(expire_at.timestamp()))
            # The lock is kept until it expires: a request that saw "missing" just before the
            # counter was set must not start a second rebuild.
        except Exception:
            log.exception("rebuild of %s failed", key)
            # Free the lock at once, so the next request can try again. If this fails too,
            # the lock expires by itself after REBUILD_LOCK_SECONDS.
            with contextlib.suppress(RedisError):
                await self.redis.delete(f"rebuild:{key}")

    async def count_usage(self, org_id: uuid.UUID, admitted_at: datetime) -> int:
        start = month_start(admitted_at)
        query = select(func.count()).where(
            UsageEvent.org_id == org_id,
            UsageEvent.ts >= start,
            UsageEvent.ts < next_month(admitted_at),
        )
        async with self.sessionmaker() as session:
            await session.execute(text(f"SET LOCAL statement_timeout = {REBUILD_COUNT_TIMEOUT_MS}"))
            return int((await session.execute(query)).scalar_one())


def parse_reply(reply: object) -> tuple[str, int, int, int, int]:
    """The admit script's reply, checked, so a wrong shape fails loudly."""
    if not isinstance(reply, list) or len(reply) != 5:
        raise RuntimeError(f"unexpected limiter reply: {reply!r}")
    status, *numbers = reply
    if isinstance(status, bytes):
        status = status.decode()
    if not isinstance(status, str) or not all(isinstance(n, int) for n in numbers):
        raise RuntimeError(f"unexpected limiter reply: {reply!r}")
    return status, numbers[0], numbers[1], numbers[2], numbers[3]
