"""Checks of the streaming model call and the events of the agent loop (task 4, step 1.3), no network, no key:
python tests/test_stream.py

The model API is an httpx.MockTransport that answers with a real SSE body (data: {chunk}), read by the real AsyncOpenAI."""
import asyncio
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import httpx
from openai import AsyncOpenAI

from agent.limits import Limits
from agent.llm import ChatResult, OpenAIChat, ToolCall
from agent.loop import arun_agent
from agent.trace import Trace
from tools.echo import ECHO
from tools.registry import ToolRegistry

FAILED = []


def check(name, cond):
    print(("ok   " if cond else "FAIL ") + name)
    if not cond:
        FAILED.append(name)


def chunk(delta=None, finish=None, usage=None):
    c = {"id": "x", "object": "chat.completion.chunk", "created": 0, "model": "m",
         "choices": [] if delta is None and finish is None else [{"index": 0, "delta": delta or {}, "finish_reason": finish}]}
    if usage:
        c["usage"] = usage
    return c


USAGE = {"prompt_tokens": 300, "completion_tokens": 12, "total_tokens": 312, "cost": 0.0002}


def sse(*chunks) -> bytes:
    return b"".join(f"data: {json.dumps(c)}\n\n".encode() for c in chunks) + b"data: [DONE]\n\n"


TEXT = [chunk({"role": "assistant", "content": ""}), chunk({"content": "Up to "}), chunk({"content": "3 days"}),
        chunk({"content": " per week."}), chunk(finish="stop"), chunk(usage=USAGE)]
# the tool call comes in pieces: id and name first, the arguments split over two chunks; a second call by index
TOOLS = [chunk({"role": "assistant", "tool_calls": [{"index": 0, "id": "call_a", "type": "function",
                                                     "function": {"name": "echo", "arguments": ""}}]}),
         chunk({"tool_calls": [{"index": 0, "function": {"arguments": '{"text": '}}]}),
         chunk({"tool_calls": [{"index": 0, "function": {"arguments": '"ping"}'}}]}),
         chunk({"tool_calls": [{"index": 1, "id": "call_b", "type": "function",
                                "function": {"name": "echo", "arguments": '{"text": "pong"}'}}]}),
         chunk(finish="tool_calls"), chunk(usage=USAGE)]


class Api:
    """Answers from a script: bytes = an SSE body, an int = that HTTP error, "broken" = the stream breaks after a piece."""

    def __init__(self, *script):
        self.script, self.requests = list(script), []

    def __call__(self, request):
        self.requests.append(json.loads(request.content))
        item = self.script.pop(0) if len(self.script) > 1 else self.script[0]
        if isinstance(item, int):
            return httpx.Response(item, json={"error": {"message": f"HTTP {item}"}})
        if item == "broken":
            return httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=Broken())
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=item)


class Broken(httpx.AsyncByteStream):
    async def __aiter__(self):
        yield f"data: {json.dumps(chunk({'content': 'Half an '}))}\n\n".encode()
        raise httpx.ReadError("connection reset")


def model(api, retries=3):
    client = AsyncOpenAI(base_url="http://model.test/v1", api_key="t", max_retries=0,
                         http_client=httpx.AsyncClient(transport=httpx.MockTransport(api)))
    return OpenAIChat("test/model", "http://model.test/v1", "t", max_retries=retries, client=client)


def stream(m, msgs=None, tools=None):
    pieces = []
    res = asyncio.run(m.chat(msgs or [{"role": "user", "content": "q"}], tools or [], timeout_s=10, on_delta=pieces.append))
    return res, pieces


# --- text: every piece goes to on_delta as it comes, the result is the whole text with the usage
api = Api(sse(*TEXT))
res, pieces = stream(model(api))
check("stream: the pieces of the text, in order", pieces == ["Up to ", "3 days", " per week."])
check("stream: the result is the whole text", res.content == "Up to 3 days per week." and res.error is None)
check("stream: usage and the reported cost from the last chunk", res.tokens_in == 300 and res.tokens_out == 12
      and res.cost_usd == 0.0002 and res.finish_reason == "stop")
