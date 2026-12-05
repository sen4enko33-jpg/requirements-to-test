"""Checks of the HTTP API (task 4, step 1.2) with no network, no key and no search models:  python tests/test_api.py

The model is replaced through app.dependency_overrides[get_model]; the lifespan builds a light Runtime with a small fake
corpus instead of the real one (Chroma, the reranker, the MCP server)."""
import asyncio
import json
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import httpx
from fastapi.testclient import TestClient

from api import app as app_module
from api.app import create_app, get_model, get_runtime
from api.runtime import Runtime, build_runtime, load_config
from api.settings import Settings, parse_api_keys

from agent.limits import Limits
from agent.llm import ChatResult, ToolCall
from agent.trace import Trace
from tools.corpus import Corpus

FAILED = []


def check(name, cond):
    print(("ok   " if cond else "FAIL ") + name)
    if not cond:
        FAILED.append(name)


KEY, KEY2 = "k" * 32, "z" * 32
HEAD = {"X-API-Key": KEY}

CHUNKS = [{"chunk_id": "remote_work_policy#0001", "doc_id": "remote_work_policy", "title": "Remote Work Policy",
           "section": "Eligibility", "date": "2026-01-01", "year": 2026, "version": "2.0",
           "text": "Employees may work remotely up to 3 days per week.", "prev_id": None, "next_id": None}]
DOCS = [{"doc_id": "remote_work_policy", "title": "Remote Work Policy", "year": 2026, "date": "2026-01-01"}]


class FakeRetriever:
    def search(self, query, k, mode, filters):
        return [{**CHUNKS[0], "score": 5.0}]


class Scripted:
    """A model of the test: answers from a script and records what it was sent."""
    name = "scripted/model"

    def __init__(self, *results):
        self.results, self.calls = list(results), []

    def chat(self, messages, tools, timeout_s=None):
        self.calls.append(messages)
        return self.results[min(len(self.calls) - 1, len(self.results) - 1)]


def light_build(trace_dir):
    async def build(settings: Settings) -> Runtime:
        cfg = load_config()
        corpus = Corpus(chunks=CHUNKS, documents=DOCS, retriever=FakeRetriever())
        return Runtime(cfg, corpus, "system prompt", Limits(max_steps=5, request_timeout_s=30, tool_timeout_s=5),
                       Path(trace_dir), model=None, tms=None, mcp=None)
    return build


def client_with(model, trace_dir, **kw):
    app = create_app(Settings(api_keys={KEY: "qa-team", KEY2: "ci"}), build=light_build(trace_dir))
    app.dependency_overrides[get_model] = lambda: model
    return app, TestClient(app, **kw)


tmp = tempfile.mkdtemp()

# --- the module imports without any environment and has the app for uvicorn
check("api.app:app exists without settings (they are read in the lifespan)", app_module.app is not None)

# --- settings
check("API_KEYS: pairs are parsed to key -> client_id", parse_api_keys(f"a:{KEY}, b:{KEY2}") == {KEY: "a", KEY2: "b"})
for bad in ["noid", f":{KEY}", "a:short", f"a:{KEY},b:{KEY}", "a:change-me-to-a-random-key-0123"]:
    try:
        parse_api_keys(bad)
        check(f"API_KEYS: {bad[:20]!r} is rejected", False)
    except ValueError:
        check(f"API_KEYS: {bad[:20]!r} is rejected", True)

# --- health and auth
model = Scripted(ChatResult("Hello."))
app, c = client_with(model, tmp)
with c:
    r = c.get("/health")
    check("health: 200 without a key", r.status_code == 200 and r.json()["status"] == "ok")
    r = c.post("/v1/ask", json={"question": "How many days?"})
    check("no key: 401 with WWW-Authenticate", r.status_code == 401 and r.json()["error"] == "unauthorized"
          and r.headers.get("www-authenticate") == "ApiKey")
    r = c.post("/v1/ask", json={"question": "How many days?"}, headers={"X-API-Key": "w" * 32})
    check("unknown key: 401", r.status_code == 401 and r.json()["detail"] == "unknown API key")
    check("auth: the model was not called for a refused request", model.calls == [])

    # --- 422, never 500, for requests that do not match the schema
    bad_requests = {
        "no question": {"json": {}},
        "question null": {"json": {"question": None}},
        "question is a number": {"json": {"question": 42}},
        "blank question": {"json": {"question": "    "}},
        "too long": {"json": {"question": "x" * 2001}},
        "unknown field": {"json": {"question": "How many days?", "questoin": "x"}},
        "body is a list": {"json": ["How many days?"]},
        "body is not JSON": {"content": b"question=How many days", "headers": {"Content-Type": "application/json"}},
        "no body": {},
    }
    for name, kw in bad_requests.items():
        headers = {**HEAD, **kw.pop("headers", {})}
        r = c.post("/v1/ask", headers=headers, **kw)
        check(f"422: {name}", r.status_code == 422 and r.json()["error"] == "validation_error" and r.json()["detail"])
    r = c.post("/v1/ask", headers=HEAD, json={"question": "  ", "x": 1})
    check("422 names the fields", {tuple(e["loc"]) for e in r.json()["detail"]} >= {("body", "question"), ("body", "x")})
    check("422: the model was not called", model.calls == [])

