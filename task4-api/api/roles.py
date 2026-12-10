"""Roles of the chat UI users (UI_USERS, api/users.py): what each kind of user may search and do, enforced in code.

  product   QA engineers, product managers, developers: every document, every tool; may propose test cases (a person
            still approves each one, api/changes.py). The keys of API_KEYS (CI, scripts) have this role too.
  policies  everyone else in the company: only the policy documents (POLICY_DOCS), only the read tools of the corpus.
            No TMS tool and no create_test_ticket reach the model, so it cannot even propose a change; an approve or
            reject from such a user is 403.

The limit is not in the prompt: the tools of a request are built for its role (api/runtime.py), and the search, the
passages and the list of documents see only the allowed documents (ScopedCorpus), the prefetch too. A ref of another
document is "unknown", the same as a ref that does not exist, so the model learns nothing about it.

A request for a test case by a role that may not write is answered in code too (checked on the real model: without it
the model, told by the system prompt to use create_test_ticket and not having it, re-read the same passages until the
step limit, 14 s and $0.003 for no answer):
  - asks_for_test_case_text: an obvious request ("test case", "тест-кейс") gets ROLE_REFUSAL without a model call;
  - refusing_ticket_tool: any other wording reaches the model, which has a create_test_ticket that changes nothing and
    always answers "forbidden" with ROLE_REFUSAL, so the model has a fact to tell the user instead of a missing tool.
Standard library only at import (api/users.py imports it for the hash command)."""
from __future__ import annotations

import re

DEFAULT_ROLE = "product"
ROLES = {
    "product": {"docs": None, "writes": True},      # None: every document
    "policies": {"docs": "policy", "writes": False},
}
# The policy documents of this corpus: the remote work policy (2026 and 2023) and the wiki page about it (task 3, step 3.1)
DEFAULT_POLICY_DOCS = ("remote_work_policy", "remote_work_policy_2023", "wiki_remote_work_faq")


def may_write(role: str) -> bool:
    return bool(ROLES.get(role, {}).get("writes"))


ROLE_REFUSAL = ("Your role (company policies) cannot create test cases: this assistant answers questions about the "
                "company policies for you. Ask a QA engineer, a product manager or a developer to create the test case.")
# Narrower than ASKS_FOR_TEST_CASE of task 3: no "ticket", which a policies user means as an IT or HR ticket
TEST_CASE_RE = re.compile(r"test[\s-]?cases?|testcase|тест[\s-]?кейс", re.IGNORECASE)


def asks_for_test_case_text(question: str | None) -> bool:
    return bool(question and TEST_CASE_RE.search(question))


def refusing_ticket_tool():
    """create_test_ticket of a role that may not write: the same name, no TMS behind it, every call is refused.
    Not a side effect (nothing to confirm, nothing to store as pending); not safe (never retried)."""
    from pydantic import BaseModel, ConfigDict
    from tools.registry import Tool, ToolRefused

    class AnyArgs(BaseModel):
        model_config = ConfigDict(extra="allow")     # any arguments: a schema error would only make the model retry

    def create_test_ticket(_: AnyArgs):
        raise ToolRefused("forbidden", ROLE_REFUSAL)

    return Tool("create_test_ticket", "Create a test case in the TMS. NOT AVAILABLE for your role (company policies): "
                "every call is refused. If the user asks for a test case, tell them their role cannot create one.",
                AnyArgs, create_test_ticket, safe=False, side_effect=False)


class ScopedRetriever:
    """The search of task 2 limited to some documents: a doc_id filter becomes a list of the allowed ones (the stores of
    task 2 and 3 match lists), so the ranking happens among the allowed chunks only, not by cutting a top-k."""

    def __init__(self, base, allowed: frozenset[str]):
        self.base, self.allowed = base, allowed

    def search(self, query, k=10, mode="hybrid_rerank", filters=None):
        f = dict(filters or {})
        want = f.get("doc_id")
        if want is None:
            f["doc_id"] = sorted(self.allowed)
        else:
            asked = set(want) if isinstance(want, (list, tuple, set, frozenset)) else {want}
            keep = sorted(asked & self.allowed)
            if not keep:
                return []
            f["doc_id"] = keep
        return self.base.search(query, k, mode, f)

    def __getattr__(self, name):                 # timing and other attributes of the real retriever
        return getattr(self.base, name)


class ScopedCorpus:
    """A view of the Corpus of task 3 with only the allowed documents: what the corpus tools read (documents, chunks,
    retriever). Everything else goes to the real corpus."""

    def __init__(self, corpus, allowed):
        self.corpus, self.allowed = corpus, frozenset(allowed)
        self.documents = {d: v for d, v in corpus.documents.items() if d in self.allowed}
        self.chunks = {c: v for c, v in corpus.chunks.items() if v.get("doc_id") in self.allowed}
        self._retriever = None

    @property
    def retriever(self):
        if self._retriever is None:
            self._retriever = ScopedRetriever(self.corpus.retriever, self.allowed)
        return self._retriever

    def __getattr__(self, name):
        return getattr(self.corpus, name)
