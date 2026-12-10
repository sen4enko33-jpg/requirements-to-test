"""Users of the chat UI: a username and a password -> a temporary API key (a session) that works on every /v1 route.

  UI_USERS        comma-separated username:hash or username:role:hash entries; the line is made by
                  python3 -m api.users hash <username> [role]   (from task4-api/; asks the password twice, prints it;
                  with a pipe it reads the password from the first line of stdin)
                  role (api/roles.py): product (default: requirements + test cases) or policies (company policies only)
  SESSION_TTL_S   how long the key of a login lives (default 28800 = 8 h)

Only a hash of the password is kept (PBKDF2-SHA256, 600 000 iterations, a random salt), in a form without "$" so that
compose does not read it as a variable. The key of a login is random (32 bytes); Redis keeps only its SHA-256, so a
copy of Redis gives no working key. A logged-in user is the client `user:<name>`: the limits and the daily budget of
api/limits.py count per user, across logins; the metrics show all users as one label (api/metrics.py), so no name
reaches them.

Guessing passwords: at most LOGIN_ATTEMPTS failed logins per username in LOGIN_WINDOW_S, then 429 (also for the right
password). An unknown username and a wrong password give the same 401 and take the same time (a dummy hash is checked).
Standard library only, so the hash command runs with any Python 3."""
from __future__ import annotations

import hashlib
import hmac
import re
import secrets
import sys
import time

ALGO = "pbkdf2_sha256"
ITERATIONS = 600_000
USER_PREFIX = "user:"
TOKEN_PREFIX = "s_"
LOGIN_ATTEMPTS = 5
LOGIN_WINDOW_S = 900
NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_.-]{0,31}$")


def hash_password(password: str, iterations: int = ITERATIONS, salt: bytes | None = None) -> str:
    salt = salt or secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, iterations)
    return f"{ALGO}:{iterations}:{salt.hex()}:{digest.hex()}"


def verify_password(password: str, stored: str) -> bool:
    try:
        algo, iterations, salt, digest = stored.split(":")
        if algo != ALGO:
            return False
        got = hashlib.pbkdf2_hmac("sha256", password.encode(), bytes.fromhex(salt), int(iterations))
    except ValueError:
        return False
    return hmac.compare_digest(got.hex(), digest)


_DUMMY = hash_password("not a password", salt=b"\0" * 16)     # checked for an unknown user: the same time as a real one


def check_login(users: dict[str, str], username: str, password: str) -> bool:
    """True when the user exists and the password is right; the work is the same either way."""
    stored = users.get(username)
    ok = verify_password(password, stored or _DUMMY)
    return ok and stored is not None


def parse_user_entries(text: str | None) -> dict[str, tuple[str, str]]:
    """"alice:pbkdf2_sha256:...,bob:policies:pbkdf2_sha256:..." -> {username: (role, hash)}; no role = product.
    A bad name, an unknown role, a hash in another form or a repeated name is a configuration error (the server does not
    start), never a user who silently cannot log in or gets other rights than meant."""
    from .roles import DEFAULT_ROLE, ROLES
    users: dict[str, tuple[str, str]] = {}
    for pair in (text or "").split(","):
        pair = pair.strip()
        if not pair:
            continue
        name, _, rest = pair.partition(":")
        name = name.strip()
        if not NAME_RE.match(name):
            raise ValueError(f"UI_USERS: {name!r} is not a username (a-z, 0-9, '_', '.', '-'; up to 32)")
        parts = rest.strip().split(":")
        role = DEFAULT_ROLE
        if len(parts) == 5:
            role, parts = parts[0], parts[1:]
            if role not in ROLES:
                raise ValueError(f"UI_USERS: the role {role!r} of {name!r} is not one of {', '.join(ROLES)}")
        if len(parts) != 4 or parts[0] != ALGO or not parts[1].isdigit():
            raise ValueError(f"UI_USERS: the hash of {name!r} is not one made by `python3 -m api.users hash`")
        if name in users:
            raise ValueError(f"UI_USERS: {name!r} is listed twice")
        users[name] = (role, ":".join(parts))
    return users


