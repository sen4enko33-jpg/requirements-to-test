"""What the server makes once, in its lifespan, and shares between requests; and one request of the agent.

Made once (slow or holding connections): the config of task 3, the AsyncOpenAI client of the model, the corpus with its
search models (loaded before the first request), the TMS file and the connection to the TMS MCP server.
Made per request (cheap, must not leak between users): the Session (which passages this request has seen, the user's
message for the idempotency key), the tool registry bound to it, the trace, the limits."""
from __future__ import annotations

import asyncio
import hashlib
import logging
import time
import sys
from dataclasses import dataclass, field
from functools import cached_property
from pathlib import Path
from typing import Any

import yaml

from .cache import AnswerCache, cache_key, cacheable, may_use_cache, sha
from .changes import ApiConfirmer, ChangeStore, public
from .jobs import JobStore
from .limits import Limiter
from . import logs, metrics
from .schemas import AskResponse, PendingChange, ToolCallInfo, Usage
from .settings import Settings, import_task3
from .roles import (DEFAULT_POLICY_DOCS, DEFAULT_ROLE, ROLE_REFUSAL, ROLES, ScopedCorpus, asks_for_test_case_text,
                    may_write, refusing_ticket_tool)
from .users import SessionStore

TASK3 = import_task3()
log = logging.getLogger("api")

from agent import pii  # noqa: E402
from agent.confirm import deny_all  # noqa: E402
from agent.limits import Limits  # noqa: E402
from agent.llm import make_model  # noqa: E402
from agent.loop import AgentResult, arun_agent  # noqa: E402
from agent.trace import Trace  # noqa: E402
from tools.build import build_registry  # noqa: E402
from tools.corpus import Corpus  # noqa: E402
from tools.corpus_tools import make_corpus_tools  # noqa: E402
from tools.mcp_tools import McpTmsStore, mcp_tools, open_server  # noqa: E402
from tools.registry import RetryPolicy, ToolRegistry  # noqa: E402
from tools.session import Session  # noqa: E402
from tools.tms import Tms  # noqa: E402


def load_config() -> dict:
    return yaml.safe_load((TASK3 / "config.yaml").read_text(encoding="utf-8"))


def load_system_prompt(version: str) -> str:
    return (TASK3 / "prompts" / f"system_{version}.md").read_text(encoding="utf-8").strip()


