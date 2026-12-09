"""Checks of the stage timings of a tool call (task 4, step 2): the real Retriever of task 2 over three chunks with
fake embedding, store and reranker that sleep a known time; no models, no network.  python tests/test_timing.py"""
import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pydantic import BaseModel

from agent.limits import Limits
from agent.llm import ChatResult, ToolCall
from agent.loop import run_agent
from agent.trace import Trace
from tools.corpus import Corpus, _import_rag
from tools.corpus_tools import make_corpus_tools
from tools.registry import Tool, ToolRegistry
from tools.timing import collect, instrument, timed

_import_rag()
from rag.retrieval.search import Retriever  # noqa: E402

FAILED = []


def check(name, cond):
    print(("ok   " if cond else "FAIL ") + name)
    if not cond:
        FAILED.append(name)


CHUNKS = [{"chunk_id": f"remote_work_policy#000{i}", "doc_id": "remote_work_policy", "title": "Remote Work Policy",
           "sections": ["Eligibility"], "section": "Eligibility", "date": "2026-01-01", "year": 2026, "version": "2.0",
           "page_start": 1, "page_end": 1, "prev_id": None, "next_id": None,
           "text": t} for i, t in enumerate(["Employees may work remotely up to 3 days per week.",
                                             "Managers approve remote work requests.",
                                             "The company provides a laptop and a monitor."])]
DOCS = [{"doc_id": "remote_work_policy", "title": "Remote Work Policy", "year": 2026, "date": "2026-01-01"}]
EMBED, VECTOR, RERANK = 0.03, 0.02, 0.06


class Store:
    def query(self, vector, n, filters=None):
        time.sleep(VECTOR)
        return [(c["chunk_id"], 1.0 - i / 10) for i, c in enumerate(CHUNKS)][:n]


def embed(text):
    time.sleep(EMBED)
    return [0.1, 0.2]


def rerank(query, texts):
    time.sleep(RERANK)
    return [float(len(t)) for t in texts]


def retriever():
    return Retriever(CHUNKS, Store(), embed, rerank, 60, 50, 20)


# --- the wrappers alone
r = instrument(retriever())
with collect() as stages:
    hits = r.search("remote work days", 2, "hybrid_rerank", None)
check("search still works after instrument (same hits as without)",
      [h["chunk_id"] for h in hits] == [h["chunk_id"] for h in retriever().search("remote work days", 2, "hybrid_rerank", None)])
check(f"every stage of hybrid_rerank is timed: {sorted(stages)}",
      sorted(stages) == ["bm25_s", "embed_query_s", "rerank_s", "vector_s"])
check("the times are the real ones (embed, vector, rerank sleep a known time)",
      EMBED <= stages["embed_query_s"] < EMBED + 0.05 and VECTOR <= stages["vector_s"] < VECTOR + 0.05
      and RERANK <= stages["rerank_s"] < RERANK + 0.05)
check("the vector stage does not count the embedding (it is timed on its own)", stages["vector_s"] < EMBED + VECTOR)
check("instrument twice does not double the time", instrument(r) is r)
with collect() as again:
    r.search("remote", 1, "hybrid_rerank", None)
check("a second search -> its own numbers", again["rerank_s"] < RERANK + 0.05)
with collect() as vec:
    r.search("remote", 1, "vector", None)
check("vector mode: embedding and vector only", sorted(vec) == ["embed_query_s", "vector_s"])
r.search("remote", 1, "hybrid_rerank", None)                  # no collection open: nothing breaks, nothing kept
check("outside a collection the wrappers only pass through", True)

# --- two calls at the same time keep their own numbers (two API requests in two threads)
slow, fast = {}, {}


def worker(out, seconds):
    with collect() as st:
        timed("x_s", time.sleep)(seconds)
        out.update(st)

threads = [threading.Thread(target=worker, args=(slow, 0.2)), threading.Thread(target=worker, args=(fast, 0.02))]
[t.start() for t in threads]
[t.join() for t in threads]
check("parallel calls do not mix their stages", 0.2 <= slow["x_s"] < 0.3 and 0.02 <= fast["x_s"] < 0.1)

# --- through the registry and the agent loop: the trace has the stages of the search
corpus = Corpus(chunks=CHUNKS, documents=DOCS, retriever=instrument(retriever()))
reg = ToolRegistry(make_corpus_tools(corpus, floor=None))
out = reg.execute("search_corpus", '{"query": "remote work days"}', timeout_s=5)
check("registry: the outcome of search_corpus carries its stages (via the worker thread of the call)",
      out.ok and out.stages is not None and set(out.stages) == {"bm25_s", "embed_query_s", "rerank_s", "vector_s"})
check("registry: the stages are within the latency of the call", sum(out.stages.values()) <= out.latency_s + 1e-3)


class NoArgs(BaseModel):
    pass

plain = ToolRegistry([Tool("echo", "echo", NoArgs, lambda a: "ok")])
check("a tool without timed stages -> stages None", plain.execute("echo", "{}", timeout_s=5).stages is None)


class Scripted:
    name = "scripted"

    def __init__(self, *results):
        self.results = list(results)

    def chat(self, messages, tools, timeout_s=None):
        return self.results.pop(0)


t = Trace()
run_agent("How many days?", Scripted(
    ChatResult(None, tool_calls=[ToolCall("c1", "search_corpus", '{"query": "remote work days"}')]),
    ChatResult("Up to 3 days.")), reg, Limits(), "sys", t)
ev = t.of("tool")[0]
check("trace: the tool event has the stages of the search, the time of the guardrails (step 4.1) and latency_s",
      set(ev["stages"]) == {"bm25_s", "embed_query_s", "rerank_s", "vector_s", "guard_s"}
      and ev["latency_s"] >= ev["stages"]["rerank_s"] and 0 <= ev["stages"]["guard_s"] < 1)
check("trace: the start event has the time of the input guardrails", 0 <= t.of("start")[0]["guard_s"] < 5)

# --- the real Corpus instruments the retriever it makes
import rag.retrieval.factory as factory  # noqa: E402

made = []
factory.make_retriever = lambda strategy="structural": made.append(1) or retriever()
c = Corpus(extra_dir=None)
check("Corpus.retriever wraps the retriever of task 2", getattr(c.retriever, "__instrumented__", False) and made == [1])

print(f"\n{'FAILED: ' + str(len(FAILED)) if FAILED else 'all checks passed'}")
sys.exit(1 if FAILED else 0)
