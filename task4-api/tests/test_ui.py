"""Checks of the chat UI (api/ui/): the page and its two files are served without a key, with a strict CSP; nothing else
of the disk is reachable; the page code never turns server text into HTML. No network, no model.
python tests/test_ui.py"""
import json
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from fakes import HEAD, ROOT, client_with

from agent.llm import ChatResult, ToolCall
from tools.tms import Tms

FAILED = []
UI = ROOT / "api" / "ui"
ARGS = {"requirement_ref": "remote_work_policy#0001", "title": "Remote days limit",
        "steps": ["Book 3 remote days", "Book a 4th day"], "expected": "The 4th remote day in a week is refused."}


class Model:
    """search -> propose a test case -> a final text."""
    name = "m"

    def __init__(self):
        self.script = [ChatResult(None, tool_calls=[ToolCall("s", "search_corpus", '{"query": "remote days limit"}')]),
                       ChatResult(None, tool_calls=[ToolCall("c", "create_test_ticket", json.dumps(ARGS))]),
                       ChatResult("I proposed the test case.")]

    def chat(self, messages, tools, timeout_s=None):
        return self.script.pop(0)


def rows(tms):
    return tms._db.execute("SELECT * FROM test_cases").fetchall()


def check(name, cond):
    print(("ok   " if cond else "FAIL ") + name)
    if not cond:
        FAILED.append(name)


app, c = client_with(None, tempfile.mkdtemp())
with c:
    page = c.get("/")
    csp = page.headers.get("content-security-policy", "")
    check("GET / is the page, no key needed", page.status_code == 200 and page.headers["content-type"].startswith("text/html")
          and "Requirements Assistant" in page.text)
    check("CSP: only own scripts, styles and requests; no framing, no <base>",
          all(p in csp for p in ("default-src 'none'", "script-src 'self'", "style-src 'self'", "connect-src 'self'",
                                 "frame-ancestors 'none'", "base-uri 'none'"))
          and "unsafe-inline" not in csp and "unsafe-eval" not in csp)
    check("the page: nosniff, no referrer, no framing",
          page.headers.get("x-content-type-options") == "nosniff" and page.headers.get("referrer-policy") == "no-referrer"
          and page.headers.get("x-frame-options") == "DENY")
    md = c.get("/ui/md.js")
    check("md.js: 200 as JavaScript", md.status_code == 200 and md.headers["content-type"].startswith("text/javascript"))
    js, css = c.get("/ui/app.js"), c.get("/ui/style.css")
    check("app.js and style.css: 200 with their types and the same headers",
          js.status_code == 200 and js.headers["content-type"].startswith("text/javascript")
          and css.status_code == 200 and css.headers["content-type"].startswith("text/css")
          and js.headers.get("content-security-policy") == csp)
    for path in ("/ui/index.html", "/ui/../settings.py", "/ui/%2e%2e%2fsettings.py", "/ui/users.py", "/ui/"):
        r = c.get(path)
        check(f"{path}: not served", r.status_code == 404 and "def " not in r.text)
    check("the page is not in the OpenAPI schema", "/ui/{name}" not in c.get("/openapi.json").json()["paths"])

# the code of the page (the CSP is the second line of defence; these are the first)
html, code = (UI / "index.html").read_text(), (UI / "app.js").read_text() + (UI / "md.js").read_text()
code_only = re.sub(r"//[^\n]*", "", code)                       # comments may name what is not used
check("index.html: no inline script, no inline style, no outside URL",
      not re.search(r"<script(?![^>]*\bsrc=)", html) and " style=" not in html and "<style" not in html
      and not re.search(r"(src|href)=\"https?:", html))
check("app.js: server text never becomes HTML (no innerHTML, outerHTML, insertAdjacentHTML, document.write, eval)",
      not re.search(r"innerHTML|outerHTML|insertAdjacentHTML|document\.write|\beval\(|new Function", code_only))
check("app.js: talks only to this server (no http:// or https:// URL)", not re.search(r"https?://", code_only))
check("app.js: the key is kept in sessionStorage, never localStorage or a cookie",
      "sessionStorage" in code_only and "localStorage" not in code_only and "document.cookie" not in code_only)

