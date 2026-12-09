"""Checks of tracing in the API (task 4, step 4.1): one trace id per request in the X-Trace-Id header, the run_id of
the answer, the name of the trace file and every log line of the request; the stages and their times in the trace; the
timeline of api/trace_view.py. fakeredis, a scripted model; no network, no key.  python tests/test_tracing_api.py"""
import io
import json
import logging
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from fakes import HEAD, client_with
from api import logs
from api.trace_view import load, render

from agent.llm import ChatResult, ToolCall
from tools.tms import Tms

FAILED = []


def check(name, cond):
    print(("ok   " if cond else "FAIL ") + name)
    if not cond:
        FAILED.append(name)


class Model:
    """search -> answer, on every request; the first model call says it was retried after a 429 of the provider."""
    name = "m"

    def __init__(self):
        self.n = 0

    def chat(self, messages, tools, timeout_s=None):
        self.n += 1
        if messages[-1]["role"] == "user":
            return ChatResult(None, tool_calls=[ToolCall("s", "search_corpus", '{"query": "remote days"}')],
                              tokens_in=100, tokens_out=10, cost_usd=0.0002, latency_s=0.01, attempts=2,
                              attempt_errors=["http_429"])
        if "test case" in json.dumps(messages[1]):
            return ChatResult(None, tool_calls=[ToolCall("c", "create_test_ticket", json.dumps(
                {"requirement_ref": "remote_work_policy#0001", "title": "Remote days limit",
                 "steps": ["Book 4 remote days"], "expected": "The 4th day is refused."}))])
        return ChatResult("Up to 3 days [remote_work_policy#0001].", tokens_in=150, tokens_out=12, cost_usd=0.0003,
                          latency_s=0.01)


ID = r"^\d{8}-\d{6}-[0-9a-f]{6}$"
stream = io.StringIO()
tmp = tempfile.mkdtemp()
app, c = client_with(Model(), tmp, changes_ttl=900, tms=Tms(Path(tmp) / "tms.db"))
with c:
    logs.install()
    handler = logging.StreamHandler(stream)
    handler.setFormatter(logging.Formatter(logs.FORMAT))
    handler.addFilter(logs.PiiFilter())
    logging.getLogger("api").addHandler(handler)

    r = c.post("/v1/ask", headers=HEAD, json={"question": "How many days a week can I work remotely?"})
    tid = r.headers.get("X-Trace-Id", "")
    import re
    check("ask: X-Trace-Id is a run id and equals the run_id of the answer",
          re.match(ID, tid) is not None and r.json()["run_id"] == tid)
    path = Path(tmp) / f"{tid}.jsonl"
    events = load(tid, Path(tmp))
    check("ask: the trace file is named by it, every event carries it",
          path.exists() and {e["run_id"] for e in events} == {tid})
    kinds = [e["event"] for e in events]
    check("ask: the trace has the stages: api, start, model, tool, stop",
          {"api", "start", "model", "tool", "stop"} <= set(kinds))
    api_ev, start = events[kinds.index("api")], events[kinds.index("start")]
    tool = events[kinds.index("tool")]
    model = events[kinds.index("model")]
    stop = events[kinds.index("stop")]
    check("ask: guardrail times at the entry of the API and of the agent (guard_s)",
          api_ev["guard_s"] >= 0 and start["guard_s"] >= 0)
    check("ask: the search call has the time of the guardrails on its result (the fake search has no stages of its own)",
          0 <= tool["stages"]["guard_s"] < 1 and tool["latency_s"] >= 0)
    check("ask: the model event has tokens, cost and the 429 the provider answered first",
          model["tokens_in"] == 100 and model["cost_usd"] == 0.0002 and model["attempt_errors"] == ["http_429"])
    check("ask: the stop has the totals (tokens, cost)", stop["tokens_in"] == 250 and abs(stop["cost_usd"] - 0.0005) < 1e-9)
    out = stream.getvalue()
    check("log: the lines of the request carry its trace id, ending with the access line",
          f"[{tid}]: POST /v1/ask 200" in out)

    r2 = c.post("/v1/ask", headers=HEAD, json={"question": "And how many in 2023?"})
    check("two requests: two trace ids", r2.headers["X-Trace-Id"] != tid and r2.json()["run_id"] == r2.headers["X-Trace-Id"])
    check("an error response has its trace id too (401)", re.match(ID, c.post("/v1/ask", json={"question": "x y z"})
                                                                   .headers.get("X-Trace-Id", "")) is not None)

    with c.stream("POST", "/v1/ask/stream", headers=HEAD, json={"question": "How many remote days, streamed?"}) as s:
        sid = s.headers.get("X-Trace-Id")
        body = "".join(s.iter_text())
    start_ev = json.loads(body.split("event: start\ndata: ", 1)[1].split("\n", 1)[0])
    check("stream: X-Trace-Id equals the run_id of the start event", sid and start_ev["run_id"] == sid)

    j = c.post("/v1/jobs", headers=HEAD, json={"questions": ["Remote days one?", "Remote days two?"]}).json()
    for _ in range(50):
        st = c.get(j["status_url"], headers=HEAD).json()
        if st["status"] == "done":
            break
        time.sleep(0.1)
    ids = [it["response"]["run_id"] for it in st["items"]]
    jev = [load(i, Path(tmp))[0] for i in ids]
    check("jobs: every question has its own trace, linked to the job (job_id in the api event)",
          len(set(ids)) == 2 and all(e["job_id"] == j["job_id"] for e in jev))

    p = c.post("/v1/ask", headers=HEAD, json={"question": "Create a test case for the remote days limit"}).json()
    cid = p["pending_changes"][0]["change_id"]
    a = c.post(f"/v1/changes/{cid}/approve", headers=HEAD)
    check("approve: X-Trace-Id equals the run_id of the approval, whose trace points to the proposal",
          a.json()["run_id"] == a.headers["X-Trace-Id"]
          and load(a.headers["X-Trace-Id"], Path(tmp))[0]["proposed_in"] == p["run_id"])

    view = render(events)
    check("trace_view: the timeline has every stage, tokens, cost, the retry and the time by stage",
          f"trace {tid}" in view and "model, step 1" in view and "tool search_corpus" in view and "100/10" in view
          and "retried after http_429" in view and "time by stage" in view and "stop: answered" in view)

print(f"\n{'FAILED: ' + str(len(FAILED)) if FAILED else 'all checks passed'}")
sys.exit(1 if FAILED else 0)
