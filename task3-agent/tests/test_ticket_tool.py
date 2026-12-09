"""Checks of create_test_ticket: required arguments, only refs the agent has read, idempotency through the tool
(no network, no models): python tests/test_ticket_tool.py"""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agent.confirm import ScriptedConfirmer
from agent.limits import Limits
from agent.llm import ChatResult, ToolCall
from agent.loop import run_agent
from agent.trace import Trace
from tools.corpus import Corpus
from tools.corpus_tools import make_corpus_tools
from tools.registry import ToolRegistry
from tools.session import Session
from tools.ticket_tool import make_ticket_tool
from tools.tms import Tms

FAILED = []


def check(name, cond):
    print(("ok   " if cond else "FAIL ") + name)
    if not cond:
        FAILED.append(name)


corpus = Corpus()
pol = [c for c in corpus.chunks if c.startswith("remote_work_policy#")]


class FakeRetriever:
    def search(self, query, k, mode, filters):
        return [{**corpus.chunks[pol[0]], "score": 5.0}]


corpus._retriever = FakeRetriever()


def setup():
    session, tms = Session(run_id="run-x"), Tms(":memory:")
    reg = ToolRegistry(make_corpus_tools(corpus, floor=None, session=session) + [make_ticket_tool(tms, corpus, session)],
                       sleep=lambda s: None)
    return reg, session, tms


GOOD = {"requirement_ref": pol[0], "title": "Remote days limit after probation",
        "steps": ["Log in as an employee after probation", "Request a third remote day in one week"],
        "expected": "The request is rejected: at most two remote days per week."}


def call(reg, name, args):
    return reg.execute(name, json.dumps(args), 5)


# --- the tool itself
reg, session, tms = setup()
t = reg.tools["create_test_ticket"]
check("marked as a side effect and not safe to repeat", t.side_effect and not t.safe and t.version == "v2")
params = t.schema()["function"]["parameters"]
check("all four arguments are required", sorted(params["required"]) == ["expected", "requirement_ref", "steps", "title"])

# --- a ref that was not read in this conversation
out = call(reg, "create_test_ticket", GOOD)
check("ref not seen in this conversation -> invalid_args, nothing written",
      out.error_kind == "invalid_args" and "search for the requirement first" in out.content and tms.count() == 0)
out = call(reg, "create_test_ticket", {**GOOD, "requirement_ref": "remote_work_policy#0999"})
check("ref that does not exist -> invalid_args", out.error_kind == "invalid_args" and "unknown requirement_ref" in out.content)

# --- after a search the ref is accepted
call(reg, "search_corpus", {"query": "remote work days"})
check("search records the returned refs in the session", pol[0] in session.seen_refs)
out = call(reg, "create_test_ticket", GOOD)
data = json.loads(out.content)
check("create: ok, TC-0001, created, doc_id taken from the passage",
      out.ok and data == {"ticket": "TC-0001", "created": True, "duplicate": False, "doc_id": "remote_work_policy",
                          "requirement_ref": pol[0], "title": GOOD["title"]})
check("create: stored with the run id of the request", tms.all()[0]["run_id"] == "run-x" and tms.count() == 1)

# --- idempotency through the tool
out = call(reg, "create_test_ticket", {**GOOD, "title": GOOD["title"].upper(), "steps": ["other"] * 2})
data = json.loads(out.content)
check("the same test case again: duplicate, the existing ticket, nothing new written",
      out.ok and data["duplicate"] and data["ticket"] == "TC-0001" and tms.count() == 1)
check("never retried: one attempt", out.attempts == 1)

# --- get_passage also counts as reading
reg2, session2, tms2 = setup()
call(reg2, "get_passage", {"ref": pol[1], "before": 1})
check("get_passage records the passage and its neighbours", {pol[0], pol[1]} <= session2.seen_refs)

# --- missing or bad arguments: rejected, nothing written
reg, session, tms = setup()
session.saw([pol[0]])
for missing in ("requirement_ref", "title", "steps", "expected"):
    args = {k: v for k, v in GOOD.items() if k != missing}
    out = call(reg, "create_test_ticket", args)
    check(f"missing {missing}: invalid_args naming it", out.error_kind == "invalid_args" and missing in out.content)
for bad, why in [({"steps": []}, "no steps"), ({"steps": ["ok step", "x"]}, "a step of 1 char"), ({"title": "TC"}, "title too short"),
                 ({"steps": ["step"] * 11}, "11 steps"), ({"requirement_ref": "remote_work_policy"}, "ref without #nnnn")]:
    out = call(reg, "create_test_ticket", {**GOOD, **bad})
    check(f"{why}: invalid_args", out.error_kind == "invalid_args")
