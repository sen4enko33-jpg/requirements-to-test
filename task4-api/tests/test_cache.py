"""Checks of the answer cache in Redis (task 4, step 1.4), with fakeredis: no Redis server, no network, no key.
python tests/test_cache.py"""
import asyncio
import json
import sys
import tempfile
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent))

import fakeredis

from fakes import HEAD, FakeRetriever, client_with, fake_redis, light_build
from api.cache import PREFIX, AnswerCache, cache_key, cacheable, may_use_cache, normalize
from api.settings import Settings

from agent.llm import ChatResult, ToolCall
from agent.trace import Trace
from tools.session import Session

FAILED = []


def check(name, cond):
    print(("ok   " if cond else "FAIL ") + name)
    if not cond:
        FAILED.append(name)


class Scripted:
    """Searches, then answers; counts its calls (a cache hit makes none)."""

    def __init__(self, name="scripted/model", text="Up to 3 days per week [remote_work_policy#0001]."):
        self.name, self.text, self.calls = name, text, 0

    def chat(self, messages, tools, timeout_s=None):
        self.calls += 1
        if messages[-1]["role"] == "user":
            return ChatResult(None, [ToolCall(f"c{self.calls}", "search_corpus", '{"query": "remote days"}')],
                              tokens_in=100, tokens_out=5, cost_usd=0.0001)
        return ChatResult(self.text, tokens_in=200, tokens_out=10, cost_usd=0.0002)


tmp = tempfile.mkdtemp()
Q = "How many days a week can I work remotely?"

# --- normalisation: same question, same text; other words, other text
same = ["How many days a week can I work remotely?", "  how many DAYS a week can i work remotely ", "How many days a week can I work remotely?!",
        "How many days a week\tcan I work remotely…"]
check("normalize: case, spaces, final punctuation do not matter", len({normalize(q) for q in same}) == 1)
check("normalize: different words stay different", normalize("How many days can I work remotely?") != normalize(Q))
check("normalize: Cyrillic is case-folded too", normalize("Скільки ДНІВ?") == normalize("скільки днів"))
check("normalize: full-width characters are the same as ASCII (NFKC)", normalize("ＴＣ-0001") == normalize("tc-0001"))

# --- the key holds every part the answer depends on
rt = asyncio.run(light_build(tmp)(Settings()))
tools = rt.tools(Session(request=Q))
base = rt.fingerprint(tools, Scripted())
k = cache_key(Q, base)
changed = {
    "model": {**base, "model": "other/model"},
    "temperature": {**base, "temperature": 0.7},
    "prompt version": {**base, "prompt_version": "v99"},
    "prompt text": rt.fingerprint(tools, Scripted()) | {"prompt": "x"},
    "corpus": {**base, "corpus": "0" * 64},
    "limits": {**base, "limits": {**base["limits"], "max_steps": 9}},
}
for what, fp in changed.items():
    check(f"key: another {what} -> another key", cache_key(Q, fp) != k)
rt2 = replace(rt, system_prompt="system prompt, edited without a new version")
check("key: an edited prompt text changes the fingerprint", rt2.fingerprint(tools, Scripted())["prompt"] != base["prompt"])
check("key: the tool schemas are in the key", base["tools"] and len(base["tools"]) == 64)
check("key: a normalised variant of the question -> the same key", cache_key(same[1], base) == k and k.startswith(PREFIX))

# --- what may be stored
def res(stop="answered", complete=True, calls=()):
    return SimpleNamespace(stop_reason=stop, complete=complete,
                           tool_calls=[{"name": n, "ok": ok, "error_kind": None if ok else "unavailable"} for n, ok in calls])

check("cacheable: an answer from the corpus", cacheable(res(calls=[("search_corpus", True), ("get_passage", True)]))[0])
check("cacheable: an answer with no tool (a greeting)", cacheable(res())[0])
for name, r in {"a partial answer (limit)": res("max_steps", False), "a model error": res("model_error", False),
                "a failed tool": res(calls=[("search_corpus", False)]),
                "the TMS (live data)": res(calls=[("list_test_cases", True)]),
                "a change (even declined)": res(calls=[("search_corpus", True), ("create_test_ticket", False)])}.items():
    check(f"not cacheable: {name}", not cacheable(r)[0])
check("a request for a test case never uses the cache", not may_use_cache("Create a test case for the remote days limit")
      and may_use_cache(Q))

# --- through the API: miss, then hit for a variant of the question
server = fakeredis.FakeServer()
m = Scripted()
app, c = client_with(m, tmp, redis=fake_redis(server))
with c:
    a = c.post("/v1/ask", headers=HEAD, json={"question": Q}).json()
    b = c.post("/v1/ask", headers=HEAD, json={"question": same[1]}).json()
check("miss: the agent ran (2 model calls), the answer is not marked cached", m.calls == 2 and a["cached"] is False)
check("hit: no model call, the same answer, cached, usage zero",
      m.calls == 2 and b["cached"] and b["answer"] == a["answer"] and b["usage"]["cost_usd"] == 0 and b["usage"]["steps"] == 0)
check("hit: its own run id, and the run id of the answer it reuses", b["run_id"] != a["run_id"] and b["cached_run_id"] == a["run_id"])
r = fakeredis.FakeRedis(server=server)
keys = r.keys(PREFIX + "*")
check("redis: one key, with a TTL", len(keys) == 1 and 0 < r.ttl(keys[0]) <= 600)
stored = json.loads(r.get(keys[0]))
check("redis: the stored value is the answer, without the cached marks", stored["answer"] == a["answer"] and "cached" not in stored)
tr_a, tr_b = Trace.read(Path(tmp) / f"{a['run_id']}.jsonl"), Trace.read(Path(tmp) / f"{b['run_id']}.jsonl")
check("trace: the miss says stored, the hit says hit",
      [e for e in tr_a if e["event"] == "cache"][0]["stored"] is True and [e for e in tr_b if e["event"] == "cache"][0]["hit"] is True)

