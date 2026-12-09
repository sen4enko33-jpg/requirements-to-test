"""Checks of the asynchronous model client and agent loop (task 4, step 1.1), with no network and no key:
python tests/test_async.py

The model API is replaced by an httpx.MockTransport inside a real AsyncOpenAI client, so the request the SDK builds and
the parsing of its answer are the real ones."""
import asyncio
import inspect
import json
import sys
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import httpx
from openai import AsyncOpenAI
from pydantic import BaseModel

from agent.confirm import Decision
from agent.limits import Limits
from agent.llm import ChatResult, OpenAIChat, ToolCall
from agent.loop import arun_agent, run_agent
from agent.trace import Trace
from tools.echo import ECHO
from tools.registry import Tool, ToolRegistry

FAILED = []


def check(name, cond):
    print(("ok   " if cond else "FAIL ") + name)
    if not cond:
        FAILED.append(name)


def completion(content=None, tool_calls=None, finish="stop", cost=0.0004):
    msg = {"role": "assistant", "content": content}
    if tool_calls:
        msg["tool_calls"] = [{"id": f"c{i}", "type": "function", "function": {"name": n, "arguments": a}}
                             for i, (n, a) in enumerate(tool_calls)]
    return {"id": "x", "object": "chat.completion", "created": 0, "model": "m",
            "choices": [{"index": 0, "message": msg, "finish_reason": "tool_calls" if tool_calls else finish}],
            "usage": {"prompt_tokens": 120, "completion_tokens": 8, "total_tokens": 128, "cost": cost}}


class FakeApi:
    """Answers the chat completions endpoint from a script; a status instead of a body answers with that error."""

    def __init__(self, *script):
        self.script, self.requests = list(script), []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(json.loads(request.content))
        item = self.script.pop(0) if len(self.script) > 1 else self.script[0]
        if isinstance(item, int):
            return httpx.Response(item, json={"error": {"message": f"HTTP {item}"}})
        return httpx.Response(200, json=item)


def model_with(api: FakeApi, max_retries=3) -> OpenAIChat:
    client = AsyncOpenAI(base_url="http://model.test/v1", api_key="test", max_retries=0,
                         http_client=httpx.AsyncClient(transport=httpx.MockTransport(api)))
    return OpenAIChat("test/model", "http://model.test/v1", "test", max_retries=max_retries, client=client)


LIM = Limits(max_steps=5, max_tokens_total=100000, max_cost_usd=1.0, request_timeout_s=100, tool_timeout_s=5)

# --- the client is asynchronous
check("OpenAIChat.chat is a coroutine function", inspect.iscoroutinefunction(OpenAIChat.chat))
check("arun_agent is a coroutine function", inspect.iscoroutinefunction(arun_agent))
src = (ROOT / "agent" / "llm.py").read_text(encoding="utf-8")
check("agent/llm.py does not use the synchronous OpenAI client or requests",
      "from openai import OpenAI" not in src and "OpenAI(" not in src.replace("AsyncOpenAI(", "") and "import requests" not in src)

# --- one call through the real SDK: the request carries the tools, the answer is parsed, the reported cost is used
api = FakeApi(completion(tool_calls=[("echo", '{"text": "ping"}')]))
m = model_with(api)
res = asyncio.run(m.chat([{"role": "user", "content": "q"}], [ECHO.schema()], timeout_s=10))
check("chat: the tool calls are parsed", [(c.name, c.arguments) for c in res.tool_calls] == [("echo", '{"text": "ping"}')])
check("chat: usage and the reported cost", res.tokens_in == 120 and res.tokens_out == 8 and res.cost_usd == 0.0004)
check("chat: no prompt cache reported -> tokens_cached 0", res.tokens_cached == 0)
cached = completion("fine")
cached["usage"]["prompt_tokens_details"] = {"cached_tokens": 96}
res = asyncio.run(model_with(FakeApi(cached)).chat([{"role": "user", "content": "q"}], [], timeout_s=10))
check("chat: the cached input tokens of the provider are read (prompt_tokens_details)", res.tokens_cached == 96)
check("chat: the request has the model, the messages and the tools",
      api.requests[0]["model"] == "test/model" and api.requests[0]["tools"][0]["function"]["name"] == "echo")

