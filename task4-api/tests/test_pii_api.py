"""Checks of personal data in the API (task 4, step 3.1): a request with personal data leaves only masks in what the model
gets, in the trace, in the jobs kept in Redis and in the server log. fakeredis, a scripted model, the real PII detector;
no network, no key.  python tests/test_pii_api.py"""
import io
import json
import logging
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import fakeredis

from fakes import HEAD, client_with
from api import logs
from api.limits import Limiter

from agent.llm import ChatResult

FAILED = []


def check(name, cond):
    print(("ok   " if cond else "FAIL ") + name)
    if not cond:
        FAILED.append(name)


Q = ("I am John Smith (john.smith@acme.com, +380 67 123 45 67, ІПН 3184710691). "
     "How many days a week can I work remotely?")
VALUES = ["John Smith", "john.smith@acme.com", "123 45 67", "3184710691"]


class Model:
    name = "m"

    def __init__(self, crash=False):
        self.seen, self.crash = [], crash

    def chat(self, messages, tools, timeout_s=None):
        self.seen.append(json.dumps(messages, ensure_ascii=False))
        if self.crash:
            raise ValueError("the provider rejected: " + messages[-1]["content"])
        return ChatResult("Up to 3 days.", tokens_in=10, tokens_out=5, cost_usd=0.0001)


def leaks(text: str) -> list[str]:
    return [v for v in VALUES if v in text]


tmp = tempfile.mkdtemp()
server = fakeredis.FakeServer()
sync = fakeredis.FakeRedis(server=server)
m = Model()
app, c = client_with(m, tmp, limiter=lambda: Limiter(fakeredis.FakeAsyncRedis(server=server), 100, 1.0, 0.02))
with c:
    r = c.post("/v1/ask", headers=HEAD, json={"question": Q})
    check("ask: 200", r.status_code == 200)
    check("model: got only the masks", leaks("".join(m.seen)) == [] and "[PERSON]" in m.seen[0] and "[IPN]" in m.seen[0])
    traces = "".join(p.read_text(encoding="utf-8") for p in Path(tmp).glob("*.jsonl"))
    check("trace: no value, a guardrail event of the API with the counts",
          leaks(traces) == [] and '"event": "guardrail"' in traces and '"where": "api"' in traces)

    r = c.post("/v1/jobs", headers=HEAD, json={"questions": [Q]})
    stored = b"".join(sync.get(k) or b"" for k in sync.keys("job:*")).decode()
    check("jobs: the job in Redis keeps only the masked question", r.status_code == 202 and stored
          and leaks(stored) == [] and "[EMAIL]" in stored)

# --- the server log: the API's handler masks messages and exceptions
stream = io.StringIO()
logs.install()
handler = next(h for h in logging.getLogger("api").handlers if getattr(h, "_pii", False))
handler.setStream(stream)
logging.getLogger("api").warning("a client wrote %s", "john.smith@acme.com, +380 67 123 45 67")
crash = Model(crash=True)
app, c = client_with(crash, tempfile.mkdtemp(), raise_server_exceptions=False)
with c:
    r = c.post("/v1/ask", headers=HEAD, json={"question": "Please call John Smith at +44 20 7946 0958 about remote work"})
out = stream.getvalue()
check("log: a message with personal data is written masked", "[EMAIL], [PHONE]" in out and leaks(out) == [])
check("log: the traceback of a crash quoting the request is masked too",
      r.status_code == 500 and "Traceback" in out and "7946 0958" not in out and "John Smith" not in out)
logs.install()
stream.truncate(0)
logging.getLogger("api").error("startup failed: API_KEYS is empty")
check("log: identifiers are not taken for names (API_KEYS)", "API_KEYS is empty" in stream.getvalue())
acc = logging.LogRecord("uvicorn.access", logging.INFO, "", 0, '%s - "%s %s HTTP/%s" %d',
                        ("1.2.3.4:5", "GET", "/v1/jobs/x?mail=a@b.example", "1.1", 404), None)
logs.PiiFilter().filter(acc)
check("log: uvicorn's access record keeps its arguments (masked one by one) and still formats",
      isinstance(acc.args, tuple) and acc.getMessage() == '1.2.3.4:5 - "GET /v1/jobs/x?mail=[EMAIL] HTTP/1.1" 404')
check("install twice: one handler", sum(getattr(h, "_pii", False) for h in logging.getLogger("api").handlers) == 1)

print(f"\n{'FAILED: ' + str(len(FAILED)) if FAILED else 'all checks passed'}")
sys.exit(1 if FAILED else 0)
