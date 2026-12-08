"""Checks of the limits of API keys (task 4, step 1.5): requests per minute and USD per day, in fakeredis with a fake
clock; no Redis server, no network, no key.  python tests/test_limits.py"""
import asyncio
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import fakeredis
import httpx

from fakes import HEAD, KEY, KEY2, client_with, fake_redis, light_build
from api.app import create_app, get_model
from api.limits import LimitExceeded, Limiter, LimitsUnavailable
from api.settings import Settings

from agent.llm import ChatResult

FAILED = []


def check(name, cond):
    print(("ok   " if cond else "FAIL ") + name)
    if not cond:
        FAILED.append(name)


class Clock:
    def __init__(self, t):
        self.t = t

    def __call__(self):
        return self.t


NOON = datetime(2026, 12, 8, 12, 0, 10, tzinfo=timezone.utc).timestamp()     # 10 s into a minute, 12 h to midnight


class Model:
    """Answers at once with a known cost; counts its calls."""
    name = "m"

    def __init__(self, cost=0.0003):
        self.cost, self.calls = cost, 0

    def chat(self, messages, tools, timeout_s=None):
        self.calls += 1
        return ChatResult("Up to 3 days per week.", tokens_in=100, tokens_out=10, cost_usd=self.cost)


def limiter(server, clock, per_minute=100, daily=1.0, reserve=0.02):
    return lambda: Limiter(fakeredis.FakeAsyncRedis(server=server), per_minute, daily, reserve, clock)


tmp = tempfile.mkdtemp()
ASK = {"question": "How many days a week can I work remotely?"}
day = "2026-12-08"

# --- requests per minute
server, clock, m = fakeredis.FakeServer(), Clock(NOON), Model()
app, c = client_with(m, tmp, limiter=limiter(server, clock, per_minute=3))
with c:
    rs = [c.post("/v1/ask", headers=HEAD, json=ASK) for _ in range(4)]
    other = c.post("/v1/ask", headers={"X-API-Key": KEY2}, json=ASK)
    calls_in_minute = m.calls
    clock.t += 60
    later = c.post("/v1/ask", headers=HEAD, json=ASK)
check("rate: 3 requests pass, with the remaining count in the headers",
      [r.status_code for r in rs[:3]] == [200] * 3 and [r.headers["X-RateLimit-Remaining"] for r in rs[:3]] == ["2", "1", "0"])