# --- retries of a 5xx are awaited, then the call succeeds
api = FakeApi(500, completion("fine"))
m = model_with(api, max_retries=2)
res = asyncio.run(m.chat([{"role": "user", "content": "q"}], [], timeout_s=10))
check("chat: a 500 is retried, then the answer is returned", res.content == "fine" and res.attempts == 2 and res.error is None)
api = FakeApi(503)
res = asyncio.run(model_with(api, max_retries=2).chat([{"role": "user", "content": "q"}], []))
check("chat: after the last retry the error is returned, not raised", res.error and "InternalServerError" in res.error
      and res.attempts == 2)

# --- the kind of every failed attempt is kept (task 4, step 4.1: the 429 of the provider in the trace and the metrics)
api = FakeApi(429, 503, completion("fine"))
res = asyncio.run(model_with(api, max_retries=3).chat([{"role": "user", "content": "q"}], [], timeout_s=10))
check("chat: the kinds of the retried errors (http_429, http_503), then the answer",
      res.content == "fine" and res.attempts == 3 and res.attempt_errors == ["http_429", "http_503"])
t = Trace()
run_agent("question?", model_with(FakeApi(429, completion("fine")), max_retries=2), ToolRegistry([ECHO]), LIM, "sys", t)
check("trace: the model event carries attempt_errors", t.of("model")[0]["attempt_errors"] == ["http_429"])
res = asyncio.run(model_with(FakeApi(429), max_retries=2).chat([{"role": "user", "content": "q"}], []))
check("chat: a call that failed on 429 every time lists every attempt", res.error and res.attempt_errors == ["http_429"] * 2)

# --- the whole agent loop on the async model
api = FakeApi(completion(tool_calls=[("echo", '{"text": "ping"}')]), completion("The tool said ping."))
r = run_agent("question?", model_with(api), ToolRegistry([ECHO]), LIM, "sys", Trace())
check("run_agent on the async model: tool call, then the answer",
      r.stop_reason == "answered" and r.answer == "The tool said ping." and [c["name"] for c in r.tool_calls] == ["echo"])
check("run_agent: the tool result went back to the model", api.requests[1]["messages"][-1]["role"] == "tool")

# --- a client made by the model belongs to its event loop: a new loop (asyncio.run) gets a new client
own = OpenAIChat("m", "http://model.test/v1", "test")


async def two_calls():
    return own.client() is own.client()

same = asyncio.run(two_calls())
asyncio.run(two_calls())
check("client: one client per event loop, a new one for a new loop", same and own.clients_made == 2)
given = model_with(FakeApi(completion("x")))
asyncio.run(given.chat([{"role": "user", "content": "q"}], []))
asyncio.run(given.chat([{"role": "user", "content": "q"}], []))
check("client: a client given by the caller (the API lifespan) is never replaced", given.clients_made == 0)


# --- concurrency: two requests at once take about as long as one (model waits and slow tools do not block the loop)
class SlowModel:
    """Waits like a network call, then asks for the slow tool once and answers."""
    name = "slow"

    def __init__(self):
        self.n = 0

    async def chat(self, messages, tools, timeout_s=None):
        await asyncio.sleep(0.3)
        self.n += 1
        if messages[-1]["role"] == "user":
            return ChatResult(None, [ToolCall("c0", "slow", "{}")], tokens_in=10, tokens_out=1)
        return ChatResult("done", tokens_in=10, tokens_out=1)


class NoArgs(BaseModel):
    pass


def slow_tool(_):
    time.sleep(0.4)            # synchronous, like a Chroma search: must run in a worker thread
    return "ok"


async def two_requests():
    reg = lambda: ToolRegistry([Tool("slow", "slow", NoArgs, slow_tool)])   # noqa: E731
    return await asyncio.gather(arun_agent("a", SlowModel(), reg(), LIM, "sys", Trace()),
                                arun_agent("b", SlowModel(), reg(), LIM, "sys", Trace()))

