"""What the API tests share: a light Runtime with a one-passage corpus (no Chroma, no reranker, no MCP server), the test
keys, and an app whose model is replaced through dependency_overrides."""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import fakeredis
from fastapi.testclient import TestClient

from api.app import create_app, get_model
from api.cache import AnswerCache
from api.changes import ChangeStore
from api.jobs import JobStore
from api.limits import Limiter
from api.runtime import Runtime, load_config
from api.settings import Settings
from api.users import SessionStore

from agent.limits import Limits
from tools.corpus import Corpus

KEY, KEY2 = "k" * 32, "z" * 32
HEAD = {"X-API-Key": KEY}

CHUNKS = [{"chunk_id": "remote_work_policy#0001", "doc_id": "remote_work_policy", "title": "Remote Work Policy",
           "section": "Eligibility", "date": "2026-01-01", "year": 2026, "version": "2.0",
           "text": "Employees may work remotely up to 3 days per week.", "prev_id": None, "next_id": None}]
DOCS = [{"doc_id": "remote_work_policy", "title": "Remote Work Policy", "year": 2026, "date": "2026-01-01"}]


class FakeRetriever:
    def search(self, query, k, mode, filters):
        return [{**CHUNKS[0], "score": 5.0}]


def light_build(trace_dir, redis=None, retriever=None, limiter=None, jobs=None, changes_ttl=None, tms=None,
                corpus=None):
    """redis: a function that makes the Redis client of the cache, called inside the app's event loop (fake_redis(server));
    None = no cache. retriever: replaces the fake search. limiter: a function -> Limiter, called inside the loop;
    None = generous limits on a fakeredis of their own (the tests of other features never hit them).
    jobs: a function(limiter) -> JobStore; None = jobs in the Redis of the limiter.
    changes_ttl: proposed changes kept this long in the Redis of the limiter (step 3.3); None = no store, changes
    declined. tms: where create_test_ticket writes (a local Tms). corpus: (chunks, documents) instead of the one passage."""
    async def build(settings: Settings) -> Runtime:
        chunks, docs = corpus or (CHUNKS, DOCS)
        corpus_ = Corpus(chunks=chunks, documents=docs, retriever=retriever or FakeRetriever())
        lim = limiter() if limiter else Limiter(fake_redis(fakeredis.FakeServer())(), per_minute=10_000, daily_usd=100.0,
                                                reserve_usd=0.02)
        cfg = {**load_config(), "prefetch": {"enabled": False}}   # the scripted models expect only their own calls
        return Runtime(cfg, corpus_, "system prompt", Limits(max_steps=5, request_timeout_s=30, tool_timeout_s=5),
                       Path(trace_dir), model=None, tms=None, mcp=None,
                       cache=AnswerCache(redis() if redis else None, 600), limiter=lim,
                       jobs=jobs(lim) if jobs else JobStore(lim.redis),
                       changes=ChangeStore(lim.redis, changes_ttl) if changes_ttl else ChangeStore(None),
                       ticket_store=tms, sessions=SessionStore(lim.redis, settings.session_ttl_s))
    return build


def fake_redis(server):
    """A factory of fakeredis clients on one in-memory server: the data outlives the app (and its event loop)."""
    return lambda: fakeredis.FakeAsyncRedis(server=server)


def client_with(model, trace_dir, redis=None, retriever=None, limiter=None, jobs=None, changes_ttl=None, tms=None,
                users=None, session_ttl_s=28800, user_roles=None, policy_docs=None, corpus=None, **kw):
    extra = {"policy_docs": tuple(policy_docs)} if policy_docs else {}
    app = create_app(Settings(api_keys={KEY: "qa-team", KEY2: "ci"}, users=users or {}, session_ttl_s=session_ttl_s,
                              user_roles=user_roles or {}, **extra),
                     build=light_build(trace_dir, redis, retriever, limiter, jobs, changes_ttl, tms, corpus))
    app.dependency_overrides[get_model] = lambda: model
    return app, TestClient(app, **kw)
