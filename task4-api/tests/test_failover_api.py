"""Checks of the failover through the API (task 4, step 5.1): the main model is down -> the fallback answers and the
response says so; every model is down -> 503 model_unavailable with Retry-After, never a 500 and never a 200 with no
answer; a cached question is still answered. fakeredis, scripted models; no network, no key.
python tests/test_failover_api.py"""
import json
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import fakeredis

from fakes import HEAD, client_with, fake_redis
from api import metrics
from api.app import get_model

from agent.failover import FailoverChat
from agent.llm import ChatResult, ToolCall
from tools.tms import Tms

FAILED = []
MAIN, FALL = "openai/main", "google/fallback"


def check(name, cond):
    print(("ok   " if cond else "FAIL ") + name)
    if not cond:
        FAILED.append(name)


class Down:
    """A model whose provider answers 503 to every attempt (as OpenAIChat returns it after its retries)."""

    def __init__(self, name):
        self.name, self.calls = name, 0

    async def chat(self, messages, tools, timeout_s=None):
        self.calls += 1
        return ChatResult(None, error="InternalServerError: 503", attempts=3, attempt_errors=["http_503"] * 3)


class Up:
    """search -> an answer with a citation."""

    def __init__(self, name):
        self.name, self.calls = name, 0

    async def chat(self, messages, tools, timeout_s=None):
        self.calls += 1
        if messages[-1]["role"] == "user":
            return ChatResult(None, tool_calls=[ToolCall("s", "search_corpus", '{"query": "remote days"}')],
                              tokens_in=100, tokens_out=10, cost_usd=0.0001)
        return ChatResult(f"Up to 3 days [remote_work_policy#0001] ({self.name}).", tokens_in=150, tokens_out=12,
                          cost_usd=0.0002)


def v(name, **labels):
    return metrics.REGISTRY.get_sample_value(name, labels) or 0.0


Q = "How many remote days are allowed?"
tmp = tempfile.mkdtemp()
server = fakeredis.FakeServer()

# --- the main model is down: the fallback answers
fb0 = v("agent_model_fallbacks_total", model=FALL, outcome="ok")
main, fall = Down(MAIN), Up(FALL)
app, c = client_with(FailoverChat([main, fall]), tmp, redis=fake_redis(server))
with c:
    r = c.post("/v1/ask", headers=HEAD, json={"question": Q})
    y = r.json()
    check("main down -> 200, answered by the fallback", r.status_code == 200 and y["stop_reason"] == "answered"
          and "google/fallback" in y["answer"])
    check("the response names the model that answered and the one that failed", y["model"] == FALL
          and y["failed_over"] == [MAIN])
    trace = [json.loads(l) for l in (Path(tmp) / f"{y['run_id']}.jsonl").read_text().splitlines()]
    models = [e for e in trace if e["event"] == "model"]
    check("the trace: every model call says its model and the failed one",
          all(e["model"] == FALL and e["failed_over"] == [MAIN] for e in models) and len(models) == 2)
    cache = [e for e in trace if e["event"] == "cache"][0]
    check("an answer of the fallback is not cached under the key of the main model",
          cache["stored"] is False and "fallback" in cache["reason"])
    check("metric: agent_model_fallbacks_total by the model that answered",
          v("agent_model_fallbacks_total", model=FALL, outcome="ok") == fb0 + 2)
    check("metric: the 503s of the main model are provider errors (the alert sees them)",
          v("agent_provider_errors_total", kind="http_503") >= 6)

# --- every model is down: 503 with Retry-After
app, c = client_with(FailoverChat([Down(MAIN), Down(FALL)]), tmp, redis=fake_redis(server))
with c:
    s0 = v("agent_http_requests_total", route="/v1/ask", method="POST", status="503")
    r = c.post("/v1/ask", headers=HEAD, json={"question": "What about holidays?"})
    y = r.json()
    check("all down -> 503 model_unavailable, not 500 and not 200", r.status_code == 503
          and y["error"] == "model_unavailable")
    check("all down -> Retry-After and retry_after_s", r.headers.get("retry-after") == "30" and y["retry_after_s"] == 30)
    check("all down -> run_id of the trace, the same as X-Trace-Id", y["run_id"] == r.headers.get("x-trace-id")
          and (Path(tmp) / f"{y['run_id']}.jsonl").exists())
    check("all down -> nothing about the provider leaks (no exception text)", "InternalServerError" not in r.text)
    check("metric: the 503 is counted on its route",
          v("agent_http_requests_total", route="/v1/ask", method="POST", status="503") == s0 + 1)

# --- the honest degradation: a question answered before is still answered from the cache
good = Up(MAIN)
app, c = client_with(good, tmp, redis=fake_redis(server))
with c:
    first = c.post("/v1/ask", headers=HEAD, json={"question": "How long is the notice period?"}).json()
    dead = FailoverChat([Down(MAIN), Down(FALL)])
    dead.name = good.name                                      # the same config: the same cache key
    app.dependency_overrides[get_model] = lambda: dead
    r = c.post("/v1/ask", headers=HEAD, json={"question": "How long is the notice period?"})
    check("all down, the question is in the cache -> 200 from the cache", r.status_code == 200 and r.json()["cached"]
          and r.json()["answer"] == first["answer"])
    check("all down, a new question -> 503", c.post("/v1/ask", headers=HEAD, json={"question": "Parking rules?"})
          .status_code == 503)

# --- the stream and the jobs keep their format: the failure is in the answer, not in the status
app, c = client_with(FailoverChat([Down(MAIN), Down(FALL)]), tmp, redis=fake_redis(server))
with c:
    with c.stream("POST", "/v1/ask/stream", headers=HEAD, json={"question": "Dress code?"}) as s:
        body = "".join(s.iter_text())
    done = [json.loads(l[6:]) for l in body.splitlines() if l.startswith("data: ") and '"stop_reason"' in l]
    check("stream: 200 already sent, the done event says model_error", s.status_code == 200 and done
          and done[-1]["stop_reason"] == "model_error")

# --- the model fails after it proposed a change: 200 with the pending change, not a 503 that would hide it


class ProposesThenDown:
    name = MAIN

    async def chat(self, messages, tools, timeout_s=None):
        if messages[-1]["role"] == "user":
            return ChatResult(None, tool_calls=[ToolCall("s", "search_corpus", '{"query": "remote days"}')])
        if not any(m.get("tool_calls") and m["tool_calls"][0]["function"]["name"] == "create_test_ticket"
                   for m in messages if m["role"] == "assistant"):
            return ChatResult(None, tool_calls=[ToolCall("c", "create_test_ticket", json.dumps(
                {"requirement_ref": "remote_work_policy#0001", "title": "Remote days limit",
                 "steps": ["Book 4 remote days"], "expected": "The 4th day is refused."}))])
        return ChatResult(None, error="InternalServerError: 503", attempt_errors=["http_503"])


app, c = client_with(FailoverChat([ProposesThenDown(), Down(FALL)]), tmp, redis=fake_redis(server), changes_ttl=900,
                     tms=Tms(Path(tmp) / "tms.db"))
with c:
    r = c.post("/v1/ask", headers=HEAD, json={"question": "Create a test case for remote days"})
    y = r.json()
    check("a change was proposed, then no model answered -> 200 with the pending change",
          r.status_code == 200 and y["stop_reason"] == "model_error" and len(y["pending_changes"]) == 1)

print(f"\n{'FAILED: ' + str(len(FAILED)) if FAILED else 'all checks passed'}")
sys.exit(1 if FAILED else 0)
