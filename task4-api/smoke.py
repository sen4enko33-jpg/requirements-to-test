"""Smoke check of a running API (docker compose up): no model call, no money.
    python task4-api/smoke.py [base_url]        (API_KEY in the environment: one key of API_KEYS)

Checks what the container needs besides the model: it is up with its search, the TMS MCP server and a real Redis
(cache, limits, jobs), keys are required, bad bodies are 422, the limits count in Redis. Standard library only."""
import json
import os
import sys
import urllib.error
import urllib.request

BASE = (sys.argv[1] if len(sys.argv) > 1 else "http://localhost:8040").rstrip("/")
KEY = os.environ.get("API_KEY", "")
FAILED = []


def check(name, cond):
    print(("ok   " if cond else "FAIL ") + name)
    if not cond:
        FAILED.append(name)


def call(method, path, body=None, key=None):
    headers = {"Content-Type": "application/json"}
    if key:
        headers["X-API-Key"] = key
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(BASE + path, data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.status, dict(r.headers), json.loads(r.read() or b"null")
    except urllib.error.HTTPError as e:
        return e.code, dict(e.headers), json.loads(e.read() or b"null")


if not KEY:
    sys.exit("set API_KEY to one key of API_KEYS")

status, _, h = call("GET", "/health")
check(f"/health 200: {h}", status == 200 and h.get("status") == "ok")
check("Redis connected: cache and limits", h.get("cache") is True and h.get("limits") is True)
check("the TMS MCP server started in the container", h.get("tms_mcp") is True)

status, _, b = call("POST", "/v1/ask", {"question": "How many days a week can employees work remotely?"})
check("no key -> 401", status == 401 and b["error"] == "unauthorized")
status, _, b = call("POST", "/v1/ask", {"questoin": "typo"}, key=KEY)
check("bad body -> 422 validation_error", status == 422 and b["error"] == "validation_error")
status, _, b = call("POST", "/v1/jobs", {"questions": []}, key=KEY)
check("empty job -> 422", status == 422)
status, _, b = call("GET", "/v1/jobs/" + "0" * 32, key=KEY)
check("unknown job -> 404 (the job store in Redis answers)", status == 404 and b["error"] == "not_found")

print(f"\n{'FAILED: ' + str(len(FAILED)) if FAILED else 'all checks passed'}")
sys.exit(1 if FAILED else 0)