check("stream: no cache reported -> tokens_cached 0", res.tokens_cached == 0)
res, _ = stream(model(Api(sse(*TEXT[:-1], chunk(usage={**USAGE, "prompt_tokens_details": {"cached_tokens": 256}})))))
check("stream: the cached input tokens come from the usage chunk", res.tokens_cached == 256 and res.tokens_in == 300)
check("stream: the request asks for a stream with the usage", api.requests[0]["stream"] is True
      and api.requests[0]["stream_options"] == {"include_usage": True})

# --- tool calls are put together from their pieces
res, pieces = stream(model(Api(sse(*TOOLS))), tools=[ECHO.schema()])
check("stream: two tool calls assembled by index", [(c.id, c.name, c.arguments) for c in res.tool_calls] ==
      [("call_a", "echo", '{"text": "ping"}'), ("call_b", "echo", '{"text": "pong"}')])
check("stream: no text pieces for a tool call step", pieces == [] and res.error is None)

# --- an error before the first piece is retried; after a piece it is not (the client would get the text twice)
api = Api(503, sse(*TEXT))
res, pieces = stream(model(api, retries=2))
check("stream: 503 before any text is retried", res.attempts == 2 and res.error is None and pieces == ["Up to ", "3 days", " per week."])
api = Api("broken", sse(*TEXT))
res, pieces = stream(model(api, retries=3))
check("stream: broken after a piece -> not retried, an error with the part that was sent",
      len(api.requests) == 1 and res.error and "after a part of the answer was sent" in res.error
      and res.content == "Half an " and pieces == ["Half an "])
api = Api(sse(chunk({"content": "x"}), chunk(finish="length"), chunk(usage=USAGE)))
check("stream: cut by max_tokens is an error, as without a stream", "truncated" in (stream(model(api))[0].error or ""))

# --- the loop: events in order, tokens only from a model that streams, the first token in the trace
api = Api(sse(*TOOLS), sse(*TEXT))
events, trace = [], Trace()


async def collect(kind, data):
    events.append((kind, data))

r = asyncio.run(arun_agent("q", model(api), ToolRegistry([ECHO]), Limits(), "sys", trace, on_event=collect))
kinds = [k for k, _ in events]
check("loop: step, tool_start, tool (x2), step, tokens", kinds == ["step", "tool_start", "tool", "tool_start", "tool", "step",
                                                                    "token", "token", "token"])
check("loop: the tokens make the final answer", "".join(d["text"] for k, d in events if k == "token") == r.answer
      and r.stop_reason == "answered")
check("loop: tool events carry the result", [d for k, d in events if k == "tool"][0] == {"step": 1, "name": "echo", "ok": True,
                                                                                          "error_kind": None})
check("loop: the first token is in the trace once, on step 2", [e["step"] for e in trace.of("first_token")] == [2])


class Scripted:                         # no on_delta: no token events, the loop still reports the steps and the tools
    name = "scripted"

    def __init__(self):
        self.n = 0

    def chat(self, messages, tools, timeout_s=None):
        self.n += 1
        return ChatResult(None, [ToolCall("c", "echo", '{"text": "x"}')]) if self.n == 1 else ChatResult("done")

events = []
r = asyncio.run(arun_agent("q", Scripted(), ToolRegistry([ECHO]), Limits(), "sys", Trace(), on_event=collect))
check("loop: a model that does not stream gives no tokens, only steps and tools",
      [k for k, _ in events] == ["step", "tool_start", "tool", "step"] and r.answer == "done")
plain = {"id": "x", "object": "chat.completion", "created": 0, "model": "m", "usage": USAGE,
         "choices": [{"index": 0, "message": {"role": "assistant", "content": "whole"}, "finish_reason": "stop"}]}
api = Api(json.dumps(plain).encode())
r = asyncio.run(arun_agent("q", model(api), ToolRegistry([ECHO]), Limits(), "sys", Trace()))
check("loop: without on_event the model is not asked to stream", r.answer == "whole" and "stream" not in api.requests[0])

print(f"\n{'FAILED: ' + str(len(FAILED)) if FAILED else 'all checks passed'}")
sys.exit(1 if FAILED else 0)
