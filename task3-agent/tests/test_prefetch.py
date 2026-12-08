"""Checks of the prefetch (task 4, step 2.4): the corpus is searched for the question before the first model call and
only relevant passages reach the model. Real corpus tools over the real chunks, a fake search, scripted models; no
network, no models.  python tests/test_prefetch.py"""
import asyncio
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agent.limits import Limits
from agent.llm import ChatResult, ToolCall
from agent.loop import arun_agent, run_agent
from agent.trace import Trace
from evals.checks import seen_refs, tool_names
from tools import faults
from tools.corpus import Corpus
from tools.corpus_tools import make_corpus_tools
from tools.registry import RetryPolicy, ToolRegistry

FAILED = []


def check(name, cond):
    print(("ok   " if cond else "FAIL ") + name)
    if not cond:
        FAILED.append(name)


corpus = Corpus(extra_dir=None)
POL = sorted(c for c in corpus.chunks if c.startswith("remote_work_policy#"))[:3]


class FakeRetriever:
    def __init__(self, score):
        self.score, self.calls = score, []

    def search(self, query, k, mode, filters):
        self.calls.append(query)
        return [{**corpus.chunks[c], "score": self.score} for c in POL][:k]


def registry(score, fault=None):
    corpus._retriever = FakeRetriever(score)
    reg = ToolRegistry(make_corpus_tools(corpus, floor=0.0), RetryPolicy(max_attempts=2, backoff_s=0), sleep=lambda s: None)
    if fault:
        faults.apply(reg, fault)
    return reg, corpus._retriever


class Model:
    """Records the messages of every call; answers from a script."""
    name = "scripted"

    def __init__(self, *results):
        self.results, self.seen = list(results), []

    def chat(self, messages, tools, timeout_s=None):
        self.seen.append([dict(m) for m in messages])
        return self.results.pop(0)


Q = "How many days a week can employees work remotely?"
LIM = Limits(max_steps=5, max_tool_calls=4, request_timeout_s=60, tool_timeout_s=5)

# --- relevant passages: the model gets them as its own search_corpus call and answers in one call
reg, fake = registry(score=5.0)
m = Model(ChatResult(f"Up to 2 days [{POL[0]}]."))
t = Trace()
r = run_agent(Q, m, reg, LIM, "sys", t, prefetch=5)
first = m.seen[0]
check("relevant: the search ran once with the question", fake.calls == [Q])
check("relevant: the first model call already has the search call and its result",
      [x["role"] for x in first] == ["system", "user", "assistant", "tool"]
      and first[2]["tool_calls"][0]["function"]["name"] == "search_corpus"
      and json.loads(first[2]["tool_calls"][0]["function"]["arguments"]) == {"query": Q, "k": 5}
      and first[3]["tool_call_id"] == first[2]["tool_calls"][0]["id"] and POL[0] in first[3]["content"])
check("relevant: answered in ONE model call", r.stop_reason == "answered" and r.usage["steps"] == 1 and len(m.seen) == 1)
ev = t.of("tool")
check("relevant: the trace has a tool event (step 0, prefetch true) with its stages field",
      len(ev) == 1 and ev[0]["step"] == 0 and ev[0]["prefetch"] is True and ev[0]["name"] == "search_corpus" and "stages" in ev[0])
check("relevant: the evaluation sees the search and its refs (the answer cites only what it was given)",
      tool_names(t.events) == ["search_corpus"] and POL[0] in seen_refs(t.events))
check("relevant: the call is in the result and counts against the tool budget",
      r.tool_calls[0]["name"] == "search_corpus" and r.tool_calls[0]["prefetch"] and r.usage["tool_calls"] == 1)

# --- nothing relevant (a greeting): the model sees nothing, the search is only in the trace as `prefetch`
reg, fake = registry(score=-5.0)
m = Model(ChatResult("Hello! How can I help?"))
t = Trace()
r = run_agent("Hello there, how are you today?", m, reg, LIM, "sys", t, prefetch=5)
check("not relevant: the model gets only the system prompt and the question",
      [x["role"] for x in m.seen[0]] == ["system", "user"] and r.usage["steps"] == 1)
