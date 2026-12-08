"""Limits of one API key, kept in Redis (task 4, step 1.5): requests per minute and money per day.

Rate: a fixed window of one minute per client (rl:<client>:<minute>). INCRBY and EXPIRE go in ONE transaction
(MULTI/EXEC): a counter that was incremented always gets its expiry, even if the server dies between the two commands,
so a key can never stay without a TTL and block its client forever. Over the limit -> 429 with Retry-After (seconds to
the next window). Every request with a valid key counts, a cache hit and a rejected body (422) too: a client that loops
on one request is stopped whatever the request is.

Budget: USD per client per UTC day (budget:<client>:<date>). Before the agent runs, the most one request may cost
(limits.max_cost_usd of task 3) is reserved with one INCRBYFLOAT: the reservation and the check are one atomic step, so
twenty requests at once cannot all pass on the same remaining money. After the request the reservation is replaced by
the real cost (a cache hit costs 0). A request that crashed or was cancelled keeps its reservation: its real cost is not
known, and counting too much is the safe error. Over the budget -> 429 budget_exceeded, Retry-After = seconds to
midnight UTC. The agent's own budget per request (task 3) still stops one request; this one stops a client per day.

Redis down -> 503 limits_unavailable: without its counters the server cannot know whether a client is over the budget,
and serving anyway could spend money without a limit. (The cache, in contrast, is skipped when Redis is down.)"""
from __future__ import annotations

import logging
import math
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

log = logging.getLogger("api.limits")
WINDOW_S = 60
DAY_S = 86400


class LimitExceeded(Exception):
    def __init__(self, kind: str, detail: str, retry_after_s: int):
        super().__init__(detail)
        self.kind, self.detail, self.retry_after_s = kind, detail, max(1, int(retry_after_s))


class LimitsUnavailable(Exception):
    pass


@dataclass
class RateInfo:
    limit: int
    remaining: int
    reset_s: int


@dataclass
class Reservation:
    key: str
    amount: float
    spent_after: float          # what the client had spent today, this reservation included


class Limiter:
    """redis: a redis.asyncio client (None: every limited request gets 503); clock: replaces time.time in the tests."""

    def __init__(self, redis, per_minute: int = 20, daily_usd: float = 1.0, reserve_usd: float = 0.02, clock=time.time):
        self.redis, self.per_minute, self.daily_usd, self.reserve_usd, self.clock = redis, per_minute, daily_usd, reserve_usd, clock

    def _day(self) -> tuple[str, int]:
        """(UTC date, seconds to midnight UTC)."""
        now = datetime.fromtimestamp(self.clock(), timezone.utc)
        midnight = (now + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
        return now.strftime("%Y-%m-%d"), math.ceil((midnight - now).total_seconds())

    def _need_redis(self):
        if self.redis is None:
            raise LimitsUnavailable("Redis is not connected")

    async def hit(self, client_id: str, n: int = 1) -> RateInfo:
        """Count n requests of the client in the current minute (a job of n questions counts n) -> what is left, or
        LimitExceeded."""
        self._need_redis()
        now = self.clock()
        window = int(now // WINDOW_S)
        key = f"rl:{client_id}:{window}"
        reset = math.ceil((window + 1) * WINDOW_S - now)
        try:
            async with self.redis.pipeline(transaction=True) as p:        # MULTI ... EXEC
                p.incrby(key, n)
                p.expire(key, WINDOW_S + 5)
                count, _ = await p.execute()
        except Exception as e:                                             # noqa: BLE001
            log.warning("rate limit: Redis failed: %s: %s", type(e).__name__, e)
            raise LimitsUnavailable(str(e)) from e
        if count > self.per_minute:
            raise LimitExceeded("rate_limited", f"more than {self.per_minute} requests per minute for this API key", reset)
        return RateInfo(self.per_minute, max(0, self.per_minute - count), reset)

    async def reserve(self, client_id: str, n: int = 1) -> Reservation:
        """Reserve the most n requests may cost from today's budget -> the reservation, or LimitExceeded."""
        self._need_redis()
        amount = self.reserve_usd * n
        day, to_midnight = self._day()
        key = f"budget:{client_id}:{day}"
        try:
            async with self.redis.pipeline(transaction=True) as p:
                p.incrbyfloat(key, amount)
                p.expire(key, 2 * DAY_S)                                   # yesterday's counter goes by itself
                spent, _ = await p.execute()
            spent = float(spent)
            if spent > self.daily_usd + 1e-12:
                await self.redis.incrbyfloat(key, -amount)      # give the reservation back
                raise LimitExceeded("budget_exceeded",
                                    f"the daily budget of ${self.daily_usd:.2f} for this API key is used up "
                                    f"(${spent - amount:.4f} spent, this request may cost up to ${amount:.2f})",
                                    to_midnight)
        except LimitExceeded:
            raise
        except Exception as e:                                             # noqa: BLE001
            log.warning("budget: Redis failed: %s: %s", type(e).__name__, e)
            raise LimitsUnavailable(str(e)) from e
        return Reservation(key, amount, spent)

    async def settle(self, r: Reservation, cost_usd: float) -> None:
        """Replace the reservation with the real cost. A failure here is logged: the reservation (more than the real cost)
        then stays, which errs on the safe side."""
        try:
            await self.redis.incrbyfloat(r.key, float(cost_usd) - r.amount)
        except Exception as e:                                             # noqa: BLE001
            log.warning("budget: could not settle %s: %s: %s", r.key, type(e).__name__, e)

    async def spent_today(self, client_id: str) -> float:
        self._need_redis()
        day, _ = self._day()
        return float(await self.redis.get(f"budget:{client_id}:{day}") or 0.0)