@dataclass
class Runtime:
    cfg: dict
    corpus: Corpus
    system_prompt: str
    limits: Limits
    trace_dir: Path | None
    model: Any = None                     # the agent's ChatModel (None in tests: they give one through dependency_overrides)
    tms: Tms | None = None
    mcp: Any = None                       # McpConnection, or None when the server did not start
    cache: AnswerCache = field(default_factory=lambda: AnswerCache(None))
    limiter: Limiter = field(default_factory=lambda: Limiter(None))   # no Redis: limited requests get 503
    jobs: JobStore = field(default_factory=lambda: JobStore(None))    # background jobs (api/jobs.py); no Redis: 503
    changes: ChangeStore = field(default_factory=lambda: ChangeStore(None))   # proposed changes (api/changes.py)
    sessions: SessionStore = field(default_factory=lambda: SessionStore(None))   # keys of UI logins (api/users.py)
    ticket_store: Any = None              # where create_test_ticket writes; None = the TMS MCP server (tests: a local Tms)
    closers: list = field(default_factory=list)
    user_roles: dict = field(default_factory=dict)        # username -> role of UI_USERS (api/roles.py)
    policy_docs: tuple = DEFAULT_POLICY_DOCS              # the documents of the `policies` role

    def role_of(self, client_id: str) -> str:
        """user:<name> -> the role of that user in UI_USERS; a key of API_KEYS -> product (CI, scripts)."""
        if client_id.startswith("user:"):
            return self.user_roles.get(client_id[5:], DEFAULT_ROLE)
        return DEFAULT_ROLE

    @cached_property
    def policy_corpus(self) -> ScopedCorpus:
        return ScopedCorpus(self.corpus, self.policy_docs)

    @property
    def prefetch_k(self) -> int | None:
        """k of the prefetch (task3-agent/config.yaml, step 2.4); None = off."""
        p = self.cfg.get("prefetch") or {}
        return int(p.get("k", 5)) if p.get("enabled") else None

    @property
    def prompt_version(self) -> str:
        return str(self.cfg.get("system_prompt", "?"))

    @cached_property
    def corpus_version(self) -> str:
        """A hash of every passage (id and text): a re-built or changed corpus is a new cache key."""
        h = hashlib.sha256()
        for cid in sorted(self.corpus.chunks):
            h.update(cid.encode("utf-8"))
            h.update(self.corpus.chunks[cid].get("text", "").encode("utf-8"))
        return h.hexdigest()

    def fingerprint(self, tools: ToolRegistry, model, role: str = DEFAULT_ROLE) -> dict:
        """Everything an answer depends on besides the question (api/cache.py). The role: users of another role search
        other documents, so they never share a cached answer."""
        m = self.cfg.get("model", {})
        fp = {"model": getattr(model, "name", "?"), "temperature": m.get("temperature"), "max_tokens": m.get("max_tokens"),
              "prompt_version": self.prompt_version, "prompt": sha(self.system_prompt), "tools": sha(tools.schemas()),
              "corpus": self.corpus_version, "limits": vars(self.limits), "prefetch": self.prefetch_k}
        if role != DEFAULT_ROLE:
            fp["role"] = role
        return fp

    def tools(self, session: Session, role: str = DEFAULT_ROLE) -> ToolRegistry:
        """The tools of one request, bound to its session. Test cases are written only through the MCP server.
        A role limited to some documents (api/roles.py) gets only the read tools of the corpus, over those documents."""
        if ROLES[role]["docs"] == "policy":
            return ToolRegistry(make_corpus_tools(self.policy_corpus, session=session) + [refusing_ticket_tool()],
                                RetryPolicy.from_config(self.cfg.get("tool_retry")))
        hidden = (self.cfg.get("mcp", {}).get("tms") or {}).get("hidden", ())
        return build_registry(self.cfg, self.corpus, self.tms, session, quiet=True,
                              extra_tools=mcp_tools(self.mcp, hidden) if self.mcp else [],
                              ticket_store=self.ticket_store or McpTmsStore(self.mcp))

    async def close(self) -> None:
        for close in reversed(self.closers):
            try:
                result = close()
                if asyncio.iscoroutine(result):
                    await result
            except Exception as e:                   # noqa: BLE001 - shutting down: report and go on
                print(f"[shutdown] {type(e).__name__}: {e}", file=sys.stderr)


async def build_runtime(settings: Settings) -> Runtime:
    """The real runtime (main server). Fails fast without a model key: a server that cannot answer should not start."""
    if not settings.model_key or settings.model_key == "your-key-here":
        raise RuntimeError("OPENROUTER_API_KEY is not set (.env in the repository root)")
    from openai import AsyncOpenAI

    cfg = load_config()
    m = cfg["model"]
    client = AsyncOpenAI(base_url=m["base_url"], api_key=settings.model_key, timeout=m.get("timeout_s", 60),
                         max_retries=0)                               # one client for the whole server
    corpus = Corpus()
    await asyncio.to_thread(corpus.warm_up)                           # search models load now, not in the first request
    await asyncio.to_thread(pii.analyzer)                             # the PII detector (spaCy models) too
    tms = Tms()
    mcp = await asyncio.to_thread(open_server, cfg, "tms", tms.path)
    redis = await connect_redis(settings.redis_url)
    rt = Runtime(cfg, corpus, load_system_prompt(cfg["system_prompt"]), Limits.from_config(cfg["limits"]),
                 settings.trace_dir, model=make_model(cfg, settings.model_key, client=client, faults=settings.model_faults), tms=tms, mcp=mcp,
                 cache=AnswerCache(redis, settings.cache_ttl_s))
    rt.limiter = Limiter(redis, settings.rate_per_minute, settings.daily_budget_usd, rt.limits.max_cost_usd)
    rt.jobs = JobStore(redis)
    rt.changes = ChangeStore(redis, settings.change_ttl_s)
    rt.sessions = SessionStore(redis, settings.session_ttl_s)
    await asyncio.to_thread(lambda: rt.corpus_version)                # hash the passages once, before the first request
    rt.closers = [client.close, tms.close] + ([lambda: asyncio.to_thread(mcp.close)] if mcp else []) + (
        [redis.aclose] if redis is not None else [])
    return rt


