"""Checks of background jobs (task 4, step 1.6): 202 + job id, the state in Redis, owner-only access, limits counted per
question, a failed question, a cancelled job, a restart. fakeredis, a scripted model: no network, no key.
python tests/test_jobs.py"""
import asyncio
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import fakeredis

from fakes import HEAD, KEY2, client_with
from api.jobs import JobStore, run_job
from api.limits import Limiter
from api.schemas import AskResponse, Usage

from agent.llm import ChatResult

FAILED = []


def check(name, cond):
    print(("ok   " if cond else "FAIL ") + name)
    if not cond:
        FAILED.append(name)


class Model:
    """Answers each question with a known cost; a question with "boom" in it crashes the model."""
    name = "m"

    def __init__(self, cost=0.001):
        self.cost, self.calls = cost, 0

    def chat(self, messages, tools, timeout_s=None):
        self.calls += 1
        q = [m for m in messages if m["role"] == "user"][-1]["content"]
        if "boom" in q:
            raise ValueError("secret internal detail")
        return ChatResult(f"answer to: {q}", tokens_in=100, tokens_out=10, cost_usd=self.cost)


NOON = datetime(2026, 12, 8, 12, 0, 10, tzinfo=timezone.utc).timestamp()
DAY = "2026-12-08"
tmp = tempfile.mkdtemp()
QS = ["How many days a week can I work remotely?", "Who approves remote work?", "What equipment is provided?"]


def limiter(server, per_minute=100, daily=1.0, reserve=0.02):
    return lambda: Limiter(fakeredis.FakeAsyncRedis(server=server), per_minute, daily, reserve, lambda: NOON)


# --- the happy path: 202 at once, the answers later
server, m = fakeredis.FakeServer(), Model(cost=0.001)
sync = fakeredis.FakeRedis(server=server)
app, c = client_with(m, tmp, limiter=limiter(server))
with c:
    r = c.post("/v1/jobs", headers=HEAD, json={"questions": QS})
    body = r.json()
    job_id = body["job_id"]
    check("POST /v1/jobs -> 202 with the job id, queued, and where to look",
          r.status_code == 202 and body["status"] == "queued" and body["status_url"] == f"/v1/jobs/{job_id}"
          and r.headers["Location"] == f"/v1/jobs/{job_id}" and len(job_id) == 32)
    s = c.get(f"/v1/jobs/{job_id}", headers=HEAD)
    st = s.json()
    check("GET -> done, 3 of 3, no failures", s.status_code == 200 and st["status"] == "done"
          and (st["total"], st["done"], st["failed"]) == (3, 3, 0))
    check("every item has its answer (AskResponse), in the order of the questions",
          [i["status"] for i in st["items"]] == ["ok"] * 3
          and [i["response"]["answer"] for i in st["items"]] == [f"answer to: {q}" for q in QS]
          and all(i["response"]["run_id"] for i in st["items"]))
    check("the cost of the job is the sum of its answers", abs(st["cost_usd"] - 0.003) < 1e-9)
    check("timestamps: created, started, finished", all(st[k] for k in ("created_at", "started_at", "finished_at")))
    check("the owner's key is not in the status", "client_id" not in st)
    check("a job of 3 questions counts 3 requests against the rate",
          sync.get(f"rl:qa-team:{int(NOON // 60)}") == b"3" and r.headers["X-RateLimit-Remaining"] == "97")
    check("the budget: the reservation of 3 is replaced by the real cost",
          abs(float(sync.get(f"budget:qa-team:{DAY}")) - 0.003) < 1e-9)
    check("the job is kept in Redis with a TTL of 7 days", 6 * 86400 < sync.ttl(f"job:{job_id}") <= 7 * 86400)

    # --- who can see it
    other = c.get(f"/v1/jobs/{job_id}", headers={"X-API-Key": KEY2})
    unknown = c.get(f"/v1/jobs/{'0' * 32}", headers=HEAD)
    check("another API key gets 404, the same as an unknown id",
          other.status_code == 404 and other.json()["error"] == "not_found" and other.json() == unknown.json())
    check("no key -> 401", c.get(f"/v1/jobs/{job_id}").status_code == 401)
    check("a malformed id -> 422, not a Redis lookup", c.get("/v1/jobs/../../etc", headers=HEAD).status_code in (404, 422)
          and c.get("/v1/jobs/not-a-job-id", headers=HEAD).status_code == 422)
    rate_before = sync.get(f"rl:qa-team:{int(NOON // 60)}")
    c.get(f"/v1/jobs/{job_id}", headers=HEAD)
    check("reading the state is not counted against the rate (clients poll it)",
          sync.get(f"rl:qa-team:{int(NOON // 60)}") == rate_before)

    # --- validation
    bad = {"empty": {"questions": []}, "21": {"questions": ["Question number %d?" % i for i in range(21)]},
           "blank": {"questions": ["fine question", "   "]}, "not a list": {"questions": "one question"},
           "unknown field": {"questions": QS[:1], "priority": "high"}}
    codes = {k: c.post("/v1/jobs", headers=HEAD, json=v).status_code for k, v in bad.items()}
    check(f"422 for a bad body: {codes}", set(codes.values()) == {422})
    check("a refused body holds no money and makes no job", len(sync.keys("job:*")) == 1)