check("app.js: approve/reject URLs are built from the change id (encodeURIComponent), not taken from server text",
      "encodeURIComponent(ch.change_id)" in code_only and "approve_url" not in code_only and "reject_url" not in code_only)

# --- md.js: the Markdown of the model -> plain data (run in node; app.js only builds text nodes from it)
MD_CASES = r"""
const {parse} = require(process.argv[1]);
const out = {
  bold: parse("**Steps:** do it"),
  lists: parse("Intro\n- a\n- **b**\n\n2. two\n3. three"),
  html: parse("<script>alert(1)</script> **<img src=x onerror=alert(1)>** `<b>`"),
  ref: parse("Two days [remote_work_policy#0002]."),
  head: parse("### Expected\ntext\n\n\n"),
};
console.log(JSON.stringify(out));
"""
node = shutil.which("node")
if node is None:
    print("skip md.js checks: node is not installed")
else:
    run = subprocess.run([node, "-e", MD_CASES, str(UI / "md.js")], capture_output=True, text=True)
    out = json.loads(run.stdout or "{}")
    texts = json.dumps(out)
    check("md.js: **bold** is a bold part, the rest text",
          out.get("bold") == [{"t": "p", "parts": [{"t": "b", "v": "Steps:"}, {"t": "text", "v": " do it"}]}])
    lists = out.get("lists", [])
    check("md.js: '- ' items make one bulleted list, '2. ' a numbered one starting at 2, bold inside an item",
          [b["t"] for b in lists] == ["p", "ul", "gap", "ol"] and len(lists[1]["items"]) == 2
          and lists[1]["items"][1] == [{"t": "b", "v": "b"}] and lists[3]["start"] == 2 and len(lists[3]["items"]) == 2)
    check("md.js: HTML stays text (a <script>, an <img onerror> in bold, a tag in code), nothing becomes a tag",
          out.get("html") == [{"t": "p", "parts": [{"t": "text", "v": "<script>alert(1)</script> "},
                                                   {"t": "b", "v": "<img src=x onerror=alert(1)>"},
                                                   {"t": "text", "v": " "}, {"t": "code", "v": "<b>"}]}])
    check("md.js: a citation is its own part", {"t": "ref", "v": "remote_work_policy#0002"} in out.get("ref", [{}])[0].get("parts", []))
    check("md.js: a heading, and no trailing empty blocks", [b["t"] for b in out.get("head", [])] == ["h", "p"])

# --- what the page relies on: the `done` event of the stream carries the proposal; approve writes exactly it
tmp = tempfile.mkdtemp()
tms = Tms(Path(tmp) / "tms.db")
app, c = client_with(Model(), tmp, changes_ttl=900, tms=tms)
with c:
    with c.stream("POST", "/v1/ask/stream", headers=HEAD,
                  json={"question": "Create a test case for the remote days limit remote_work_policy#0001"}) as r:
        text = "".join(r.iter_text())
    done = [json.loads(b.split("data: ", 1)[1]) for b in text.split("\n\n") if b.startswith("event: done")]
    pend = done[0]["pending_changes"] if done else []
    check("stream: `done` has the proposed test case with its arguments; nothing written yet",
          len(pend) == 1 and pend[0]["args"] == ARGS and rows(tms) == [])
    answer = done[0]["answer"] if done else ""
    check("the answer ends with the code's approval note in the form app.js cuts (head + every change id)",
          bool(pend) and "Waiting for your approval" in answer and pend[0]["change_id"] in answer.split("Waiting for your approval")[-1]
          and '"Waiting for your approval"' in code and '"Очікує вашого підтвердження"' in code)
    if pend:
        ok = c.post(f"/v1/changes/{pend[0]['change_id']}/approve", headers=HEAD).json()
        check("the page's approve call writes it once: status done, a ticket, a receipt",
              ok["status"] == "done" and ok["result"]["ticket"] and ok["receipt"] and len(rows(tms)) == 1)
        again = c.post(f"/v1/changes/{pend[0]['change_id']}/approve", headers=HEAD)
        check("a second click is 404 (the page says: expired or already used)", again.status_code == 404)

print(f"\n{'FAILED: ' + str(len(FAILED)) if FAILED else 'all checks passed'}")
sys.exit(1 if FAILED else 0)
