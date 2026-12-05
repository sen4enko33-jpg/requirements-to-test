"""What the API tests share: a light Runtime with a one-passage corpus (no Chroma, no reranker, no MCP server), the test
keys, and an app whose model is replaced through dependency_overrides."""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from fastapi.testclient import TestClient

from api.app import create_app, get_model
from api.cache import AnswerCache
from api.runtime import Runtime, load_config
from api.settings import Settings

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


def light_build(trace_dir, redis=None, retriever=None):
    """redis: a function that makes the Redis client of the cache, called inside the app's event loop (fake_redis(server));
    None = no cache. retriever: replaces the fake search."""
    async def build(settings: Settings) -> Runtime:
        corpus = Corpus(chunks=CHUNKS, documents=DOCS, retriever=retriever or FakeRetriever())
        return Runtime(load_config(), corpus, "system prompt", Limits(max_steps=5, request_timeout_s=30, tool_timeout_s=5),
                       Path(trace_dir), model=None, tms=None, mcp=None,
                       cache=AnswerCache(redis() if redis else None, 600))
    return build


def fake_redis(server):
    """A factory of fakeredis clients on one in-memory server: the data outlives the app (and its event loop)."""
    import fakeredis
    return lambda: fakeredis.FakeAsyncRedis(server=server)


def client_with(model, trace_dir, redis=None, retriever=None, **kw):
    app = create_app(Settings(api_keys={KEY: "qa-team", KEY2: "ci"}), build=light_build(trace_dir, redis, retriever))
    app.dependency_overrides[get_model] = lambda: model
    return app, TestClient(app, **kw)