async def connect_redis(url: str):
    """A redis.asyncio client, or None when Redis does not answer: the server then runs without the cache (and says so)."""
    from redis.asyncio import Redis
    redis = Redis.from_url(url, socket_connect_timeout=2, socket_timeout=2)
    try:
        await redis.ping()
    except Exception as e:                                            # noqa: BLE001
        log.warning("Redis at %s does not answer (%s: %s): running without the cache", url, type(e).__name__, e)
        await redis.aclose()
        return None
    return redis


def answered_by(events: list[dict]) -> tuple[str | None, list[str]]:
    """-> (the model of the last model call of the trace, the models that failed over in this request) (step 5.1)."""
    calls = [e for e in events if e.get("event") == "model"]
    failed = sorted({m for e in calls for m in (e.get("failed_over") or [])})
    return (calls[-1].get("model") if calls else None), failed


def to_response(result: AgentResult, rt: Runtime, model, answered: str | None = None, failed_over=(),
                **extra) -> AskResponse:
    u = result.usage
    return AskResponse(
        answer=result.answer, complete=result.complete, stop_reason=result.stop_reason,
        usage=Usage(steps=u["steps"], tool_calls=u["tool_calls"], tokens_in=u["tokens_in"], tokens_out=u["tokens_out"],
                    cost_usd=u["cost_usd"], elapsed_s=u["elapsed_s"]),
        tool_calls=[ToolCallInfo(name=c["name"], ok=c["ok"], error_kind=c["error_kind"]) for c in result.tool_calls],
        run_id=result.run_id, prompt_version=rt.prompt_version, model=answered or getattr(model, "name", "?"),
        failed_over=list(failed_over),
        pending_changes=[PendingChange(**public(p)) for p in result.pending], **extra)


async def answer(rt: Runtime, model, question: str, client_id: str, on_event=None,
                 trace_id: str | None = None, job_id: str | None = None) -> AskResponse:
    """One question of one client, through the cache: a stored answer is returned without a model call; a new answer is
    stored when api/cache.py allows it. Every request has its trace, a cache hit too (event cache, hit true).
    The question is masked first (agent/pii.py, step 3.1): from here on the cache key, the jobs in Redis, the trace, the
    log and the model see only the masks."""
    t = time.perf_counter()
    question, found = await asyncio.to_thread(pii.mask, question)    # spaCy is CPU work: not on the event loop
    guard_s = round(time.perf_counter() - t, 4)
    trace = Trace(rt.trace_dir, run_id=trace_id)    # trace_id: the X-Trace-Id of the request; None (a job) = a new one
    token = logs.trace_id.set(trace.run_id)         # the log lines of this question carry its trace id
    try:
        return await _answer(rt, model, question, client_id, on_event, trace, found, guard_s, job_id)
    finally:
        metrics.record_trace(trace.events, client_id)      # step 4.2: the metrics come from the trace
        logs.trace_id.reset(token)