t0 = time.perf_counter()
both = asyncio.run(two_requests())
took = time.perf_counter() - t0
check(f"concurrency: two requests of ~1.0 s each finish together ({took:.2f} s < 1.6 s)",
      took < 1.6 and all(x.answer == "done" for x in both))


# --- confirmers: a coroutine is awaited; a blocking one (input() in the terminal) runs off the event loop thread
class Write(BaseModel):
    text: str


WRITE = Tool("write", "changes data", Write, lambda a: {"written": a.text}, safe=False, side_effect=True)


class Scripted:
    name = "scripted"

    def __init__(self):
        self.n = 0

    def chat(self, messages, tools, timeout_s=None):          # a plain function: the loop accepts it too
        self.n += 1
        return ChatResult(None, [ToolCall("w", "write", '{"text": "x"}')]) if self.n == 1 else ChatResult("ok")


seen = {}


async def async_yes(tool, args):
    seen["async"] = (tool, args)
    return Decision(True, "user")


def blocking_yes(tool, args):
    seen["thread"] = threading.current_thread() is not threading.main_thread()
    return Decision(True, "user")

r = run_agent("q", Scripted(), ToolRegistry([WRITE]), LIM, "sys", Trace(), confirm=async_yes)
check("confirm: a coroutine confirmer is awaited and approves", seen.get("async") == ("write", {"text": "x"})
      and r.tool_calls[0]["ok"] and r.tool_calls[0]["confirmed"])
r = run_agent("q", Scripted(), ToolRegistry([WRITE]), LIM, "sys", Trace(), confirm=blocking_yes)
check("confirm: a blocking confirmer runs in a worker thread", seen.get("thread") is True and r.tool_calls[0]["ok"])
r = run_agent("q", Scripted(), ToolRegistry([WRITE]), LIM, "sys", Trace())
check("confirm: without a confirmer the change is still declined", r.tool_calls[0]["error_kind"] == "not_confirmed")

# --- run_agent must not be called inside a running loop (an API awaits arun_agent)
async def wrong():
    try:
        run_agent("q", Scripted(), ToolRegistry([ECHO]), LIM, "sys", Trace())
        return False
    except RuntimeError:
        return True

check("run_agent inside a running event loop raises instead of blocking it", asyncio.run(wrong()))

# --- the model's own client is closed on its loop: no "Event loop is closed" when the garbage collector runs later
# (seen in the first evaluation run of step 1.1). A local HTTP/1.1 server keeps the connection open, like the real API.
import contextlib
import gc
import io
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"          # keep-alive: the connection stays in the client's pool

    def do_POST(self):
        self.rfile.read(int(self.headers.get("Content-Length", 0)))
        body = json.dumps(completion("local answer")).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):
        pass


server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
threading.Thread(target=server.serve_forever, daemon=True).start()
url = f"http://127.0.0.1:{server.server_address[1]}/v1"


def noise_of(run_once) -> str:
    """What the runs leave on stderr and in unraisable exceptions after the garbage collector ran."""
    errors, hook = [], sys.unraisablehook
    sys.unraisablehook = lambda u: errors.append(repr(u.exc_value))
    err = io.StringIO()
    try:
        with contextlib.redirect_stderr(err):
            for _ in range(3):
                run_once()
            gc.collect()
    finally:
        sys.unraisablehook = hook
    return err.getvalue() + "".join(errors)


local = OpenAIChat("m", url, "test")
noise = noise_of(lambda: run_agent("q", local, ToolRegistry([ECHO]), LIM, "sys", Trace()))
check("own client: three runs answer through the local server", local.clients_made == 3)
check("own client: closed on its own loop, nothing about a closed loop afterwards", "Event loop is closed" not in noise)
leaky = OpenAIChat("m", url, "test")
before = noise_of(lambda: asyncio.run(arun_agent("q", leaky, ToolRegistry([ECHO]), LIM, "sys", Trace())))
check("own client: without the close the noise appears (the check above can fail)", "Event loop is closed" in before)
server.shutdown()

print(f"\n{'FAILED: ' + str(len(FAILED)) if FAILED else 'all checks passed'}")
sys.exit(1 if FAILED else 0)
