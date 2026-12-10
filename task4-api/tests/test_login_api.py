"""Checks of the login of the chat UI (api/users.py): a username and a password -> a temporary API key of user:<name>;
limits per user, failed logins limited, nothing secret in Redis or the log. fakeredis, a scripted model; no network.
python tests/test_login_api.py"""
import io
import logging
import subprocess
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from fakes import HEAD, client_with

from agent.llm import ChatResult
from api import metrics
from api.limits import Limiter
from api.users import LOGIN_ATTEMPTS, hash_password, parse_users, verify_password

FAILED = []


def check(name, cond):
    print(("ok   " if cond else "FAIL ") + name)
    if not cond:
        FAILED.append(name)


class Model:
    name = "m"

    def chat(self, messages, tools, timeout_s=None):
        return ChatResult("Hello, ask me about the requirements.")


PW = "correct horse battery"
USERS = {"alice": hash_password(PW, iterations=1000), "bob": hash_password("bob's password", iterations=1000)}
Q = {"question": "hello there"}


def login(c, user="alice", pw=PW):
    return c.post("/auth/login", json={"username": user, "password": pw})


# --- hashes and the UI_USERS setting
h = hash_password("secret pw 1", iterations=1000)
check("a hash verifies its password and no other", verify_password("secret pw 1", h) and not verify_password("x", h))
check("the hash has no '$' (compose would read it as a variable) and no password", "$" not in h and "secret" not in h)
check("a malformed stored hash is a failed check, not a crash",
      not verify_password("a", "pbkdf2_sha256:zz:zz:zz") and not verify_password("a", "garbage"))
check("UI_USERS parses name:hash pairs", parse_users(f"alice:{h}, bob:{h}") == {"alice": h, "bob": h})
for bad, why in ((f"Alice Smith:{h}", "a name with a space"), ("alice:plain-password", "a password instead of a hash"),
                 (f"alice:{h},alice:{h}", "a repeated name")):
    try:
        parse_users(bad)
        check(f"UI_USERS with {why} is a configuration error", False)
    except ValueError:
        check(f"UI_USERS with {why} is a configuration error", True)
cli = subprocess.run([sys.executable, "-m", "api.users", "hash", "carol"], input="piped password 1\n",
                     capture_output=True, text=True, cwd=Path(__file__).resolve().parents[1])
line = cli.stdout.strip()
check("hash command with a pipe: reads the password from stdin, prints a line UI_USERS accepts, without the password",
      cli.returncode == 0 and "piped password" not in line
      and verify_password("piped password 1", parse_users(line).get("carol", "")))
short = subprocess.run([sys.executable, "-m", "api.users", "hash", "carol"], input="short\n", capture_output=True,
                       text=True, cwd=Path(__file__).resolve().parents[1])
check("hash command: a password under 8 characters is refused", short.returncode == 2 and "pbkdf2" not in short.stdout)
check("metrics: every user of the UI is one label `users`, a key of API_KEYS keeps its name",
      metrics.client_label("user:alice") == "users" and metrics.client_label("qa-team") == "qa-team")

