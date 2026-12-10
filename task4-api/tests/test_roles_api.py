"""Checks of the roles of UI users (api/roles.py): `product` gets every document and may propose test cases; `policies`
gets only the policy documents and the read tools, in code (not the prompt). A corpus of two documents (a policy and an
SRS), a search that applies its filters, scripted models; no network.  python tests/test_roles_api.py"""
import json
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import fakeredis

from fakes import HEAD, ROOT, client_with, fake_redis

from agent.llm import ChatResult, ToolCall
from api.roles import ROLE_REFUSAL, ScopedCorpus
from api.users import hash_password, parse_user_entries
from tools.tms import Tms

FAILED = []


def check(name, cond):
    print(("ok   " if cond else "FAIL ") + name)
    if not cond:
        FAILED.append(name)


def chunk(doc, i, text, title):
    return {"chunk_id": f"{doc}#{i:04d}", "doc_id": doc, "title": title, "section": "S", "date": "2026-01-01",
            "year": 2026, "version": "1", "text": text, "prev_id": None, "next_id": None}


POLICY = chunk("remote_work_policy", 1, "Employees may work remotely up to 2 days per week.", "Remote Work Policy")
SRS = chunk("estore", 1, "The E-Store shall have an availability of 99.999%.", "E-Store SRS")
CORPUS = ([POLICY, SRS], [{"doc_id": "remote_work_policy", "title": "Remote Work Policy", "year": 2026, "date": "2026-01-01"},
                          {"doc_id": "estore", "title": "E-Store SRS", "year": 2007, "date": "2007-01-01"}])


class Search:
    """Applies the doc_id filter like the stores of task 2 (a value or a list); records every filter it got."""

    def __init__(self):
        self.filters = []

    def search(self, query, k, mode, filters):
        self.filters.append(filters)
        want = (filters or {}).get("doc_id")
        ok = (lambda d: True) if want is None else (lambda d: d in want) if isinstance(want, list) else (lambda d: d == want)
        return [{**c, "score": 5.0} for c in (POLICY, SRS) if ok(c["doc_id"])]


class Model:
    """Plays a script of tool calls, records the tool names it was offered and the tool results it got."""
    name = "m"

    def __init__(self, *calls, final="Done."):
        self.offered, self.results = [], []
        self.script = [ChatResult(None, tool_calls=[ToolCall(f"c{i}", n, json.dumps(a))]) for i, (n, a) in enumerate(calls)]
        self.script.append(ChatResult(final))

    def chat(self, messages, tools, timeout_s=None):
        self.offered.append(sorted(t["function"]["name"] for t in tools or []))
        self.results += [m["content"] for m in messages if m.get("role") == "tool"][len(self.results):]
        return self.script.pop(0)


TICKET = {"requirement_ref": "remote_work_policy#0001", "title": "Remote days", "steps": ["Book 3 days"],
          "expected": "The 3rd day is refused."}
PW = "role test password"
H = hash_password(PW, iterations=1000)
USERS = {"qa": H, "staff": H}
ROLES = {"qa": "product", "staff": "policies"}


def login(c, name):
    return {"X-API-Key": c.post("/auth/login", json={"username": name, "password": PW}).json()["api_key"]}


def rows(tms):
    return tms._db.execute("SELECT * FROM test_cases").fetchall()


# --- UI_USERS with roles
e = parse_user_entries(f"qa:{H},staff:policies:{H}")
check("UI_USERS: name:hash is product, name:policies:hash is policies, the hash is kept whole",
      e == {"qa": ("product", H), "staff": ("policies", H)})
for bad, why in ((f"x:admin:{H}", "an unknown role"), (f"x:policies:{H}:extra", "a broken entry")):
    try:
        parse_user_entries(bad)
        check(f"UI_USERS with {why} is a configuration error", False)
    except ValueError:
        check(f"UI_USERS with {why} is a configuration error", True)
cli = subprocess.run([sys.executable, "-m", "api.users", "hash", "staff", "policies"], input="a long password\n",
                     capture_output=True, text=True, cwd=ROOT)
check("hash command with a role prints name:role:hash that UI_USERS reads back",
      cli.returncode == 0 and parse_user_entries(cli.stdout.strip()).get("staff", ("", ""))[0] == "policies")
bad_role = subprocess.run([sys.executable, "-m", "api.users", "hash", "staff", "admin"], input="a long password\n",
                          capture_output=True, text=True, cwd=ROOT)