# --- another model name: the old answer is not served
m2 = Scripted(name="other/model")
app, c = client_with(m2, tmp, redis=fake_redis(server))
with c:
    x = c.post("/v1/ask", headers=HEAD, json={"question": Q}).json()
check("another model: a miss, the agent runs", m2.calls == 2 and not x["cached"])

# --- not stored: a model error, a failed search, a change request
server = fakeredis.FakeServer()


class Failing:
    name = "failing"

    def __init__(self):
        self.calls = 0

    def chat(self, messages, tools, timeout_s=None):
        self.calls += 1
        return ChatResult(None, error="APIConnectionError: down")

f = Failing()
app, c = client_with(f, tmp, redis=fake_redis(server))
with c:
    for _ in range(2):
        r = c.post("/v1/ask", headers=HEAD, json={"question": Q})
        y = r.json()
# step 5.1: no model answered -> 503 model_unavailable (was a 200 with stop_reason model_error)
check("model error: not stored, the next request tries again", f.calls == 2 and r.status_code == 503
      and y["error"] == "model_unavailable"
      and fakeredis.FakeRedis(server=server).keys("*") == [])


class DownRetriever(FakeRetriever):
    def search(self, *a):
        raise RuntimeError("search is down")

m = Scripted(text="The search service is unavailable.")
app, c = client_with(m, tmp, redis=fake_redis(server), retriever=DownRetriever())
with c:
    for _ in range(2):
        z = c.post("/v1/ask", headers=HEAD, json={"question": Q}).json()
check("failed tool: the 'unavailable' answer is not stored", m.calls == 4 and not z["cached"]
      and fakeredis.FakeRedis(server=server).keys("*") == [])

m = Scripted()
app, c = client_with(m, tmp, redis=fake_redis(server))
with c:
    for _ in range(2):
        w = c.post("/v1/ask", headers=HEAD, json={"question": "Create a test case for the remote days limit"}).json()
check("change request: never read from or written to the cache", m.calls == 4 and not w["cached"]
      and fakeredis.FakeRedis(server=server).keys("*") == [])
tr = Trace.read(Path(tmp) / f"{w['run_id']}.jsonl")
check("change request: the trace says why", "asks for a change" in [e for e in tr if e["event"] == "cache"][0]["reason"])


# --- Redis down: the request is answered without the cache
class DownRedis:
    async def get(self, key):
        raise ConnectionError("redis is down")

    async def set(self, *a, **kw):
        raise ConnectionError("redis is down")

m = Scripted()
app, c = client_with(m, tmp, redis=lambda: DownRedis())
with c:
    codes = [c.post("/v1/ask", headers=HEAD, json={"question": Q}).status_code for _ in range(2)]
check("redis down: 200 both times, the agent answered (no cache)", codes == [200, 200] and m.calls == 4)

# --- the stream: a hit is start (cached) + done, with no step and no tokens
server = fakeredis.FakeServer()
m = Scripted()
app, c = client_with(m, tmp, redis=fake_redis(server))
with c:
    c.post("/v1/ask", headers=HEAD, json={"question": Q})
    with c.stream("POST", "/v1/ask/stream", headers=HEAD, json={"question": Q}) as s:
        text = s.read().decode()
events = [(b.split("\n")[0][7:], json.loads(b.split("\n")[1][6:])) for b in text.strip().split("\n\n")]
check("stream hit: start (cached) then done (cached), no model call",
      [k for k, _ in events] == ["start", "done"] and events[0][1]["cached"] and events[1][1]["cached"] and m.calls == 2)

# --- the health endpoint says whether the cache is on
app, c = client_with(Scripted(), tmp, redis=fake_redis(server))
with c:
    on = c.get("/health").json()["cache"]
app, c = client_with(Scripted(), tmp)
with c:
    off = c.get("/health").json()["cache"]
check("health: cache on / off", on is True and off is False)

# --- CACHE_TTL_S=0 turns the cache off (the benchmark measures the agent, not the cache)
check("ttl 0 -> no cache even with Redis", AnswerCache(fakeredis.FakeAsyncRedis(), 0).redis is None)
server, m = fakeredis.FakeServer(), Scripted()
app = None


def no_cache_build(trace_dir):
    inner = light_build(trace_dir, redis=fake_redis(server))

    async def build(settings):
        rt = await inner(settings)
        rt.cache = AnswerCache(rt.cache.redis, 0)
        return rt
    return build


from fastapi.testclient import TestClient  # noqa: E402
from api.app import create_app, get_model  # noqa: E402
app = create_app(Settings(api_keys={"k" * 32: "qa-team"}), build=no_cache_build(tmp))
app.dependency_overrides[get_model] = lambda: m
with TestClient(app) as c:
    rs = [c.post("/v1/ask", headers=HEAD, json={"question": Q}).json() for _ in range(2)]
    health = c.get("/health").json()
check("ttl 0: the same question twice -> the agent runs twice, nothing stored",
      [r["cached"] for r in rs] == [False, False] and m.calls == 4 and fakeredis.FakeRedis(server=server).keys("answer:*") == []
      and health["cache"] is False)

print(f"\n{'FAILED: ' + str(len(FAILED)) if FAILED else 'all checks passed'}")
sys.exit(1 if FAILED else 0)