# --- a question: search, then the answer, with usage, the tools and the trace
model = Scripted(ChatResult(None, [ToolCall("c0", "search_corpus", '{"query": "remote days per week"}')], tokens_in=200,
                            tokens_out=10, cost_usd=0.0002),
                 ChatResult("Up to 3 days per week [remote_work_policy#0001].", tokens_in=400, tokens_out=20, cost_usd=0.0003))
app, c = client_with(model, tmp)
with c:
    r = c.post("/v1/ask", headers={"X-API-Key": KEY2}, json={"question": "  How many days a week can I work remotely?  "})
    body = r.json()
check("ask: 200 with the answer of the model", r.status_code == 200 and body["answer"].startswith("Up to 3 days"))
check("ask: complete, answered, the tool calls", body["complete"] and body["stop_reason"] == "answered"
      and body["tool_calls"] == [{"name": "search_corpus", "ok": True, "error_kind": None}])
check("ask: usage of the request", body["usage"]["steps"] == 2 and body["usage"]["tokens_in"] == 600
      and abs(body["usage"]["cost_usd"] - 0.0005) < 1e-9)
check("ask: the model and the prompt version", body["model"] == "scripted/model" and body["prompt_version"] == load_config()["system_prompt"])
check("ask: the question reaches the model stripped",
      [m["content"] for m in model.calls[0] if m["role"] == "user"] == ["How many days a week can I work remotely?"])
events = Trace.read(Path(tmp) / f"{body['run_id']}.jsonl")
check("ask: the trace names the client of the key", [e for e in events if e["event"] == "api"][0]["client_id"] == "ci")
check("ask: the trace ends with the stop event", events[-1]["event"] == "stop" and events[-1]["stop_reason"] == "answered")

# --- a change is declined through the API (no person to confirm: step 3)
model = Scripted(ChatResult(None, [ToolCall("c0", "search_corpus", '{"query": "remote days"}')]),
                 ChatResult(None, [ToolCall("c1", "create_test_ticket", json.dumps({
                     "requirement_ref": "remote_work_policy#0001", "title": "Remote days limit",
                     "steps": ["Request 4 remote days"], "expected": "The request is rejected"}))]),
                 ChatResult("Nothing was created."))
app, c = client_with(model, tmp)
with c:
    body = c.post("/v1/ask", headers=HEAD, json={"question": "Create a test case for the remote days limit"}).json()
check("side effect: declined by default, nothing ran", body["tool_calls"][-1] == {
    "name": "create_test_ticket", "ok": False, "error_kind": "not_confirmed"} and "Changes made" not in body["answer"])

# --- an error inside the agent: 500 with no details for the client
class Broken:
    name = "broken"

    def chat(self, messages, tools, timeout_s=None):
        raise ValueError("secret internal detail")

app, c = client_with(Broken(), tmp, raise_server_exceptions=False)
with c:
    r = c.post("/v1/ask", headers=HEAD, json={"question": "How many days?"})
check("crash: 500 internal_error without the exception text", r.status_code == 500
      and r.json()["error"] == "internal_error" and "secret" not in r.text)

# --- lifespan: no keys, no start; the real build refuses to start without a model key
try:
    with TestClient(create_app(Settings(api_keys={}), build=light_build(tmp))):
        pass
    check("lifespan: no API_KEYS -> the server does not start", False)
except RuntimeError as e:
    check("lifespan: no API_KEYS -> the server does not start", "API_KEYS" in str(e))
try:
    asyncio.run(build_runtime(Settings(api_keys={KEY: "a"}, model_key="")))
    check("build_runtime: no model key -> error before loading anything", False)
except RuntimeError as e:
    check("build_runtime: no model key -> error before loading anything", "OPENROUTER_API_KEY" in str(e))


# --- concurrency through HTTP: two requests whose model waits 0.5 s finish together
class SlowModel:
    name = "slow"

    async def chat(self, messages, tools, timeout_s=None):
        await asyncio.sleep(0.5)
        return ChatResult("done")


async def two_at_once():
    app = create_app(Settings(api_keys={KEY: "a"}), build=light_build(tmp))
    app.dependency_overrides[get_model] = lambda: SlowModel()
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://api") as ac:
            t0 = time.perf_counter()
            rs = await asyncio.gather(*[ac.post("/v1/ask", headers=HEAD, json={"question": f"question {i}"}) for i in range(2)])
            return rs, time.perf_counter() - t0

rs, took = asyncio.run(two_at_once())
check(f"concurrency: two requests of 0.5 s answer together ({took:.2f} s < 0.9 s)",
      took < 0.9 and all(r.status_code == 200 and r.json()["answer"] == "done" for r in rs))

check("get_runtime is a dependency the tests can override", callable(get_runtime))
print(f"\n{'FAILED: ' + str(len(FAILED)) if FAILED else 'all checks passed'}")
sys.exit(1 if FAILED else 0)