check("hash command: an unknown role is refused", bad_role.returncode == 2 and "pbkdf2" not in bad_role.stdout)

# --- the scoped corpus itself
class FakeCorpus:
    documents = {"remote_work_policy": {}, "estore": {}}
    chunks = {POLICY["chunk_id"]: POLICY, SRS["chunk_id"]: SRS}
    retriever = Search()


sc = ScopedCorpus(FakeCorpus(), ["remote_work_policy"])
check("ScopedCorpus: only the allowed documents and chunks",
      list(sc.documents) == ["remote_work_policy"] and list(sc.chunks) == [POLICY["chunk_id"]])
check("ScopedCorpus: a search without a filter is limited to the allowed documents (a list filter, before ranking)",
      [h["doc_id"] for h in sc.retriever.search("q", 5, "hybrid_rerank", None)] == ["remote_work_policy"]
      and FakeCorpus.retriever.filters[-1] == {"doc_id": ["remote_work_policy"]})
check("ScopedCorpus: a filter on another document finds nothing and does not reach the search",
      sc.retriever.search("q", 5, "hybrid_rerank", {"doc_id": "estore"}) == []
      and FakeCorpus.retriever.filters[-1] == {"doc_id": ["remote_work_policy"]})

# --- through the API
tmp = tempfile.mkdtemp()
tms = Tms(Path(tmp) / "tms.db")
search = Search()
server = fakeredis.FakeServer()
staff_model = Model(("search_corpus", {"query": "availability"}), ("search_corpus", {"query": "availability", "doc_id": "estore"}),
                    ("get_passage", {"ref": SRS["chunk_id"]}), ("create_test_ticket", TICKET))
app, c = client_with(staff_model, tmp, retriever=search, changes_ttl=900, tms=tms, users=USERS, user_roles=ROLES,
                     policy_docs=["remote_work_policy"], corpus=CORPUS, redis=fake_redis(server))
from api.app import get_model  # noqa: E402