# --- login, a key, limits per user
tmp = tempfile.mkdtemp()
app, c = client_with(Model(), tmp, users=USERS)
log_buf = io.StringIO()
handler = logging.StreamHandler(log_buf)
logging.getLogger("api").addHandler(handler)
with c:
    r = login(c)
    body = r.json()
    key = body.get("api_key", "")
    check("login: 200, a key s_..., the name and the lifetime",
          r.status_code == 200 and key.startswith("s_") and len(key) > 40 and body["username"] == "alice"
          and body["expires_in_s"] == 28800)
    a = c.post("/v1/ask", headers={"X-API-Key": key}, json=Q)
    check("the key of a login works on /v1/ask", a.status_code == 200 and a.json()["stop_reason"] == "answered")

    redis = app.state.runtime.limiter.redis
    keys = [k.decode() for k in c.portal.call(redis.keys, "*")]
    check("limits count per user (rl:user:alice:...)", any(k.startswith("rl:user:alice:") for k in keys))
    values = [c.portal.call(redis.get, k) for k in keys if c.portal.call(redis.type, k) == b"string"]
    check("Redis holds neither the key nor the password (only a hash of the key)",
          not any(key in k for k in keys) and not any(v and (key.encode() in v or PW.encode() in v) for v in values))

    second = login(c).json()["api_key"]
    check("a second login gives another key; both work", second != key
          and c.post("/v1/ask", headers={"X-API-Key": second}, json=Q).status_code == 200)

    w = login(c, pw="wrong password")
    u = login(c, user="nobody", pw="wrong password")
    check("wrong password and unknown user: the same 401",
          w.status_code == u.status_code == 401 and w.json() == u.json() and w.json()["error"] == "unauthorized")
    check("a made-up key s_... is 401", c.post("/v1/ask", headers={"X-API-Key": "s_" + "A" * 43}, json=Q).status_code == 401)
    check("a bad login body is 422 (unknown field, empty password)",
          c.post("/auth/login", json={"username": "alice", "password": PW, "admin": True}).status_code == 422
          and c.post("/auth/login", json={"username": "alice", "password": ""}).status_code == 422)

    # guessing: LOGIN_ATTEMPTS failures of one name -> 429, even with the right password; other names are not touched
    for _ in range(LOGIN_ATTEMPTS):
        login(c, user="bob", pw="guess")
    g = login(c, user="bob", pw="bob's password")
    check(f"after {LOGIN_ATTEMPTS} failed logins: 429 with Retry-After, even for the right password",
          g.status_code == 429 and g.json()["error"] == "rate_limited" and int(g.headers["Retry-After"]) > 0)
    check("the limit of failures is per username: alice still logs in", login(c).status_code == 200)
    for _ in range(LOGIN_ATTEMPTS - 1):
        login(c, pw="typo")
    login(c)
    check("a successful login resets the failures", login(c, pw="typo").status_code == 401 and login(c).status_code == 200)

    # logout
    out = c.post("/auth/logout", headers={"X-API-Key": key})
    check("logout: 204, the key stops working at once",
          out.status_code == 204 and c.post("/v1/ask", headers={"X-API-Key": key}, json=Q).status_code == 401)
    check("the other login of the same user still works",
          c.post("/v1/ask", headers={"X-API-Key": second}, json=Q).status_code == 200)
    check("logout with a key of API_KEYS: 204, the key is not changed",
          c.post("/auth/logout", headers=HEAD).status_code == 204 and c.post("/v1/ask", headers=HEAD, json=Q).status_code == 200)
    check("logout without a key: 401", c.post("/auth/logout").status_code == 401)

    # a user removed from UI_USERS: the keys of the user stop working
    app.state.settings.users = {"bob": USERS["bob"]}
    check("a user removed from UI_USERS: the key is 401",
          c.post("/v1/ask", headers={"X-API-Key": second}, json=Q).status_code == 401)
logging.getLogger("api").removeHandler(handler)
logged = log_buf.getvalue()
check("the log has the login of the user, never a password or a key",
      "login: user:alice" in logged and PW not in logged and "wrong password" not in logged and key not in logged)

# --- the key expires
tmp2 = tempfile.mkdtemp()
app, c = client_with(Model(), tmp2, users=USERS, session_ttl_s=1)
with c:
    k = login(c).json()["api_key"]
    time.sleep(1.5)
    check("the key of a login expires (SESSION_TTL_S)", c.post("/v1/ask", headers={"X-API-Key": k}, json=Q).status_code == 401)

# --- no Redis: no logins (503), the keys of API_KEYS get 503 on /v1 as before
tmp3 = tempfile.mkdtemp()
app, c = client_with(Model(), tmp3, users=USERS, limiter=lambda: Limiter(None))
with c:
    n = login(c)
    check("no Redis: login is 503, not a key that cannot be checked", n.status_code == 503)
    check("no Redis: a key s_... is 503, never let through",
          c.post("/v1/ask", headers={"X-API-Key": "s_" + "A" * 43}, json=Q).status_code == 503)

print(f"\n{'FAILED: ' + str(len(FAILED)) if FAILED else 'all checks passed'}")
sys.exit(1 if FAILED else 0)
