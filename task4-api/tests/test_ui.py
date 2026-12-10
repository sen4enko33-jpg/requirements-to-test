"""Checks of the chat UI (api/ui/): the page and its two files are served without a key, with a strict CSP; nothing else
of the disk is reachable; the page code never turns server text into HTML. No network, no model.
python tests/test_ui.py"""
import re
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from fakes import ROOT, client_with

FAILED = []
UI = ROOT / "api" / "ui"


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
html, code = (UI / "index.html").read_text(), (UI / "app.js").read_text()
code_only = re.sub(r"//[^\n]*", "", code)                       # comments may name what is not used
check("index.html: no inline script, no inline style, no outside URL",
      not re.search(r"<script(?![^>]*\bsrc=)", html) and " style=" not in html and "<style" not in html
      and not re.search(r"(src|href)=\"https?:", html))
check("app.js: server text never becomes HTML (no innerHTML, outerHTML, insertAdjacentHTML, document.write, eval)",
      not re.search(r"innerHTML|outerHTML|insertAdjacentHTML|document\.write|\beval\(|new Function", code_only))
check("app.js: talks only to this server (no http:// or https:// URL)", not re.search(r"https?://", code_only))
check("app.js: the key is kept in sessionStorage, never localStorage or a cookie",
      "sessionStorage" in code_only and "localStorage" not in code_only and "document.cookie" not in code_only)

print(f"\n{'FAILED: ' + str(len(FAILED)) if FAILED else 'all checks passed'}")
sys.exit(1 if FAILED else 0)
