"""Checks of the failover between models (task 4, step 5.1), with no network and no key:
python tests/test_failover.py

The model API is an httpx.MockTransport inside a real AsyncOpenAI client that answers by the model of the request, so
the provider's 503 / 429 / 400, the retries of the main model and the switch to the fallback are the real code path."""
import asyncio
import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import httpx
import yaml
from openai import AsyncOpenAI

from agent import failover
from agent.failover import FailoverChat, Faults, parse, switchable
from agent.limits import Limits
from agent.llm import ChatResult, OpenAIChat, make_model
from agent.loop import arun_agent
from agent.trace import Trace
from tools.echo import ECHO
from tools.registry import ToolRegistry

FAILED = []
MAIN, FALL = "openai/main", "google/fallback"


def check(name, cond):
    print(("ok   " if cond else "FAIL ") + name)
    if not cond:
        FAILED.append(name)


def completion(content, model):
    return {"id": "x", "object": "chat.completion", "created": 0, "model": model,
            "choices": [{"index": 0, "message": {"role": "assistant", "content": content}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 100, "completion_tokens": 5, "total_tokens": 105, "cost": 0.0001}}


class Provider:
    """One endpoint for every model: `status` maps a model to the HTTP status it answers with (200 = an answer)."""

    def __init__(self, **status):
        self.status, self.calls = status, []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        model = json.loads(request.content)["model"]
        self.calls.append(model)
        code = self.status.get(model, 200)
        if code != 200:
            return httpx.Response(code, json={"error": {"message": f"HTTP {code}"}})
        return httpx.Response(200, json=completion(f"answer of {model} [doc#0001]", model))


def client(api):
    return AsyncOpenAI(base_url="http://model.test/v1", api_key="test", max_retries=0,
                       http_client=httpx.AsyncClient(transport=httpx.MockTransport(api)))


def pair(api, faults=None, retries=2):
    spec = parse(faults)
    c = client(api)
    return FailoverChat([OpenAIChat(MAIN, "http://model.test/v1", "t", max_retries=retries, client=c,
                                    faults=Faults(spec, "primary") if spec else None),
                         OpenAIChat(FALL, "http://model.test/v1", "t", max_retries=retries, client=c,
                                    faults=Faults(spec, "fallback") if spec else None)])


def ask(model, timeout_s=30, on_delta=None):
    kw = {"on_delta": on_delta} if on_delta else {}
    return asyncio.run(model.chat([{"role": "user", "content": "q"}], [], timeout_s=timeout_s, **kw))


# --- the provider fails: the fallback answers
for code in (503, 502, 500, 429):
    api = Provider(**{MAIN: code})
    r = ask(pair(api))
    check(f"{code} of the main model (after its retries) -> the fallback answers",
          r.error is None and r.model == FALL and r.failed_over == [MAIN] and r.content.startswith("answer of google")
          and api.calls == [MAIN, MAIN, FALL])
check("the call keeps all attempts and why they failed", r.attempts == 3 and r.attempt_errors == ["http_429", "http_429"])

api = Provider()
r = ask(pair(api))
check("the main model works -> it answers, no fallback, one request", r.model == MAIN and r.failed_over == []
      and api.calls == [MAIN])

# --- errors that another model would not fix: no switch
for code in (400, 401):
    api = Provider(**{MAIN: code})
    r = ask(pair(api))
    check(f"{code} (our request or our key) -> no fallback, the error stays", r.error and r.model == MAIN
          and api.calls == [MAIN])
check("a truncated answer does not switch", not switchable(ChatResult("x", error="truncated: max_tokens reached")))
check("an empty answer does not switch", not switchable(ChatResult(None, error="empty answer (finish_reason=stop)")))
check("an error in the body of a 200 (upstream failed) switches",
      switchable(ChatResult(None, error='provider error: {"code": 502}')))
check("a timeout and a connection error switch", switchable(ChatResult(None, error="x", attempt_errors=["timeout"]))
      and switchable(ChatResult(None, error="x", attempt_errors=["http_429", "connection"])))

# --- every model fails
api = Provider(**{MAIN: 503, FALL: 503})
r = ask(pair(api))
check("both fail -> the error of the last one, both tried", r.error and r.model == FALL and r.failed_over == [MAIN]
      and api.calls == [MAIN, MAIN, FALL, FALL])

# --- the time: the fallback gets what is left, and none when too little is left
class Slow:
    name = MAIN

    async def chat(self, messages, tools, timeout_s=None):
        await asyncio.sleep(0.3)
        return ChatResult(None, error="APITimeoutError", attempt_errors=["timeout"])


class Spy:
    name = FALL

    def __init__(self):
        self.timeout = None

    async def chat(self, messages, tools, timeout_s=None):
        self.timeout = timeout_s
        return ChatResult("ok")


spy = Spy()
r = ask(FailoverChat([Slow(), spy]), timeout_s=10)
check("the fallback gets the time left, not a new timeout", r.content == "ok" and spy.timeout is not None
      and 9.0 < spy.timeout < 9.8)
spy = Spy()
r = ask(FailoverChat([Slow(), spy]), timeout_s=failover.MIN_LEFT_S + 0.2)
check("too little time left -> no fallback, the error says so", spy.timeout is None and r.error
      and "no time left" in r.error)

# --- a stream that already sent text is not switched (the client would see the answer twice)
class HalfStream:
    name = MAIN

    async def chat(self, messages, tools, timeout_s=None, on_delta=None):
        await on_delta("Half an ans")
        return ChatResult("Half an ans", error="APIConnectionError after a part of the answer was sent",
                          attempt_errors=["connection"])


class StreamSpy(Spy):
    async def chat(self, messages, tools, timeout_s=None, on_delta=None):
        self.timeout = timeout_s or -1
        return ChatResult("ok")


got = []


async def collect(t):
    got.append(t)


spy = StreamSpy()
r = ask(FailoverChat([HalfStream(), spy]), on_delta=collect)
check("stream: a part was sent -> no fallback", spy.timeout is None and r.error and got == ["Half an ans"])


class NoText:
    name = MAIN

    async def chat(self, messages, tools, timeout_s=None, on_delta=None):
        return ChatResult(None, error="InternalServerError", attempt_errors=["http_503"])


spy = StreamSpy()
r = ask(FailoverChat([NoText(), spy]), on_delta=collect)
check("stream: nothing sent yet -> the fallback answers", r.content == "ok" and spy.timeout is not None)

# --- MODEL_FAULTS: fake failures, raised where the request would go (no request is sent)
check("parse: target, kind, count", [(f.target, f.kind, f.times) for f in parse("503, fallback:timeout*2,all:429")]
      == [("primary", "503", None), ("fallback", "timeout", 2), ("all", "429", None)])
try:
    parse("primary:418")
    check("parse: an unknown kind is refused", False)
except ValueError:
    check("parse: an unknown kind is refused", True)

api = Provider()
r = ask(pair(api, "primary:503"))
check("MODEL_FAULTS=primary:503 -> the main model never reaches the provider, the fallback answers",
      r.model == FALL and r.failed_over == [MAIN] and api.calls == [FALL] and r.attempt_errors == ["http_503", "http_503"])
api = Provider()
r = ask(pair(api, "primary:timeout"))
check("MODEL_FAULTS=primary:timeout -> the fallback answers", r.model == FALL and r.attempt_errors[0] == "timeout")
api = Provider()
r = ask(pair(api, "primary:429*1"))
check("MODEL_FAULTS=primary:429*1 -> the retry of the main model works, no fallback", r.model == MAIN
      and r.failed_over == [] and api.calls == [MAIN] and r.attempt_errors == ["http_429"])
api = Provider()
r = ask(pair(api, "all:503"))
check("MODEL_FAULTS=all:503 -> no model answers, nothing reaches the provider", r.error and api.calls == [])
api = Provider()
r = ask(pair(api, "primary:400"))
check("MODEL_FAULTS=primary:400 -> a request error does not switch", r.error and r.model == MAIN and api.calls == [])

# --- make_model: the config
cfg = yaml.safe_load((ROOT / "config.yaml").read_text(encoding="utf-8"))
m = make_model(cfg, "k")
check("config: the main model with a fallback of another vendor", isinstance(m, FailoverChat)
      and m.name == cfg["model"]["model"] and len(m.models) == 2
      and m.models[1].name.split("/")[0] != m.models[0].name.split("/")[0])
check("config: the fallback keeps the settings of the main model, its own price",
      m.models[1].timeout_s == m.models[0].timeout_s and m.models[1].extra_body == m.models[0].extra_body
      and m.models[1].price != m.models[0].price)
check("evaluations: failover=False -> the main model only", isinstance(make_model(cfg, "k", failover=False), OpenAIChat))
check("no fallbacks in the config -> the main model only",
      isinstance(make_model({"model": {k: v for k, v in cfg["model"].items() if k != "fallbacks"}}, "k"), OpenAIChat))
m = make_model(cfg, "k", faults="primary:503")
check("make_model: the faults go to their model", m.models[0].faults is not None and m.models[1].faults is not None
      and m.models[0].faults.role == "primary" and m.models[1].faults.role == "fallback")

# --- the agent: the trace says which model answered and which failed
LIM = Limits(max_steps=3, max_tokens_total=100000, max_cost_usd=1.0, request_timeout_s=60, tool_timeout_s=5)
api = Provider(**{MAIN: 503})
t = Trace(None)
res = asyncio.run(arun_agent("question?", pair(api), ToolRegistry([ECHO]), LIM, "sys", t))
ev = t.of("model")[0]
check("agent: answered by the fallback, the trace says so", res.stop_reason == "answered" and ev["model"] == FALL
      and ev["failed_over"] == [MAIN] and ev["attempt_errors"] == ["http_503", "http_503"])
api = Provider(**{MAIN: 503, FALL: 503})
t = Trace(None)
res = asyncio.run(arun_agent("question?", pair(api), ToolRegistry([ECHO]), LIM, "sys", t))
check("agent: no model answers -> model_error, not an exception", res.stop_reason == "model_error" and not res.complete)

print(f"\n{'FAILED: ' + str(len(FAILED)) if FAILED else 'all checks passed'}")
sys.exit(1 if FAILED else 0)
