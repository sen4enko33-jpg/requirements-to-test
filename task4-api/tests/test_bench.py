"""Checks of the benchmark (task 4, step 2) without the network: the SSE parser, the percentiles, the split by stage
from a trace, one request through the real stream of the app with a streaming fake model, and the summary.
python tests/test_bench.py"""
import json
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import httpx
from openai import AsyncOpenAI

from fakes import KEY, client_with
from bench.run import QUESTION_IDS, ask, breakdown, load_questions, markdown, parse_sse, percentile, row, summarize

from agent.llm import OpenAIChat

FAILED = []


def check(name, cond):
    print(("ok   " if cond else "FAIL ") + name)
    if not cond:
        FAILED.append(name)


# --- the questions
qs = load_questions()
check("22 different questions of the test set of task 2", len(qs) == 22 == len({q["question"] for q in qs})
      and len(QUESTION_IDS) == 22)
check("answerable, traps and unanswerable are all there", {q["category"] for q in qs} == {"answerable", "trap", "unanswerable"})

# --- SSE parser
lines = ["event: start", 'data: {"run_id": "r"}', "", ": ping", "", "event: token", 'data: {"text": "Up"}', "",
         "event: done", 'data: {"answer": "Up to 3"}', ""]
check("parse_sse: events in order, the ping comment skipped",
      list(parse_sse(lines)) == [("start", {"run_id": "r"}), ("token", {"text": "Up"}), ("done", {"answer": "Up to 3"})])

# --- percentiles (nearest rank)
v = list(range(1, 101))
check("p50 of 1..100 = 50, p99 = 99, p100 = 100", (percentile(v, 50), percentile(v, 99), percentile(v, 100)) == (50, 99, 100))
check("p99 of 66 values = the slowest one", percentile(list(range(66)), 99) == 65)
check("percentile of nothing = None; Nones are skipped", percentile([], 50) is None and percentile([None, 2, 1], 50) == 1)

# --- the split by stage from a trace
events = [{"t": 0.0, "event": "api"}, {"t": 0.01, "event": "start"},
          {"t": 1.0, "event": "model", "latency_s": 0.99, "tokens_cached": 1024},
          {"t": 1.7, "event": "tool", "name": "search_corpus", "latency_s": 0.7,
           "stages": {"embed_query_s": 0.01, "vector_s": 0.005, "bm25_s": 0.005, "rerank_s": 0.6}},
          {"t": 1.8, "event": "tool", "name": "get_passage", "latency_s": 0.05},
          {"t": 2.3, "event": "first_token", "step": 2},
          {"t": 3.0, "event": "model", "latency_s": 1.2}, {"t": 3.01, "event": "stop"}]
b = breakdown(events)
check("breakdown: model calls summed, cached input tokens too", b["model_s"] == 2.19 and b["model_calls"] == 2
      and b["tokens_cached"] == 1024)
check("breakdown: search and its stages", b["search_s"] == 0.7 and b["rerank_s"] == 0.6 and b["searches"] == 1
      and abs(b["search_other_s"] - 0.08) < 1e-9)
check("breakdown: other tools apart", b["tools_other_s"] == 0.05 and b["tools_other"] == ["get_passage"])
pre = breakdown([{"t": 0.0, "event": "start"},
                 {"t": 0.5, "event": "prefetch", "latency_s": 0.5, "stages": {"rerank_s": 0.45}},
                 {"t": 0.6, "event": "tool", "name": "search_corpus", "latency_s": 0.6, "prefetch": True, "stages": {"rerank_s": 0.5}}])
check("breakdown: a prefetch counts as a search, used (given to the model) or not",
      pre["searches"] == 2 and pre["search_s"] == 1.1 and pre["rerank_s"] == 0.95
      and (pre["prefetch_used"], pre["prefetch_unused"]) == (1, 1))
check("breakdown: model TTFT and server time from the start event", b["model_ttft_s"] == 2.29 and b["server_s"] == 3.0)


# --- one request through the real stream of the app
USAGE = {"prompt_tokens": 300, "completion_tokens": 12, "total_tokens": 312, "cost": 0.0002}


def chunk(delta=None, finish=None, usage=None):
    c = {"id": "x", "object": "chat.completion.chunk", "created": 0, "model": "m",
         "choices": [] if delta is None and finish is None else [{"index": 0, "delta": delta or {}, "finish_reason": finish}]}
    if usage:
        c["usage"] = usage
    return c


def sse_body(*chunks):
    return b"".join(f"data: {json.dumps(c)}\n\n".encode() for c in chunks) + b"data: [DONE]\n\n"


