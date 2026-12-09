"""Checks of human confirmation through the API (task 4, step 3.3): the agent proposes, the person approves with a
separate request, the code runs exactly the stored arguments without the model. fakeredis, a scripted model, a local
TMS file; no network, no key.  python tests/test_changes_api.py"""
import json
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from fakes import HEAD, KEY2, client_with

from agent.llm import ChatResult, ToolCall
from tools.tms import Tms

FAILED = []
HEAD2 = {"X-API-Key": KEY2}


def check(name, cond):
    print(("ok   " if cond else "FAIL ") + name)
    if not cond:
        FAILED.append(name)


REF = "remote_work_policy#0001"
ARGS = {"requirement_ref": REF, "title": "Remote days limit", "steps": ["Book 3 remote days", "Book a 4th day"],
        "expected": "The 4th remote day in a week is refused."}
Q = f"Create a test case for the remote days limit {REF}"


class Model:
    """search -> create_test_ticket (repeated `proposals` times) -> a final text that claims success."""
    name = "m"

    def __init__(self, proposals=1, args=ARGS, final="Done: test case TC-0001 was created."):
        self.seen = []
        self.script = [ChatResult(None, tool_calls=[ToolCall("s", "search_corpus", '{"query": "remote days limit"}')])]
        self.script += [ChatResult(None, tool_calls=[ToolCall(f"c{i}", "create_test_ticket", json.dumps(args))])
                        for i in range(proposals)]
        self.script.append(ChatResult(final))

    def chat(self, messages, tools, timeout_s=None):
        self.seen.append(json.dumps(messages, ensure_ascii=False))
        return self.script.pop(0)


def rows(tms):
    return tms._db.execute("SELECT * FROM test_cases").fetchall()