async def _answer(rt: Runtime, model, question: str, client_id: str, on_event, trace: Trace, found, guard_s: float,
                  job_id: str | None) -> AskResponse:
    session = Session(run_id=trace.run_id, request=question)
    role = rt.role_of(client_id)
    tools = rt.tools(session, role)
    trace.log("api", client_id=client_id, role=role, prompt_version=rt.prompt_version, stream=on_event is not None,
              job_id=job_id, guard_s=guard_s)
    if found:
        trace.log("guardrail", kind="pii", where="api", found=dict(found))
    if not may_write(role) and asks_for_test_case_text(question):
        return await _refuse_by_role(rt, trace, on_event)
    use_cache = rt.cache.redis is not None and may_use_cache(question)
    key = cache_key(question, rt.fingerprint(tools, model, role)) if use_cache else None
    if key is not None:
        hit = await rt.cache.get(key)
        if hit is not None:
            trace.log("cache", hit=True, key=key[-16:], cached_run_id=hit.get("run_id"))
            trace.log("stop", stop_reason="answered", complete=True, answer=hit.get("answer"), cached=True)
            payload = {**hit, "run_id": trace.run_id, "cached": True, "cached_run_id": hit.get("run_id"),
                       "usage": Usage(steps=0, tool_calls=0, tokens_in=0, tokens_out=0, cost_usd=0.0,
                                      elapsed_s=0.0).model_dump()}
            if on_event is not None:
                await on_event("start", {"run_id": trace.run_id, "model": payload.get("model"),
                                         "prompt_version": payload.get("prompt_version"), "cached": True})
            return AskResponse(**payload)
    result, _ = await run_question(rt, model, question, client_id, on_event, trace=trace, session=session, tools=tools)
    answered, failed = answered_by(trace.events)
    response = to_response(result, rt, model, answered, failed)
    if key is not None:
        ok, why = cacheable(result)
        if ok and failed:        # the key names the main model: an answer of a fallback is not stored under it
            ok, why = False, f"answered by a fallback model ({answered}), not by {getattr(model, 'name', '?')}"
        stored = ok and await rt.cache.put(key, response.model_dump(exclude={"cached", "cached_run_id"}))
        trace.log("cache", hit=False, key=key[-16:], stored=bool(stored), reason=why or None)
    elif rt.cache.redis is not None:
        trace.log("cache", hit=False, stored=False, reason="the request asks for a change: not read from or written to the cache")
    return response


async def _refuse_by_role(rt: Runtime, trace: Trace, on_event) -> AskResponse:
    """A test case asked by a role that may not write (api/roles.py): the refusal, no model call, no cost."""
    trace.log("guardrail", kind="role", action="refused", where="api")
    trace.log("stop", stop_reason="answered", complete=True, answer=ROLE_REFUSAL)
    if on_event is not None:
        await on_event("start", {"run_id": trace.run_id, "model": "none", "prompt_version": rt.prompt_version,
                                 "cached": False})
    return AskResponse(answer=ROLE_REFUSAL, complete=True, stop_reason="answered",
                       usage=Usage(steps=0, tool_calls=0, tokens_in=0, tokens_out=0, cost_usd=0.0, elapsed_s=0.0),
                       tool_calls=[], run_id=trace.run_id, prompt_version=rt.prompt_version, model="none",
                       failed_over=[], pending_changes=[])


async def run_question(rt: Runtime, model, question: str, client_id: str, on_event=None, trace: Trace | None = None,
                       session: Session | None = None, tools: ToolRegistry | None = None) -> tuple[AgentResult, Trace]:
    """The agent for one question. A change is not run: it is stored for the person, who approves it with a separate
    request (api/changes.py, step 3.3); without Redis it cannot be stored and is declined (deny_all).
    on_event: the events of the agent (agent/loop.py) for the SSE stream; the first one is `start` with the run id.
    A request cancelled from outside (the client of a stream went away) ends its trace with stop_reason cancelled.
    trace, session, tools: given by answer() (which already logged the request); None = made here."""
    if trace is None:
        trace = Trace(rt.trace_dir)
        trace.log("api", client_id=client_id, prompt_version=rt.prompt_version, stream=on_event is not None)
    session = session or Session(run_id=trace.run_id, request=question)
    tools = tools or rt.tools(session, rt.role_of(client_id))
    if on_event is not None:
        await on_event("start", {"run_id": trace.run_id, "model": getattr(model, "name", "?"),
                                 "prompt_version": rt.prompt_version, "cached": False})
    confirm = (ApiConfirmer(rt.changes, client_id, question, trace.run_id) if rt.changes.redis is not None
               else deny_all)
    try:
        result = await arun_agent(question, model, tools, rt.limits, rt.system_prompt, trace,
                                  confirm=confirm, on_event=on_event, prefetch=rt.prefetch_k)
    except asyncio.CancelledError:
        trace.log("stop", stop_reason="cancelled", complete=False, answer=None)
        raise
    return result, trace
