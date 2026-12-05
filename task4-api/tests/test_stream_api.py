"""Checks of POST /v1/ask/stream (task 4, step 1.3), with no network and no key:  python tests/test_stream_api.py

The model is a real OpenAIChat whose AsyncOpenAI client talks to an httpx.MockTransport that answers with an SSE body,
given to the app through dependency_overrides; so the tokens travel model -> agent loop -> SSE response for real."""
import asyncio
import json
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import httpx
from openai import AsyncOpenAI

from fakes import HEAD, client_with, light_build
from api.runtime import run_question
from api.settings import Settings
from api.sse import event_stream, format_event

from agent.llm import ChatResult, OpenAIChat
from agent.trace import Trace

FAILED = []


def check(name, cond):
    print(("ok   " if cond else "FAIL ") + name)
    if not cond:
        FAILED.append(name)


USAGE = {"prompt_tokens": 300, "completion_tokens": 12, "total_tokens": 312, "cost": 0.0002}


def chunk(delta=None, finish=None, usage=None):
    c = {"id": "x", "object": "chat.completion.chunk", "created": 0, "model": "m",
         "choices": [] if delta is None and finish is None else [{"index": 0, "delta": delta or {}, "finish_reason": finish}]}
    if usage:
        c["usage"] = usage
    return c


def sse_body(*chunks) -> bytes:
    return b"".join(f"data: {json.dumps(c)}\n\n".encode() for c in chunks) + b"data: [DONE]\n\n"


SEARCH = sse_body(chunk({"role": "assistant", "tool_calls": [{"index": 0, "id": "c0", "type": "function", "function": {
    "name": "search_corpus", "arguments": '{"query": "remote days per week"}'}}]}), chunk(finish="tool_calls"), chunk(usage=USAGE))
ANSWER = sse_body(chunk({"content": "Up to 3 days "}), chunk({"content": "per week "}),
                  chunk({"content": "[remote_work_policy#0001]."}), chunk(finish="stop"), chunk(usage=USAGE))


def streaming_model(*bodies):
    script = list(bodies)

    def handler(request):
        return httpx.Response(200, headers={"content-type": "text/event-stream"},
                              content=script.pop(0) if len(script) > 1 else script[0])
    client = AsyncOpenAI(base_url="http://model.test/v1", api_key="t", max_retries=0,
                         http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    return OpenAIChat("test/model", "http://model.test/v1", "t", client=client)


def parse(text: str) -> list[tuple[str, dict]]:
    out = []
    for block in text.strip().split("\n\n"):
        lines = dict(l.split(": ", 1) for l in block.splitlines() if not l.startswith(":"))
        if lines:
            out.append((lines["event"], json.loads(lines["data"])))
    return out


tmp = tempfile.mkdtemp()

# --- the whole stream over HTTP
app, c = client_with(streaming_model(SEARCH, ANSWER), tmp)
with c:
    with c.stream("POST", "/v1/ask/stream", headers=HEAD, json={"question": "How many days a week can I work remotely?"}) as r:
        ctype, cache = r.headers["content-type"], r.headers.get("cache-control")
        events = parse(r.read().decode())
kinds = [k for k, _ in events]
check("stream: text/event-stream, not cached by proxies", ctype.startswith("text/event-stream") and cache == "no-cache")
check("stream: start, step, tool_start, tool, step, tokens, done",
      kinds == ["start", "step", "tool_start", "tool", "step", "token", "token", "token", "done"])
start, done = events[0][1], events[-1][1]
tokens = "".join(d["text"] for k, d in events if k == "token")
check("stream: the tokens arrive in pieces and make the final answer",
      tokens == "Up to 3 days per week [remote_work_policy#0001]." and done["answer"] == tokens)
check("stream: done is the AskResponse (complete, usage, tools, run id of start)",
      done["complete"] and done["stop_reason"] == "answered" and done["usage"]["steps"] == 2
      and done["tool_calls"] == [{"name": "search_corpus", "ok": True, "error_kind": None}] and done["run_id"] == start["run_id"])
trace = Trace.read(Path(tmp) / f"{start['run_id']}.jsonl")
check("stream: the trace has the first token (TTFT for step 2) and the stream flag",
      any(e["event"] == "first_token" and e["step"] == 2 for e in trace) and trace[0]["event"] == "api" and trace[0]["stream"])

# --- the key and the body are checked before the stream: plain JSON 401 / 422
with c:
    r = c.post("/v1/ask/stream", json={"question": "How many days?"})
    check("stream: no key -> 401 JSON, no stream", r.status_code == 401 and r.json()["error"] == "unauthorized")
    r = c.post("/v1/ask/stream", headers=HEAD, json={"question": ""})
    check("stream: bad body -> 422 JSON, no stream", r.status_code == 422 and r.json()["error"] == "validation_error")


# --- the agent crashes inside the stream: one error event, no details, the stream ends
class Broken:
    name = "broken"

    def chat(self, messages, tools, timeout_s=None):
        raise ValueError("secret internal detail")

app, c = client_with(Broken(), tmp)
with c:
    with c.stream("POST", "/v1/ask/stream", headers=HEAD, json={"question": "How many days?"}) as r:
        events = parse(r.read().decode())
check("stream crash: start, step, then one error event without the exception text",
      [k for k, _ in events] == ["start", "step", "error"] and events[-1][1]["error"] == "internal_error"
      and "secret" not in json.dumps(events))


# --- the client goes away: the agent task is cancelled and its trace says so
class Hanging:
    """A slow model: its call waits until it is cancelled."""
    name = "hanging"

    def __init__(self):
        self.cancelled = False

    async def chat(self, messages, tools, timeout_s=None):
        try:
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            self.cancelled = True
            raise
        return ChatResult("late")


async def leave_early():
    rt = await light_build(tmp)(Settings())
    m = Hanging()
    started = {}

    async def run(on_event):
        async def spy(kind, data):
            if kind == "start":
                started.update(data)
            await on_event(kind, data)
        result, _ = await run_question(rt, m, "How many days?", "qa-team", on_event=spy)
        return {"answer": result.answer}

    gen = event_stream(run)
    first = await gen.__anext__()                 # "start"
    second = await gen.__anext__()                # "step": the model call is now waiting
    await gen.aclose()                            # the client disconnects
    return m, first, second, started

m, first, second, started = asyncio.run(leave_early())
trace = Trace.read(Path(tmp) / f"{started['run_id']}.jsonl")
check("disconnect: the stream had started", first.startswith("event: start") and second.startswith("event: step"))
check("disconnect: the waiting model call was cancelled (no more model calls)", m.cancelled)
check("disconnect: the trace ends with stop_reason cancelled", trace[-1]["event"] == "stop" and trace[-1]["stop_reason"] == "cancelled")


# --- silence: a ping comment keeps the connection, then the events continue
async def quiet():
    async def run(on_event):
        await asyncio.sleep(0.25)
        return {"answer": "ok"}
    return [x async for x in event_stream(run, ping_s=0.1)]

out = asyncio.run(quiet())
check("ping: comments while the agent is silent, then done", out[0] == ": ping\n\n" and out[-1].startswith("event: done")
      and sum(x == ": ping\n\n" for x in out) >= 2)
check("format: an event is 'event:' + one-line JSON 'data:' + a blank line",
      format_event("token", {"text": "a\nb"}) == 'event: token\ndata: {"text": "a\\nb"}\n\n')

print(f"\n{'FAILED: ' + str(len(FAILED)) if FAILED else 'all checks passed'}")
sys.exit(1 if FAILED else 0)