check("not relevant: no tool event (the evaluation sees no tool), one `prefetch` event that says why",
      t.of("tool") == [] and len(t.of("prefetch")) == 1 and t.of("prefetch")[0]["found"] == 0 and t.of("prefetch")[0]["ok"])
check("not relevant: the search still counts against the tool budget (it ran)", r.usage["tool_calls"] == 1)

# --- a question in Ukrainian: search_corpus takes English queries only, so the prefetch is refused at once (no search,
# no rerank) and the model searches in English itself, as without prefetch
reg, fake = registry(score=5.0)
m = Model(ChatResult(None, tool_calls=[ToolCall("c1", "search_corpus", '{"query": "remote work days per week"}')]),
          ChatResult(f"До 2 днів [{POL[0]}]."))
t = Trace()
r = run_agent("Скільки днів на тиждень можна працювати віддалено?", m, reg, LIM, "sys", t, prefetch=5)
pe = t.of("prefetch")
check("Ukrainian: the prefetch is refused by the tool's own check, nothing is searched for it",
      len(pe) == 1 and pe[0]["error_kind"] == "invalid_args" and fake.calls == ["remote work days per week"])
check("Ukrainian: the model's own search runs as before (2 model calls)",
      r.usage["steps"] == 2 and [e["name"] for e in t.of("tool")] == ["search_corpus"])

# --- the search fails (a fault): nothing for the model, the failure is in the trace, the model can search itself
reg, fake = registry(score=5.0, fault="search_corpus:503")
m = Model(ChatResult("The search is unavailable."))
t = Trace()
r = run_agent(Q, m, reg, LIM, "sys", t, prefetch=5)
pe = t.of("prefetch")
check("failed search: not given to the model, recorded with its error",
      [x["role"] for x in m.seen[0]] == ["system", "user"] and len(pe) == 1 and pe[0]["ok"] is False
      and pe[0]["error_kind"] == "unavailable" and t.of("tool") == [])

# --- one failure then success (503*1): the retry of the registry recovers inside the prefetch
reg, fake = registry(score=5.0, fault="search_corpus:503*1")
m = Model(ChatResult(f"Up to 2 days [{POL[0]}]."))
t = Trace()
run_agent(Q, m, reg, LIM, "sys", t, prefetch=5)
ev = t.of("tool")
check("503 once: retried and given to the model, the attempts are in the trace",
      len(ev) == 1 and ev[0]["attempts"] == 2 and ev[0]["attempt_errors"])

# --- off: nothing changes
reg, fake = registry(score=5.0)
m = Model(ChatResult("Up to 2 days."))
t = Trace()
run_agent(Q, m, reg, LIM, "sys", t)
check("off (default): no search before the model", fake.calls == [] and t.of("prefetch") == [] and t.of("tool") == [])

# --- no search_corpus in the registry: prefetch is skipped
m = Model(ChatResult("hi"))
t = Trace()
run_agent(Q, m, ToolRegistry([]), LIM, "sys", t, prefetch=5)
check("no search tool: no prefetch", t.of("prefetch") == [] and [x["role"] for x in m.seen[0]] == ["system", "user"])

# --- the events of the SSE stream: the prefetch shows as a tool of step 0
events = []


async def on_event(kind, data):
    events.append((kind, data))

reg, _ = registry(score=5.0)
asyncio.run(arun_agent(Q, Model(ChatResult("Up to 2 days.")), reg, LIM, "sys", Trace(), on_event=on_event, prefetch=5))
check("stream: tool_start and tool of step 0 come before the first step",
      [k for k, _ in events][:3] == ["tool_start", "tool", "step"] and events[1][1]["step"] == 0)

print(f"\n{'FAILED: ' + str(len(FAILED)) if FAILED else 'all checks passed'}")
sys.exit(1 if FAILED else 0)
