"""Cache of answers in Redis (task 4, step 1.4).

The key is a hash of everything the answer depends on, so a change of any of them is a new key and never an old answer:
  - the question after normalisation (Unicode NFKC, case, spaces, the punctuation at its end):
    "How many days?" and "  how many DAYS " are one question;
  - the model and its parameters (temperature, max_tokens);
  - the system prompt: its version AND a hash of its text (an edited file without a new version is still a new key);
  - the tools: a hash of their schemas and descriptions (a new description version, a new MCP server version);
  - the corpus: a hash of the passages (a re-built corpus is a new key);
  - the limits of a request.
The value is the AskResponse as JSON, with a TTL (default 24 h): a document edited outside the corpus hash (the corpus
is rebuilt by hand) is served stale at most this long.

What is stored: only an answer the agent finished normally (stop_reason answered, complete) in which every tool call
succeeded and every tool is a read of the static corpus (CORPUS_TOOLS). Never stored (README, "What is not cached"):
  - errors, partial answers (limits, model or tool failures, fault injection): the next request may succeed;
  - answers that used the TMS (list_test_cases, get_test_case): live data that changes with every new test case;
  - anything about a change: a request that asks for a test case is neither read from nor written to the cache, and an
    answer in which the agent tried a side-effect tool (create_test_ticket, even refused) is not stored.
Redis being down never fails a request: the cache is skipped and the error goes to the log."""
from __future__ import annotations

import hashlib
import json
import logging
import re
import unicodedata

from .settings import import_task3

import_task3()
from tools.ticket_tool import asks_for_test_case  # noqa: E402

log = logging.getLogger("api.cache")
PREFIX = "answer:v1:"
CORPUS_TOOLS = frozenset({"search_corpus", "get_passage", "list_documents"})
TRAILING = re.compile(r"[\s?!.…;,:]+$")


def normalize(question: str) -> str:
    """The form of a question in the key: same meaning, same text. Words are not changed or dropped."""
    q = unicodedata.normalize("NFKC", question).casefold()
    q = " ".join(q.split())
    return TRAILING.sub("", q)


def sha(obj) -> str:
    data = obj if isinstance(obj, (bytes, str)) else json.dumps(obj, sort_keys=True, ensure_ascii=False, default=str)
    return hashlib.sha256(data.encode("utf-8") if isinstance(data, str) else data).hexdigest()


def cache_key(question: str, fingerprint: dict) -> str:
    """fingerprint: the parts of the answer other than the question (Runtime.fingerprint)."""
    return PREFIX + sha({"q": normalize(question), **fingerprint})


def may_use_cache(question: str) -> bool:
    """A request for a change is never answered from the cache (and never stored)."""
    return not asks_for_test_case(question)


def cacheable(result) -> tuple[bool, str]:
    """-> (store it?, why not). result: the AgentResult."""
    if result.stop_reason != "answered" or not result.complete:
        return False, f"not a complete answer ({result.stop_reason})"
    for c in result.tool_calls:
        if not c["ok"]:
            return False, f"tool {c['name']} failed ({c['error_kind']})"
        if c["name"] not in CORPUS_TOOLS:
            return False, f"tool {c['name']} is not a read of the static corpus"
    return True, ""


class AnswerCache:
    """redis: a redis.asyncio client (fakeredis in the tests); None = no cache. ttl_s <= 0 turns the cache off as well
    (CACHE_TTL_S=0: the benchmark of step 2 measures the agent, not the cache)."""

    def __init__(self, redis, ttl_s: int = 86400):
        self.redis, self.ttl_s = (redis if ttl_s > 0 else None), ttl_s

    async def get(self, key: str) -> dict | None:
        if self.redis is None:
            return None
        try:
            raw = await self.redis.get(key)
        except Exception as e:                         # noqa: BLE001 - Redis down: answer without the cache
            log.warning("cache read failed, skipped: %s: %s", type(e).__name__, e)
            return None
        if raw is None:
            return None
        try:
            return json.loads(raw)
        except ValueError:
            return None

    async def put(self, key: str, payload: dict) -> bool:
        if self.redis is None:
            return False
        try:
            await self.redis.set(key, json.dumps(payload, ensure_ascii=False), ex=self.ttl_s)
            return True
        except Exception as e:                         # noqa: BLE001
            log.warning("cache write failed, skipped: %s: %s", type(e).__name__, e)
            return False
