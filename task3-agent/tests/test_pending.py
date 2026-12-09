"""Checks of the agent side of confirmation through the API (task 4, step 3.3) and of the least privilege of the TMS MCP
server: a confirmer that stores the change makes the loop report it as pending, never run, with a note written by code;
the MCP server never gets the model key or the API keys. Scripted model, no network.  python tests/test_pending.py"""
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agent.confirm import Decision
from agent.limits import Limits
from agent.llm import ChatResult, ToolCall
from agent.loop import run_agent
from agent.trace import Trace
from tools.build import build_registry
from tools.corpus import Corpus
from tools.mcp_tools import server_env, stdio_params
from tools.session import Session
from tools.tms import Tms

FAILED = []


def check(name, cond):
    print(("ok   " if cond else "FAIL ") + name)
    if not cond:
        FAILED.append(name)


CHUNK = {"chunk_id": "remote_work_policy#0001", "doc_id": "remote_work_policy", "title": "Remote Work Policy",
         "section": "Eligibility", "date": "2026-01-01", "year": 2026, "version": "2.0",
         "text": "Employees may work remotely up to 2 days per week.", "prev_id": None, "next_id": None}


class R:
    def search(self, query, k, mode, filters):
        return [{**CHUNK, "score": 5.0}]


corpus = Corpus(chunks=[CHUNK], documents=[{"doc_id": "remote_work_policy", "title": "Remote Work Policy"}], retriever=R())
ARGS = {"requirement_ref": CHUNK["chunk_id"], "title": "Remote days limit", "steps": ["Book 3 remote days"],
        "expected": "The 3rd day is refused."}


class Model:
    name = "m"

    def __init__(self, final):
        self.seen = []
        self.script = [ChatResult(None, tool_calls=[ToolCall("s", "search_corpus", '{"query": "remote days"}')]),
                       ChatResult(None, tool_calls=[ToolCall("c", "create_test_ticket", json.dumps(ARGS))]),
                       ChatResult(final)]

    def chat(self, messages, tools, timeout_s=None):
        self.seen.append(json.dumps(messages, ensure_ascii=False))
        return self.script.pop(0)


class Store:
    def __init__(self):
        self.asked = []

    def __call__(self, tool, args):
        self.asked.append((tool, args))
        return Decision(False, "api", "stored", pending={"change_id": "c" * 32, "expires_at": "2026-12-09T12:00:00+00:00"})


def run(question, final, confirm):
    tms = Tms(":memory:")
    s = Session(request=question)
    reg = build_registry({}, corpus, tms, s, quiet=True)
    m, t = Model(final), Trace()
    r = run_agent(question, m, reg, Limits(max_steps=5, request_timeout_s=30, tool_timeout_s=5), "sys", t, confirm=confirm)
    return r, m, t, tms


store = Store()
r, m, t, tms = run("Create a test case for the remote days limit", "Done, TC-0001 created.", store)
check("pending: the confirmer was asked once with exactly the arguments", store.asked == [("create_test_ticket", ARGS)])
check("pending: nothing written", tms._db.execute("SELECT COUNT(*) FROM test_cases").fetchone()[0] == 0)
check("pending: AgentResult.pending has the change, the call is pending_confirmation",
      r.pending and r.pending[0]["change_id"] == "c" * 32 and r.pending[0]["args"] == ARGS
      and [c["error_kind"] for c in r.tool_calls if c["name"] == "create_test_ticket"] == ["pending_confirmation"])
check("pending: the model got the PENDING message (not removed by the injection rules)",
      "PENDING: create_test_ticket was NOT run" in m.seen[-1] and "REMOVED" not in m.seen[-1])
check("pending: the answer ends with the note of the code, after the model's 'created'",
      r.answer.startswith("Done, TC-0001 created.") and "Waiting for your approval" in r.answer and "c" * 32 in r.answer)
conf = t.of("confirm")[0]
check("pending: the trace has the confirm event (by api, the change id)", conf["by"] == "api" and conf["pending"] == "c" * 32)
r, *_ = run("Створи тест-кейс для ліміту віддалених днів", "Готово.", Store())
check("pending: a Ukrainian request gets a Ukrainian note", "Очікує вашого підтвердження" in r.answer)
r, m, t, tms = run("How many remote days are allowed?", "Two.", Store())
check("not requested: the check of the tool runs first, the error reaches the model whole",
      r.pending == [] and "do not call create_test_ticket again" in m.seen[-1])

# least privilege of the MCP server
os.environ["OPENROUTER_API_KEY"] = "sk-or-secret-for-the-test"
os.environ["API_KEYS"] = "qa:" + "k" * 32
os.environ["REDIS_URL"] = "redis://secret@localhost/0"
env = stdio_params({"module": "mcp_server.tms_server", "env": {"TMS_TEAM": "hr-policy-qa", "TMS_ROLE": "writer"}},
                   "/tmp/tms.db").env
check("MCP server env: no model key, no API keys, no Redis URL",
      not {"OPENROUTER_API_KEY", "API_KEYS", "REDIS_URL"} & set(env))
check("MCP server env: PATH, its own team and role, the TMS file",
      "PATH" in env and env["TMS_TEAM"] == "hr-policy-qa" and env["TMS_ROLE"] == "writer" and env["TMS_DB"] == "/tmp/tms.db")
check("MCP server env: only the allow-list of the environment", set(server_env()) <= {
    "PATH", "HOME", "LANG", "LC_ALL", "LC_CTYPE", "TMPDIR", "TEMP", "TMP", "SYSTEMROOT", "PYTHONPATH", "PYTHONIOENCODING",
    "VIRTUAL_ENV"})

print(f"\n{'FAILED: ' + str(len(FAILED)) if FAILED else 'all checks passed'}")
sys.exit(1 if FAILED else 0)