tmp = tempfile.mkdtemp()
tms = Tms(Path(tmp) / "tms.db")
model = Model()
app, c = client_with(model, tmp, changes_ttl=900, tms=tms)
with c:
    r = c.post("/v1/ask", headers=HEAD, json={"question": Q})
    body = r.json()
    pend = body.get("pending_changes") or []
    check("ask: 200, one pending change with exactly the arguments of the call", r.status_code == 200 and len(pend) == 1
          and pend[0]["args"] == ARGS and pend[0]["tool"] == "create_test_ticket")
    check("ask: nothing written to the TMS before the approval", rows(tms) == [])
    check("ask: the model's 'created' is followed by a note written by code: waiting, nothing changed",
          "Waiting for your approval" in body["answer"] and "nothing has changed yet" in body["answer"]
          and pend[0]["change_id"] in body["answer"])
    check("ask: the tool call is reported as pending_confirmation",
          [t["error_kind"] for t in body["tool_calls"] if t["name"] == "create_test_ticket"] == ["pending_confirmation"])
    cid = pend[0]["change_id"]
    check("ask: the model was told PENDING and never saw the change id",
          "PENDING" in model.seen[-1] and all(cid not in s for s in model.seen))
    check("ask: a 32-character id, an approve and a reject url", len(cid) == 32
          and pend[0]["approve_url"] == f"/v1/changes/{cid}/approve" and "Remote days limit" in pend[0]["preview"])

    g = c.get(f"/v1/changes/{cid}", headers=HEAD)
    check("get: the change as it will run", g.status_code == 200 and g.json()["args"] == ARGS)
    check("get: another API key gets 404, as for an unknown id", c.get(f"/v1/changes/{cid}", headers=HEAD2).status_code == 404)
    a2 = c.post(f"/v1/changes/{cid}/approve", headers=HEAD2)
    check("approve with another key: 404, nothing written, the change is still there for its owner",
          a2.status_code == 404 and rows(tms) == [] and c.get(f"/v1/changes/{cid}", headers=HEAD).status_code == 200)
    check("approve without a key: 401", c.post(f"/v1/changes/{cid}/approve").status_code == 401)
    check("a malformed id: 422", c.post("/v1/changes/../approve", headers=HEAD).status_code in (404, 422)
          and c.post("/v1/changes/short/approve", headers=HEAD).status_code == 422)

    n_calls = len(model.seen)
    a = c.post(f"/v1/changes/{cid}/approve", headers=HEAD)
    res = a.json()
    written = rows(tms)
    check("approve: 200, done, a receipt written by code", a.status_code == 200 and res["status"] == "done"
          and res["result"]["ticket"] == "TC-0001" and "created test case TC-0001" in res["receipt"])
    check("approve: the TMS has exactly the stored arguments", len(written) == 1 and written[0]["title"] == ARGS["title"]
          and json.loads(written[0]["steps"]) == ARGS["steps"] and written[0]["expected"] == ARGS["expected"])
    check("approve: no model call", len(model.seen) == n_calls)
    tr = [json.loads(l) for l in (Path(tmp) / f"{res['run_id']}.jsonl").read_text().splitlines()]
    ev = {e["event"]: e for e in tr}
    check("approve: its own trace (api with proposed_in, confirm by api, tool ok, stop approved)",
          ev["api"]["proposed_in"] == body["run_id"] and ev["confirm"]["by"] == "api" and ev["tool"]["ok"]
          and ev["stop"]["stop_reason"] == "approved")
    check("approve again: 404 (single use), still one row",
          c.post(f"/v1/changes/{cid}/approve", headers=HEAD).status_code == 404 and len(rows(tms)) == 1)

    # reject
    from api.app import get_model
    app.dependency_overrides[get_model] = lambda: Model(args={**ARGS, "title": "Remote days limit, second"})
    cid2 = c.post("/v1/ask", headers=HEAD, json={"question": Q + " (second)"}).json()["pending_changes"][0]["change_id"]
    j = c.post(f"/v1/changes/{cid2}/reject", headers=HEAD)
    check("reject: 200 rejected, nothing written", j.status_code == 200 and j.json()["status"] == "rejected"
          and len(rows(tms)) == 1)
    check("reject: the change is gone (approve 404)", c.post(f"/v1/changes/{cid2}/approve", headers=HEAD).status_code == 404)

    # the same proposal twice in one request: one change
    app.dependency_overrides[get_model] = lambda: Model(proposals=2)
    b = c.post("/v1/ask", headers=HEAD, json={"question": Q + " (third)"}).json()
    check("a repeated identical proposal is a duplicate call, one pending change",
          len(b["pending_changes"]) == 1 and [t["error_kind"] for t in b["tool_calls"] if t["name"] == "create_test_ticket"]
          == ["pending_confirmation", "duplicate_call"])

    # idempotency: two proposals of one request and requirement write one test case
    app.dependency_overrides[get_model] = lambda: Model(args={**ARGS, "title": "Remote days limit, other title"})
    again = c.post("/v1/ask", headers=HEAD, json={"question": Q + " (third)"}).json()["pending_changes"][0]["change_id"]
    first = b["pending_changes"][0]["change_id"]
    s1 = c.post(f"/v1/changes/{first}/approve", headers=HEAD).json()["status"]
    s2 = c.post(f"/v1/changes/{again}/approve", headers=HEAD).json()
    check("two approvals of the same request and requirement: done, then duplicate, one row more",
          s1 == "done" and s2["status"] == "duplicate" and "already existed" in s2["receipt"] and len(rows(tms)) == 2)

    # a plain question: the check of the tool runs before anything is stored
    app.dependency_overrides[get_model] = lambda: Model()
    p = c.post("/v1/ask", headers=HEAD, json={"question": "How many days a week can I work remotely?"}).json()
    check("a question that asks for no test case: nothing stored, not_requested",
          p["pending_changes"] == [] and [t["error_kind"] for t in p["tool_calls"] if t["name"] == "create_test_ticket"]
          == ["not_requested"])
    app.dependency_overrides[get_model] = lambda: Model(args={**ARGS, "requirement_ref": "remote_work_policy#0009"})
    p = c.post("/v1/ask", headers=HEAD, json={"question": Q + " (fourth)"}).json()
    check("a requirement the agent did not read: rejected before it is stored", p["pending_changes"] == [])

# expiry
tmp2 = tempfile.mkdtemp()
tms2 = Tms(Path(tmp2) / "tms.db")
app, c = client_with(Model(), tmp2, changes_ttl=1, tms=tms2)
with c:
    cid = c.post("/v1/ask", headers=HEAD, json={"question": Q}).json()["pending_changes"][0]["change_id"]
    time.sleep(1.5)
    check("an unapproved change expires (CHANGE_TTL_S): 404, nothing written",
          c.post(f"/v1/changes/{cid}/approve", headers=HEAD).status_code == 404 and rows(tms2) == [])

# no store (no Redis for changes): declined as before step 3.3
tmp3 = tempfile.mkdtemp()
tms3 = Tms(Path(tmp3) / "tms.db")
app, c = client_with(Model(), tmp3, tms=tms3)
with c:
    d = c.post("/v1/ask", headers=HEAD, json={"question": Q}).json()
    check("no store: declined (not_confirmed), nothing pending, nothing written",
          d["pending_changes"] == [] and rows(tms3) == []
          and [t["error_kind"] for t in d["tool_calls"] if t["name"] == "create_test_ticket"] == ["not_confirmed"])
    e = c.post("/v1/changes/" + "a" * 32 + "/approve", headers=HEAD)
    check("no store: the change endpoints answer 503 changes_unavailable",
          e.status_code == 503 and e.json()["error"] == "changes_unavailable")

print(f"\n{'FAILED: ' + str(len(FAILED)) if FAILED else 'all checks passed'}")
sys.exit(1 if FAILED else 0)
