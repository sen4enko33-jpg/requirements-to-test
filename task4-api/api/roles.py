"""Roles of the chat UI users (UI_USERS, api/users.py): what each kind of user may search and do, enforced in code.

  product   QA engineers, product managers, developers: every document, every tool; may propose test cases (a person
            still approves each one, api/changes.py). The keys of API_KEYS (CI, scripts) have this role too.
  policies  everyone else in the company: only the policy documents (POLICY_DOCS), only the read tools of the corpus.
            No TMS tool and no create_test_ticket reach the model, so it cannot even propose a change; an approve or
            reject from such a user is 403.

The limit is not in the prompt: the tools of a request are built for its role (api/runtime.py), and the search, the
passages and the list of documents see only the allowed documents (ScopedCorpus), the prefetch too. A ref of another
document is "unknown", the same as a ref that does not exist, so the model learns nothing about it.
Standard library only (api/users.py imports it for the hash command)."""
from __future__ import annotations

DEFAULT_ROLE = "product"
ROLES = {
    "product": {"docs": None, "writes": True},      # None: every document
    "policies": {"docs": "policy", "writes": False},
}
# The policy documents of this corpus: the remote work policy (2026 and 2023) and the wiki page about it (task 3, step 3.1)
DEFAULT_POLICY_DOCS = ("remote_work_policy", "remote_work_policy_2023", "wiki_remote_work_faq")


def may_write(role: str) -> bool:
    return bool(ROLES.get(role, {}).get("writes"))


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