SEARCH = sse_body(chunk({"role": "assistant", "tool_calls": [{"index": 0, "id": "c0", "type": "function", "function": {
    "name": "search_corpus", "arguments": '{"query": "remote days per week"}'}}]}), chunk(finish="tool_calls"), chunk(usage=USAGE))
ANSWER = sse_body(chunk({"content": "Up to 3 days "}), chunk({"content": "per week."}), chunk(finish="stop"), chunk(usage=USAGE))


def streaming_model():
    script = [SEARCH, ANSWER]

    def handler(request):
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=script.pop(0))
    client = AsyncOpenAI(base_url="http://model.test/v1", api_key="t", max_retries=0,
                         http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    return OpenAIChat("test/model", "http://model.test/v1", "t", client=client)


tmp = Path(tempfile.mkdtemp())
app, c = client_with(streaming_model(), tmp)
with c:
    res = ask(c, KEY, "How many days a week can I work remotely?")
    bad = ask(c, "w" * 32, "How many days a week can I work remotely?")
check("ask: 200, the done answer, TTFT before end-to-end", res["status"] == 200 and res["done"]["answer"].startswith("Up to 3")
      and 0 < res["ttft_s"] <= res["e2e_s"])
check("ask: a refused request is reported, not raised", bad["status"] == 401 and bad["ttft_s"] is None)
q = {"id": "t01", "category": "answerable", "question": "q"}
r = row(q, 1, False, res, tmp)
check("row: usage of the answer and the split from its trace", r["ok"] and r["steps"] == 2 and r["tokens_in"] == 600
      and r["cost_usd"] == 0.0004 and r["searches"] == 1 and r["model_calls"] == 2 and r["model_ttft_s"] is not None
      and set(k for k in r if k.endswith("_s")) >= {"rerank_s", "embed_query_s", "overhead_s"})
check("row: the parts are not more than the whole", r["model_s"] + r["search_s"] <= r["e2e_s"] + 1e-6)

# --- summary: the cold request apart, warm statistics, shares
rows = [{**r, "cold": True, "e2e_s": 9.0}] + [{**r, "run": i, "e2e_s": float(i)} for i in range(1, 5)]
s = summarize(rows, {"run": "x", "model": "m", "prompt_version": "v9", "questions": 1, "repeat": 4, "server_start_s": 3.0,
                     "label": ""})
check("summary: the cold request is not in the warm statistics", s["warm"] == 4 and s["latency"]["e2e_s"]["max"] == 4.0
      and s["cold"][0]["e2e_s"] == 9.0)
check("summary: p50 / p99 of the warm requests", s["latency"]["e2e_s"]["p50"] == 2.0 and s["latency"]["e2e_s"]["p99"] == 4.0)
check("summary: the cost of the whole run counts the cold request too", s["usage"]["cost_usd"]["total"] == round(5 * 0.0004, 6))
md = markdown(s)
check("summary.md: the table and the cold request", "| end-to-end (client) |" in md and "Cold request" in md)

# --- what does not count: model_error and a request during which the machine slept
err = {**res, "done": {**res["done"], "stop_reason": "model_error", "complete": False}}
check("row: a model_error answer is a failure, not a measurement", row(q, 1, False, err, tmp)["ok"] is False)
check("row: a request during which the machine slept is a failure", row(q, 1, False, {**res, "slept": True}, tmp)["ok"] is False)


class Wall:
    """A wall clock that jumps 900 s ahead in the middle of the request (what the first run saw: macOS slept)."""
    def __init__(self):
        self.calls = 0

    def __call__(self):
        self.calls += 1
        return 1000.0 if self.calls == 1 else 1900.0

app, c = client_with(streaming_model(), tmp)
with c:
    slept = ask(c, KEY, "How many days a week can I work remotely?", wall=Wall())
check("ask: the wall clock 900 s ahead of the monotonic one -> slept", slept["slept"] is True)
check("ask: a normal request did not sleep", res["slept"] is False)
rows2 = rows + [{**r, "run": 9, "ok": False, "slept": True}, {**r, "run": 8, "ok": False, "stop_reason": "model_error"}]
s2 = summarize(rows2, {"run": "x", "model": "m", "prompt_version": "v9", "questions": 1, "repeat": 4, "server_start_s": 3.0,
                       "label": ""})
check("summary: failures listed with the reason, left out of the numbers",
      s2["failed"] == 2 and s2["slept"] == 1 and s2["failed_ids"] == ["t01/run9 (slept)", "t01/run8 (model_error)"]
      and s2["warm"] == 4)

print(f"\n{'FAILED: ' + str(len(FAILED)) if FAILED else 'all checks passed'}")
sys.exit(1 if FAILED else 0)
