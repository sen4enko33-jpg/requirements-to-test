"""Time of the stages inside a tool call (task 4, step 2: the latency split by stage, read from the trace).

A tool call collects its stages in its own dict (a ContextVar, so two requests searching at the same time never mix
their numbers). The registry opens the collection around a call (tools/registry.py) and the trace gets it in the
`tool` event as `stages`, e.g. {"embed_query_s": 0.012, "vector_s": 0.004, "bm25_s": 0.009, "rerank_s": 0.41}.
Whatever the tool did besides these stages (fusion, formatting) is its latency_s minus their sum.

The retriever of task 2 is not changed: `instrument()` wraps its parts after it is made (tools/corpus.py)."""
from __future__ import annotations

import time
from contextlib import contextmanager
from contextvars import ContextVar
from functools import wraps

_stages: ContextVar[dict | None] = ContextVar("tool_stages", default=None)


@contextmanager
def collect():
    """with collect() as stages: ... -> stages is {name: seconds} of everything timed inside (repeats are summed)."""
    stages: dict[str, float] = {}
    token = _stages.set(stages)
    try:
        yield stages
    finally:
        _stages.reset(token)


def add(stage: str, seconds: float) -> None:
    stages = _stages.get()
    if stages is not None:
        stages[stage] = stages.get(stage, 0.0) + seconds


def timed(stage: str, fn):
    """fn, which adds its run time to `stage` of the current collection (nothing when no collection is open)."""
    @wraps(fn)
    def wrapper(*args, **kwargs):
        start = time.perf_counter()
        try:
            return fn(*args, **kwargs)
        finally:
            add(stage, time.perf_counter() - start)
    wrapper.__timed__ = stage
    return wrapper


class TimedStore:
    """A store whose query() is timed as `vector_s` (the embedding of the query is timed on its own)."""

    def __init__(self, store):
        self.store = store
        self.query = timed("vector_s", store.query)

    def __getattr__(self, name):
        return getattr(self.store, name)


def instrument(retriever):
    """Wrap the stages of a task 2 Retriever in place -> the same retriever. Safe to call twice."""
    if getattr(retriever, "__instrumented__", False):
        return retriever
    retriever.embed_query = timed("embed_query_s", retriever.embed_query)
    retriever.store = TimedStore(retriever.store)
    retriever._bm25 = timed("bm25_s", retriever._bm25)           # the instance attribute wins over the method
    if getattr(retriever, "rerank", None) is not None:
        retriever.rerank = timed("rerank_s", retriever.rerank)
    retriever.__instrumented__ = True
    return retriever


def rounded(stages: dict) -> dict | None:
    return {k: round(v, 4) for k, v in stages.items()} or None