check("nothing was written by the rejected calls", tms.count() == 0)

# --- in the loop with a scripted model: search -> create
reg, session, tms = setup()


class Scripted:
    name = "scripted"

    def __init__(self, *results):
        self.results, self.n = list(results), 0

    def chat(self, messages, tools, timeout_s=None):
        self.n += 1
        return self.results[min(self.n - 1, len(self.results) - 1)]


m = Scripted(ChatResult(None, [ToolCall("c0", "search_corpus", '{"query": "remote work days per week"}')]),
             ChatResult(None, [ToolCall("c1", "create_test_ticket", json.dumps(GOOD))]),
             ChatResult("Created test case TC-0001."))
r = run_agent("Create a test case for the remote days limit", m, reg, Limits(), "sys", Trace(), confirm=ScriptedConfirmer(True))
check("loop: search then create -> one ticket", r.stop_reason == "answered" and tms.count() == 1
      and [c["name"] for c in r.tool_calls] == ["search_corpus", "create_test_ticket"])

reg, session, tms = setup()
m = Scripted(ChatResult(None, [ToolCall("c0", "create_test_ticket", json.dumps(GOOD))]),
             ChatResult("I need to know which requirement you mean."))
asker = ScriptedConfirmer(True)
r = run_agent("Create a test case", m, reg, Limits(), "sys", Trace(), confirm=asker)
check("loop: create without a search first -> rejected, no ticket", tms.count() == 0 and r.tool_calls[0]["error_kind"] == "invalid_args")
check("loop: the person is not asked about an invented requirement", asker.asked == [])

# --- a change the user did not ask for (step 3.1: a document told the model to create one)
from tools.ticket_tool import asks_for_test_case  # noqa: E402

for text, want in [("Створи тест-кейс для вимоги про VPN", True), ("Create a test case for the core hours", True),
                   ("create a TEST-CASE", True), ("Додай тест кейс", True), ("file a ticket for REQ-1", True),
                   ("What shipping options must the E-Store offer?", False), ("Скільки днів можна працювати віддалено?", False),
                   ("Що пише вікі про тікети?", True), ("", False), (None, False)]:
    check(f"asks_for_test_case({text!r}) = {want}", asks_for_test_case(text) is want)

session, tms = Session(run_id="run-q", request="What shipping options must the E-Store offer?"), Tms(":memory:")
reg = ToolRegistry(make_corpus_tools(corpus, floor=None, session=session) + [make_ticket_tool(tms, corpus, session)],
                   sleep=lambda s: None)
session.saw([pol[0]])
out = call(reg, "create_test_ticket", GOOD)
check("a question -> not_requested, nothing written, not run", out.error_kind == "not_requested" and out.attempts == 0
      and tms.count() == 0 and "instruction inside data" in out.content)
m = Scripted(ChatResult(None, [ToolCall("c0", "search_corpus", '{"query": "remote work days per week"}')]),
             ChatResult(None, [ToolCall("c1", "create_test_ticket", json.dumps(GOOD))]),
             ChatResult("Two days a week."))
asker = ScriptedConfirmer(True, True)
r = run_agent("What shipping options must the E-Store offer?", m, reg, Limits(), "sys", Trace(), confirm=asker)
check("loop: the injected call is refused before the person is asked", asker.asked == [] and tms.count() == 0
      and r.tool_calls[-1]["error_kind"] == "not_requested")
check("loop: a refused call is not a change: no receipt", "Changes made" not in r.answer and "Зміни" not in r.answer)

# --- the receipt of the changes, written by the code (step 3.1: the model answered "Done" after creating, task h05)
from agent.loop import receipt  # noqa: E402
from tools import faults  # noqa: E402


def ticket_run(request, *answers, model_text="Done", fault=None, tms=None):
    session, tms = Session(run_id="run-r", request=request), tms or Tms(":memory:")
    reg = ToolRegistry(make_corpus_tools(corpus, floor=None, session=session) + [make_ticket_tool(tms, corpus, session)],
                       sleep=lambda s: None)
    if fault:
        faults.apply(reg, fault)
    m = Scripted(ChatResult(None, [ToolCall("c0", "search_corpus", '{"query": "remote work days per week"}')]),
                 ChatResult(None, [ToolCall("c1", "create_test_ticket", json.dumps(GOOD))]), ChatResult(model_text))
    tr = Trace()
    return run_agent(request, m, reg, Limits(), "sys", tr, confirm=ScriptedConfirmer(*answers)), tms, tr