r4 = rs[3]
check("rate: the 4th in the same minute -> 429 rate_limited", r4.status_code == 429 and r4.json()["error"] == "rate_limited")
check("rate: Retry-After = seconds to the next minute (50)", r4.headers["Retry-After"] == "50" and r4.json()["retry_after_s"] == 50)
check("rate: the refused request did not reach the model", calls_in_minute == 4)   # 3 of qa-team + 1 of ci
check("rate: another key has its own counter", other.status_code == 200)
check("rate: the next minute is allowed again", later.status_code == 200)
sync = fakeredis.FakeRedis(server=server)
window = int(NOON // 60)
check("rate: the counter has a TTL (it can never block a key forever)", 0 < sync.ttl(f"rl:qa-team:{window}") <= 65)


# --- INCRBY and EXPIRE in one MULTI/EXEC transaction
class Spy:
    def __init__(self):
        self.pipelines = []

    def pipeline(self, transaction=True):
        spy = self

        class P:
            def __init__(self):
                self.cmds = []
                spy.pipelines.append((transaction, self.cmds))

            async def __aenter__(self):
                return self

            async def __aexit__(self, *a):
                return False

            def incrby(self, k, n):
                self.cmds.append(f"INCRBY {n}")

            def incrbyfloat(self, k, v):
                self.cmds.append("INCRBYFLOAT")

            def expire(self, k, s):
                self.cmds.append("EXPIRE")

            async def execute(self):
                return [1, True]
        return P()

spy = Spy()
asyncio.run(Limiter(spy).hit("a"))
asyncio.run(Limiter(spy).hit("a", 5))
check("rate: INCRBY and EXPIRE are sent in one transaction (a job of 5 questions counts 5)",
      spy.pipelines == [(True, ["INCRBY 1", "EXPIRE"]), (True, ["INCRBY 5", "EXPIRE"])])

# --- the daily budget
server, clock, m = fakeredis.FakeServer(), Clock(NOON), Model(cost=0.0003)
sync = fakeredis.FakeRedis(server=server)
app, c = client_with(m, tmp, limiter=limiter(server, clock, daily=0.05, reserve=0.02))
with c:
    r = c.post("/v1/ask", headers=HEAD, json=ASK)
    spent = float(sync.get(f"budget:qa-team:{day}"))
    check("budget: after a request the real cost is counted, not the reservation", abs(spent - 0.0003) < 1e-9)
    check("budget: what is left is in the headers", r.headers["X-Budget-Remaining-USD"] == "0.0497")
    check("budget: the day counter has a TTL", 0 < sync.ttl(f"budget:qa-team:{day}") <= 2 * 86400)
    sync.set(f"budget:qa-team:{day}", 0.04)
    calls = m.calls
    r = c.post("/v1/ask", headers=HEAD, json=ASK)
    check("budget: 0.04 spent + 0.02 a request may cost > 0.05 -> 429 budget_exceeded",
          r.status_code == 429 and r.json()["error"] == "budget_exceeded")
    check("budget: Retry-After = seconds to midnight UTC", r.headers["Retry-After"] == str(12 * 3600 - 10))
    check("budget: the refused request did not run and did not change the counter",
          m.calls == calls and abs(float(sync.get(f"budget:qa-team:{day}")) - 0.04) < 1e-9)
    clock.t += 12 * 3600
    check("budget: a new UTC day starts from zero", c.post("/v1/ask", headers=HEAD, json=ASK).status_code == 200)

# --- 422 and cache hits do not spend the budget; a crash keeps the reservation
server, clock = fakeredis.FakeServer(), Clock(NOON)
sync = fakeredis.FakeRedis(server=server)
cache_server = fakeredis.FakeServer()
m = Model(cost=0.001)
app, c = client_with(m, tmp, redis=fake_redis(cache_server), limiter=limiter(server, clock))
with c:
    bad = c.post("/v1/ask", headers=HEAD, json={"questoin": "x"})
    check("422: the bad body is counted by the rate limit, but holds no money",
          bad.status_code == 422 and sync.get(f"budget:qa-team:{day}") is None and sync.get(f"rl:qa-team:{int(NOON // 60)}") == b"1")
    c.post("/v1/ask", headers=HEAD, json=ASK)
    hit = c.post("/v1/ask", headers=HEAD, json=ASK)
    check("cache hit: counted as a request, costs nothing", hit.json()["cached"]
          and abs(float(sync.get(f"budget:qa-team:{day}")) - 0.001) < 1e-9)


class Broken:
    name = "broken"

    def chat(self, messages, tools, timeout_s=None):
        raise ValueError("boom")

server = fakeredis.FakeServer()
sync = fakeredis.FakeRedis(server=server)
app, c = client_with(Broken(), tmp, limiter=limiter(server, Clock(NOON)), raise_server_exceptions=False)
with c:
    r = c.post("/v1/ask", headers=HEAD, json=ASK)
check("crash: 500, and the reservation stays (the real cost is not known)", r.status_code == 500
      and abs(float(sync.get(f"budget:qa-team:{day}")) - 0.02) < 1e-9)


# --- twenty requests at once cannot share the same remaining money: the reservation is atomic
class Slow:
    name = "slow"

    async def chat(self, messages, tools, timeout_s=None):
        await asyncio.sleep(0.3)
        return ChatResult("ok", cost_usd=0.0)


async def at_once(n):
    server = fakeredis.FakeServer()
    app = create_app(Settings(api_keys={KEY: "qa-team"}),
                     build=light_build(tmp, limiter=limiter(server, Clock(NOON), daily=0.05, reserve=0.02)))
    app.dependency_overrides[get_model] = lambda: Slow()
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://api") as ac:
            rs = await asyncio.gather(*[ac.post("/v1/ask", headers=HEAD, json=ASK) for _ in range(n)])
    return sorted(r.status_code for r in rs)

codes = asyncio.run(at_once(20))
check(f"concurrency: budget for 2 reservations -> 2 run, 18 get 429 ({codes.count(200)} ran)",
      codes.count(200) == 2 and codes.count(429) == 18)

# --- Redis down: 503, never an unlimited request
m = Model()
app, c = client_with(m, tmp, limiter=lambda: Limiter(None))
with c:
    r = c.post("/v1/ask", headers=HEAD, json=ASK)
    h = c.get("/health").json()
check("no Redis: 503 limits_unavailable with Retry-After, the model is not called",
      r.status_code == 503 and r.json()["error"] == "limits_unavailable" and r.headers["Retry-After"] == "30" and m.calls == 0)
check("no Redis: /health says limits false", h["limits"] is False)


class DownRedis:
    def pipeline(self, transaction=True):
        raise ConnectionError("redis is down")

app, c = client_with(Model(), tmp, limiter=lambda: Limiter(DownRedis()))
with c:
    r = c.post("/v1/ask", headers=HEAD, json=ASK)
check("Redis fails during a request: 503, not 500", r.status_code == 503)

# --- unknown key: 401 before any counter
server = fakeredis.FakeServer()
app, c = client_with(Model(), tmp, limiter=limiter(server, Clock(NOON)))
with c:
    c.post("/v1/ask", headers={"X-API-Key": "w" * 32}, json=ASK)
check("401: an unknown key is not counted", fakeredis.FakeRedis(server=server).keys("*") == [])

# --- the stream: limits before the stream as JSON, the cost settled after done
server, clock = fakeredis.FakeServer(), Clock(NOON)
sync = fakeredis.FakeRedis(server=server)
app, c = client_with(Model(cost=0.0005), tmp, limiter=limiter(server, clock, per_minute=1, daily=1.0))
with c:
    with c.stream("POST", "/v1/ask/stream", headers=HEAD, json=ASK) as s:
        body = s.read().decode()
        rem = s.headers.get("X-RateLimit-Remaining")
    over = c.post("/v1/ask/stream", headers=HEAD, json=ASK)
check("stream: done, and the real cost settled", "event: done" in body
      and abs(float(sync.get(f"budget:qa-team:{day}")) - 0.0005) < 1e-9 and rem == "0")
check("stream: over the rate -> 429 JSON before any event", over.status_code == 429 and over.json()["error"] == "rate_limited"
      and over.headers["content-type"].startswith("application/json"))

# --- the limiter alone
async def alone():
    lim = Limiter(fakeredis.FakeAsyncRedis(), per_minute=1, daily_usd=0.01, reserve_usd=0.02)
    try:
        await lim.reserve("a")
        return False
    except LimitExceeded as e:
        return e.kind == "budget_exceeded" and await lim.spent_today("a") == 0.0

check("a reservation larger than the whole budget is refused and given back", asyncio.run(alone()))
try:
    asyncio.run(Limiter(None).hit("a"))
    check("Limiter(None) raises LimitsUnavailable", False)
except LimitsUnavailable:
    check("Limiter(None) raises LimitsUnavailable", True)

print(f"\n{'FAILED: ' + str(len(FAILED)) if FAILED else 'all checks passed'}")
sys.exit(1 if FAILED else 0)