def parse_users(text: str | None) -> dict[str, str]:
    """{username: hash} of UI_USERS (parse_user_entries)."""
    return {n: h for n, (_, h) in parse_user_entries(text).items()}


def parse_user_roles(text: str | None) -> dict[str, str]:
    """{username: role} of UI_USERS (parse_user_entries)."""
    return {n: r for n, (r, _) in parse_user_entries(text).items()}


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


class TooManyAttempts(Exception):
    def __init__(self, retry_after_s: int):
        super().__init__("too many failed logins")
        self.retry_after_s = max(1, int(retry_after_s))


class SessionStore:
    """The keys of logins and the counters of failed logins, in Redis (None: login and its keys get 503)."""

    def __init__(self, redis, ttl_s: int = 28800, clock=time.time):
        self.redis, self.ttl_s, self.clock = redis, ttl_s, clock

    async def create(self, username: str) -> tuple[str, int]:
        """-> (the new key, its lifetime in seconds)."""
        token = TOKEN_PREFIX + secrets.token_urlsafe(32)
        await self.redis.set(f"session:{_sha(token)}", username, ex=self.ttl_s)
        return token, self.ttl_s

    async def user_of(self, token: str) -> str | None:
        name = await self.redis.get(f"session:{_sha(token)}")
        return name.decode() if isinstance(name, bytes) else name

    async def drop(self, token: str) -> None:
        await self.redis.delete(f"session:{_sha(token)}")

    def _fail_key(self, username: str) -> str:
        return f"login_fail:{_sha(username)}"     # what was typed as a name may be a password: only its hash is stored

    async def check_attempts(self, username: str) -> None:
        """Before the password is checked: 429 once the failures of this name reached the limit."""
        key = self._fail_key(username)
        n = int(await self.redis.get(key) or 0)
        if n >= LOGIN_ATTEMPTS:
            ttl = await self.redis.ttl(key)
            raise TooManyAttempts(ttl if ttl and ttl > 0 else LOGIN_WINDOW_S)

    async def failed(self, username: str) -> None:
        key = self._fail_key(username)
        async with self.redis.pipeline(transaction=True) as p:   # INCR and EXPIRE together: never a counter without TTL
            p.incr(key)
            p.expire(key, LOGIN_WINDOW_S, nx=True)
            await p.execute()

    async def succeeded(self, username: str) -> None:
        await self.redis.delete(self._fail_key(username))


def main(argv: list[str]) -> int:
    import getpass
    from .roles import DEFAULT_ROLE, ROLES
    if len(argv) not in (3, 4) or argv[1] != "hash":
        print(f"usage: python3 -m api.users hash <username> [{'|'.join(ROLES)}]   -> prints the entry for UI_USERS in .env")
        return 2
    name = argv[2]
    role = argv[3] if len(argv) == 4 else DEFAULT_ROLE
    if role not in ROLES:
        print(f"{role!r} is not a role: {', '.join(ROLES)}")
        return 2
    if not NAME_RE.match(name):
        print(f"{name!r} is not a username (a-z, 0-9, '_', '.', '-'; up to 32)")
        return 2
    if sys.stdin.isatty():
        pw = getpass.getpass("password: ")
        again = getpass.getpass("again: ")
    else:   # piped (a terminal where the hidden prompt gets no input, or a script): the first line is the password
        pw = sys.stdin.readline().rstrip("\r\n")
        again = pw
    if len(pw) < 8:
        print("the password needs at least 8 characters")
        return 2
    if again != pw:
        print("the passwords differ")
        return 2
    print(f"{name}:{hash_password(pw)}" if role == DEFAULT_ROLE else f"{name}:{role}:{hash_password(pw)}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