with c:
    staff, qa = login(c, "staff"), login(c, "qa")
    check("login says the role", c.post("/auth/login", json={"username": "staff", "password": PW}).json()["role"] == "policies"
          and c.post("/auth/login", json={"username": "qa", "password": PW}).json()["role"] == "product")

    # a wording without "test case": it reaches the model, whose create_test_ticket only refuses
    r = c.post("/v1/ask", headers=staff, json={"question": "Write a check that the E-Store availability is met"}).json()
    offered = staff_model.offered[0]
    check("policies: the model is offered the read tools and a create_test_ticket that only refuses (no TMS tool)",
          offered == ["create_test_ticket", "get_passage", "list_documents", "search_corpus"])
    res = staff_model.results
    first = json.loads(res[0]) if res else {}
    check("policies: a search sees only the policy documents",
          [x["doc_id"] for x in first.get("results", [])] == ["remote_work_policy"])
    check("policies: a search with doc_id of an SRS: unknown doc_id, as if it did not exist",
          len(res) > 1 and "unknown doc_id 'estore'" in res[1])
    check("policies: a passage of an SRS: unknown ref", len(res) > 2 and "unknown ref" in res[2])
    check("policies: create_test_ticket answers forbidden with the role refusal; nothing pending, nothing written",
          len(res) > 3 and res[3].startswith("ERROR: forbidden") and ROLE_REFUSAL in res[3]
          and r["pending_changes"] == [] and rows(tms) == [])
    bad_args = Model(("create_test_ticket", {"anything": 1}))
    app.dependency_overrides[get_model] = lambda: bad_args
    c.post("/v1/ask", headers=staff, json={"question": "Draft a check of the remote days limit"})
    check("policies: create_test_ticket with any arguments is the same refusal (no schema error to retry on)",
          bad_args.results and bad_args.results[0].startswith("ERROR: forbidden"))

    # "test case" in the question: the refusal comes from the code, the model is not called
    never = Model(("create_test_ticket", TICKET))
    app.dependency_overrides[get_model] = lambda: never
    for q in ("Create a test case for the remote days limit", "Створи тест-кейс на ліміт віддалених днів"):
        x = c.post("/v1/ask", headers=staff, json={"question": q}).json()
        check(f"policies: {q[:24]!r}... is refused in code: no model call, no cost, nothing pending",
              never.offered == [] and x["answer"] == ROLE_REFUSAL and x["complete"] is True
              and x["usage"]["cost_usd"] == 0 and x["pending_changes"] == [] and rows(tms) == [])
    with c.stream("POST", "/v1/ask/stream", headers=staff, json={"question": "Make a testcase"}) as st:
        body = "".join(st.iter_text())
    check("policies: the stream ends with the same refusal", never.offered == [] and "Your role (company policies)" in body
          and "event: done" in body)
    ticket_q = Model(final="Open a ticket in the IT portal.")
    app.dependency_overrides[get_model] = lambda: ticket_q
    c.post("/v1/ask", headers=staff, json={"question": "How do I open an IT ticket for a laptop?"})
    check("policies: 'ticket' alone is not a test case (an IT ticket goes to the model)", ticket_q.offered != [])
    lister = Model(("list_documents", {}))
    app.dependency_overrides[get_model] = lambda: lister
    c.post("/v1/ask", headers=staff, json={"question": "Which documents can you read?"})
    check("policies: list_documents lists only the policy documents",
          [d["doc_id"] for d in json.loads(lister.results[0])["documents"]] == ["remote_work_policy"])

    a = c.post("/v1/changes/" + "a" * 32 + "/approve", headers=staff)
    j = c.post("/v1/changes/" + "a" * 32 + "/reject", headers=staff)
    check("policies: approve and reject are 403 forbidden", a.status_code == j.status_code == 403
          and a.json()["error"] == "forbidden")

    qa_model = Model(("search_corpus", {"query": "remote days"}), ("create_test_ticket", TICKET))
    app.dependency_overrides[get_model] = lambda: qa_model
    q = c.post("/v1/ask", headers=qa, json={"question": "Create a test case for the remote days limit"}).json()
    check("product: every tool is offered, create_test_ticket among them", "create_test_ticket" in qa_model.offered[0])
    check("product: the search is not limited (no doc_id filter)", search.filters[-1] is None)
    check("product: the test case is proposed and waits for approval", len(q["pending_changes"]) == 1 and rows(tms) == [])
    ok = c.post(f"/v1/changes/{q['pending_changes'][0]['change_id']}/approve", headers=qa)
    check("product: approve writes it", ok.status_code == 200 and ok.json()["status"] == "done" and len(rows(tms)) == 1)

    key_model = Model(("search_corpus", {"query": "x"}))
    app.dependency_overrides[get_model] = lambda: key_model
    c.post("/v1/ask", headers=HEAD, json={"question": "What is the availability of the E-Store?"})
    check("a key of API_KEYS has the product role (every tool)", "create_test_ticket" in key_model.offered[0])

    # the cache: the same question by both roles must not share an answer
    m1 = Model(final="Policy answer.")
    app.dependency_overrides[get_model] = lambda: m1
    c.post("/v1/ask", headers=qa, json={"question": "How many remote days a week?"})
    m2 = Model(final="Policy answer, policies role.")
    app.dependency_overrides[get_model] = lambda: m2
    s2 = c.post("/v1/ask", headers=staff, json={"question": "How many remote days a week?"}).json()
    check("cache: an answer cached for product is not served to policies (the role is in the key)",
          s2["cached"] is False and m2.offered != [])
    m3 = Model(final="unused")
    app.dependency_overrides[get_model] = lambda: m3
    s3 = c.post("/v1/ask", headers=staff, json={"question": "How many remote days a week?"}).json()
    check("cache: the same role gets its own cached answer", s3["cached"] is True and m3.offered == [])

    trace = [json.loads(l) for f in sorted(Path(tmp).glob("*.jsonl")) for l in f.read_text().splitlines()]
    check("the trace has the role of the request", any(e.get("event") == "api" and e.get("role") == "policies" for e in trace))
    check("the trace has the refusal by role (guardrail role/refused)",
          any(e.get("event") == "guardrail" and e.get("kind") == "role" and e.get("action") == "refused" for e in trace))

# --- a typo in POLICY_DOCS stops the start when a policies user exists
app, c = client_with(Model(), tempfile.mkdtemp(), users=USERS, user_roles=ROLES, policy_docs=["remote_work_polcy"],
                     corpus=CORPUS)
try:
    with c:
        pass
    check("POLICY_DOCS with an unknown doc_id: the server does not start", False)
except RuntimeError as e:
    check("POLICY_DOCS with an unknown doc_id: the server does not start", "remote_work_polcy" in str(e))

print(f"\n{'FAILED: ' + str(len(FAILED)) if FAILED else 'all checks passed'}")
sys.exit(1 if FAILED else 0)