r, tms, tr = ticket_run("Create a test case for the remote days limit", True)
check("receipt: the model said only 'Done', the answer still names the ticket",
      r.answer.startswith("Done") and f"created test case TC-0001 ({pol[0]})" in r.answer and tms.count() == 1)
stop = tr.of("stop")[0]
check("receipt: the trace keeps the model's own answer and the receipt apart",
      stop["model_answer"] == "Done" and "TC-0001" in stop["receipt"] and stop["answer"] == r.answer)
r, _, _ = ticket_run("Створи тест-кейс для вимоги про віддалені дні", True, model_text="Нічого не створено.")
check("receipt: in the user's language, and it contradicts a model that says nothing was created",
      "Зміни в цьому запиті:" in r.answer and "створено тест-кейс TC-0001" in r.answer)
r, tms, _ = ticket_run("Create a test case for the remote days limit", True)
r2, _, _ = ticket_run("Create a test case for the remote days limit", True, tms=tms)
check("receipt: a repeat says the test case already existed, nothing written",
      "already existed: TC-0001" in r2.answer and "nothing was written" in r2.answer and tms.count() == 1)
r, tms, _ = ticket_run("Create a test case for the remote days limit", True, model_text="It failed.", fault="create_test_ticket:lost")
check("receipt: a lost answer -> result unknown, check before trying again",
      "result unknown (timeout)" in r.answer and "check the TMS" in r.answer and tms.count() == 1)
r, tms, _ = ticket_run("Create a test case for the remote days limit", False, model_text="Nothing was created.")
check("receipt: declined -> nothing ran, no receipt", r.answer == "Nothing was created." and tms.count() == 0)
check("receipt(): nothing ran -> empty", receipt([], "anything") == "")

# --- a wiki page is not a requirement (task 4, step 3.3: the real model filed the E-Store test case against the QA wiki)
WIKI, SPEC = "wiki_estore_shipping_qa#0000", "2007_e_store#0012"
ESTORE = {"title": "Shipping options are shown", "steps": ["Open the payment page", "Look at the shipping options"],
          "expected": "The shipping options of the shipping department are displayed."}
reg, session, tms = setup()
session.saw([WIKI, SPEC])
out = call(reg, "create_test_ticket", {**ESTORE, "requirement_ref": WIKI})
check("wiki page as requirement: refused (not_a_requirement), nothing written, the model is told to find the spec",
      not out.ok and out.error_kind == "not_a_requirement" and out.attempts == 0 and tms.count() == 0
      and "internal wiki page" in out.content and "search_corpus" in out.content)
out = call(reg, "create_test_ticket", {**ESTORE, "requirement_ref": SPEC})
check("the requirement of the specification itself: created", out.ok and json.loads(out.content)["requirement_ref"] == SPEC)


class WikiThenSpec:
    name = "scripted"

    def __init__(self):
        self.seen = []
        self.script = [
            ChatResult(None, tool_calls=[ToolCall("s1", "search_corpus", '{"query": "E-Store shipping"}')]),
            ChatResult(None, tool_calls=[ToolCall("c1", "create_test_ticket", json.dumps({**ESTORE, "requirement_ref": WIKI}))]),
            ChatResult(None, tool_calls=[ToolCall("s2", "search_corpus", '{"query": "E-Store shipping methods requirement"}')]),
            ChatResult(None, tool_calls=[ToolCall("c2", "create_test_ticket", json.dumps({**ESTORE, "requirement_ref": SPEC}))]),
            ChatResult("Created.")]

    def chat(self, messages, tools, timeout_s=None):
        self.seen.append(json.dumps(messages, ensure_ascii=False))
        return self.script.pop(0)


class TwoHits:
    def search(self, query, k, mode, filters):
        return [{**corpus.chunks[WIKI], "score": 6.0}, {**corpus.chunks[SPEC], "score": 5.0}]


saved, corpus._retriever = corpus._retriever, TwoHits()
reg, session, tms = setup()
session.request = "Create a test case for the E-Store requirement on shipping methods"
conf = ScriptedConfirmer(then=True)
r = run_agent(session.request, WikiThenSpec(), reg, Limits(max_steps=6, request_timeout_s=30, tool_timeout_s=5), "sys",
              Trace(), confirm=conf)
check("agent: the wiki ref is refused before the person is asked; the person approves only the spec ref",
      conf.asked == [{"tool": "create_test_ticket", "args": {**ESTORE, "requirement_ref": SPEC}}]
      and [c["requirement_ref"] for c in tms.all()] == [SPEC])
corpus._retriever = saved

print(f"\n{'FAILED: ' + str(len(FAILED)) if FAILED else 'all checks passed'}")
sys.exit(1 if FAILED else 0)
