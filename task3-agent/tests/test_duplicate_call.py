"""Checks of the guard against an identical repeated tool call (task 4, step 2.4): a call that already ran successfully
in the request is not run again; the model gets a duplicate_call error instead. Real corpus tools over the real chunks, a
fake search, scripted models; no network, no models.  python tests/test_duplicate_call.py"""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agent.limits import Limits
from agent.llm import ChatResult, ToolCall
from agent.loop import run_agent
from agent.trace import Trace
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
    def __init__(self):
        self.calls = []

    def search(self, query, k, mode, filters):
        self.calls.append(query)
        return [{**corpus.chunks[c], "score": 5.0} for c in POL][:k]


def registry(fault=None):
    corpus._retriever = FakeRetriever()
    reg = ToolRegistry(make_corpus_tools(corpus, floor=0.0), RetryPolicy(max_attempts=1, backoff_s=0), sleep=lambda s: None)
    if fault:
        faults.apply(reg, fault)
    return reg, corpus._retriever


class Model:
    name = "scripted"

    def __init__(self, *results):
        self.results, self.seen = list(results), []

    def chat(self, messages, tools, timeout_s=None):
        self.seen.append([dict(m) for m in messages])
        return self.results.pop(0)


def search(cid, args):
    return ChatResult(None, tool_calls=[ToolCall(cid, "search_corpus", json.dumps(args))])


Q = "How many days a week can employees work remotely?"
LIM = Limits(max_steps=6, max_tool_calls=4, request_timeout_s=60, tool_timeout_s=5)

# --- the same search twice: the second is not run, the model is told so, the budget is not spent on it
reg, fake = registry()
m = Model(search("c1", {"query": "remote work days"}), search("c2", {"query": "remote work days"}),
          ChatResult(f"Up to 2 days [{POL[0]}]."))
t = Trace()
r = run_agent(Q, m, reg, LIM, "sys", t)
ev = t.of("tool")
check("same call twice: the search ran once", fake.calls == ["remote work days"])
check("same call twice: the second gets duplicate_call, not run (0 attempts)",
      [e["error_kind"] for e in ev] == [None, "duplicate_call"] and ev[1]["attempts"] == 0)
check("same call twice: the model sees the error as the tool result",
      m.seen[2][-1]["role"] == "tool" and m.seen[2][-1]["content"].startswith("ERROR: duplicate_call"))
check("same call twice: only the real call counts against the tool budget", r.usage["tool_calls"] == 1)
check("same call twice: the request still ends with an answer", r.stop_reason == "answered")

# --- the same arguments in another order and with the default filled in are the same call
reg, fake = registry()
k_default = reg.check_args("search_corpus", '{"query": "remote work days"}')[0]["k"]
m = Model(search("c1", {"query": "remote work days"}), search("c2", {"k": k_default, "query": "remote work days"}),
          ChatResult("Up to 2 days."))
t = Trace()
run_agent(Q, m, reg, LIM, "sys", t)
check("key order and filled-in defaults do not hide a repeat",
      fake.calls == ["remote work days"] and t.of("tool")[1]["error_kind"] == "duplicate_call")

# --- other arguments: run as usual
reg, fake = registry()
m = Model(search("c1", {"query": "remote work days"}), search("c2", {"query": "remote work equipment"}),
          ChatResult("Up to 2 days."))
t = Trace()
r = run_agent(Q, m, reg, LIM, "sys", t)
check("different arguments: both run", fake.calls == ["remote work days", "remote work equipment"]
      and r.usage["tool_calls"] == 2 and all(e["ok"] for e in t.of("tool")))

# --- a failed call may be repeated: a retry after a fault (503 once) is legitimate
reg, fake = registry(fault="search_corpus:503*1")
m = Model(search("c1", {"query": "remote work days"}), search("c2", {"query": "remote work days"}),
          ChatResult("Up to 2 days."))
t = Trace()
r = run_agent(Q, m, reg, LIM, "sys", t)
ev = t.of("tool")
check("after a failure the same call runs again",
      [e["error_kind"] for e in ev] == ["unavailable", None] and r.usage["tool_calls"] == 2)

# --- the prefetch counts as a call that ran: the model repeating it gets duplicate_call
reg, fake = registry()
m = Model(search("c1", {"query": Q, "k": 5}), ChatResult(f"Up to 2 days [{POL[0]}]."))
t = Trace()
r = run_agent(Q, m, reg, LIM, "sys", t, prefetch=5)
ev = t.of("tool")
check("prefetch then the identical search by the model: searched once",
      fake.calls == [Q] and [e.get("prefetch", False) for e in ev] == [True, False]
      and ev[1]["error_kind"] == "duplicate_call" and r.usage["tool_calls"] == 1)

# --- the same call twice in ONE step: the first runs, the second is the duplicate
reg, fake = registry()
same = '{"query": "remote work days"}'
m = Model(ChatResult(None, tool_calls=[ToolCall("a", "search_corpus", same), ToolCall("b", "search_corpus", same)]),
          ChatResult("Up to 2 days."))
t = Trace()
run_agent(Q, m, reg, LIM, "sys", t)
check("two identical calls in one step: one search, every call answered",
      fake.calls == ["remote work days"] and [e["error_kind"] for e in t.of("tool")] == [None, "duplicate_call"]
      and [x["tool_call_id"] for x in m.seen[1] if x["role"] == "tool"] == ["a", "b"])

# --- invalid arguments are not guarded (the tool's own error goes to the model each time)
reg, fake = registry()
bad = '{"query": "Скільки днів?"}'
m = Model(ChatResult(None, tool_calls=[ToolCall("a", "search_corpus", bad)]),
          ChatResult(None, tool_calls=[ToolCall("b", "search_corpus", bad)]), ChatResult("I could not search."))
t = Trace()
run_agent(Q, m, reg, LIM, "sys", t)
check("invalid arguments: the tool's own error both times",
      [e["error_kind"] for e in t.of("tool")] == ["invalid_args", "invalid_args"])

print(f"\n{'FAILED: ' + str(len(FAILED)) if FAILED else 'all checks passed'}")
sys.exit(1 if FAILED else 0)