# --- one question fails: recorded, the job goes on
server, m = fakeredis.FakeServer(), Model()
app, c = client_with(m, tmp, limiter=limiter(server))
with c:
    job_id = c.post("/v1/jobs", headers=HEAD, json={"questions": [QS[0], "boom, please", QS[1]]}).json()["job_id"]
    st = c.get(f"/v1/jobs/{job_id}", headers=HEAD).json()
check("a failed question is an error item, the others are answered",
      st["status"] == "done" and [i["status"] for i in st["items"]] == ["ok", "error", "ok"] and st["failed"] == 1
      and st["done"] == 3)
check("the error item hides the internal detail", "secret" not in str(st) and st["items"][1]["response"] is None)

# --- limits: n questions need n requests and n reservations
server, m = fakeredis.FakeServer(), Model()
sync = fakeredis.FakeRedis(server=server)
app, c = client_with(m, tmp, limiter=limiter(server, per_minute=4))
with c:
    r = c.post("/v1/jobs", headers=HEAD, json={"questions": ["Question number %d?" % i for i in range(5)]})
check("5 questions over a rate of 4 per minute -> 429 rate_limited, nothing runs",
      r.status_code == 429 and r.json()["error"] == "rate_limited" and m.calls == 0 and sync.keys("job:*") == [])

server, m = fakeredis.FakeServer(), Model()
sync = fakeredis.FakeRedis(server=server)
app, c = client_with(m, tmp, limiter=limiter(server, daily=0.05, reserve=0.02))
with c:
    r = c.post("/v1/jobs", headers=HEAD, json={"questions": QS})
    calls, held = m.calls, sync.get(f"budget:qa-team:{DAY}")
    r2 = c.post("/v1/jobs", headers=HEAD, json={"questions": QS[:2]})
check("3 questions x $0.02 > $0.05 a day -> 429 budget_exceeded, nothing runs, nothing held",
      r.status_code == 429 and r.json()["error"] == "budget_exceeded" and calls == 0 and float(held or 0) == 0)
check("2 questions x $0.02 fit -> 202", r2.status_code == 202)

# --- no Redis: 503, never a job that nobody can read
app, c = client_with(Model(), tmp, limiter=lambda: Limiter(None))
with c:
    r = c.post("/v1/jobs", headers=HEAD, json={"questions": QS})
    g = c.get(f"/v1/jobs/{'0' * 32}", headers=HEAD)
check("no Redis: POST and GET -> 503 limits_unavailable", r.status_code == 503 and g.status_code == 503)


# --- a restart: jobs that were queued or running become interrupted, done jobs stay
async def leftovers(server):
    store = JobStore(fakeredis.FakeAsyncRedis(server=server))
    running = await store.create("qa-team", QS)
    running.update(status="running", done=1)
    running["items"][0].update(status="ok")
    await store.save(running)
    queued = await store.create("qa-team", QS[:1])
    done = await store.create("qa-team", QS[:1])
    done["status"] = "done"
    await store.save(done)
    return running["job_id"], queued["job_id"], done["job_id"]

server = fakeredis.FakeServer()
ids = asyncio.run(leftovers(server))
app, c = client_with(Model(), tmp, limiter=limiter(server))
with c:                                         # the start of the server
    sts = [c.get(f"/v1/jobs/{i}", headers=HEAD).json() for i in ids]
check("restart: running and queued jobs -> interrupted, with the reason",
      [s["status"] for s in sts] == ["interrupted", "interrupted", "done"] and "restarted" in sts[0]["error"]
      and sts[0]["finished_at"])
check("restart: the answers given before the stop are kept", sts[0]["done"] == 1 and sts[0]["items"][0]["status"] == "ok")


# --- cancelled while running (graceful stop cut by the timeout): interrupted at once, the reservation is not settled
async def cancelled():
    store = JobStore(fakeredis.FakeAsyncRedis())
    job = await store.create("qa-team", QS)
    settled = []

    async def ask(q):
        if q == QS[1]:
            await asyncio.sleep(10)
        return AskResponse(answer="a", complete=True, stop_reason="answered", tool_calls=[], run_id="r",
                           prompt_version="v", model="m",
                           usage=Usage(steps=1, tool_calls=0, tokens_in=1, tokens_out=1, cost_usd=0.001, elapsed_s=0))

    async def settle(cost):
        settled.append(cost)

    task = asyncio.create_task(run_job(store, job, ask, settle))
    await asyncio.sleep(0.05)
    task.cancel()
    try:
        await task
        raised = False
    except asyncio.CancelledError:
        raised = True
    return raised, await store.get(job["job_id"]), settled

raised, saved, settled = asyncio.run(cancelled())
check("cancelled: the cancel goes on (the task really stops)", raised)
check("cancelled: saved as interrupted with the first answer kept",
      saved["status"] == "interrupted" and saved["done"] == 1 and saved["items"][0]["status"] == "ok"
      and saved["items"][1]["status"] == "pending")
check("cancelled: the reservation is not settled (the real cost is not known)", settled == [])

print(f"\n{'FAILED: ' + str(len(FAILED)) if FAILED else 'all checks passed'}")
sys.exit(1 if FAILED else 0)
