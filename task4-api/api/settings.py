"""Settings of the API server, from the environment (.env in the repository root or in task4-api/).

  API_KEYS          comma-separated client_id:key pairs, e.g. "qa-team:3f9c...,ci:77ab...". The client_id names the client
                    in the trace and in the limits; the key is the secret it sends in X-API-Key.
  OPENROUTER_API_KEY  the key of the model (as in task 3)
  TASK3_AGENT_DIR   where the agent of task 3 is (default ../task3-agent)
  API_TRACE_DIR     one JSONL trace per request (default task4-api/traces, not in git)
  REDIS_URL         the cache, the limits and the jobs; default redis://localhost:6379/0
  CACHE_TTL_S       how long a cached answer lives (default 86400 = 24 h); 0 = no cache (the benchmark)
  RATE_LIMIT_PER_MINUTE  requests per minute per API key (default 20)
  DAILY_BUDGET_USD  money per API key per UTC day (default 1.0)
  CHANGE_TTL_S      how long a proposed change waits for the person's approval (default 900 = 15 min)
  METRICS_PORT      the port of the Prometheus metrics (default 9100, not published by compose); 0 = off
  UI_USERS          users of the chat UI, username:hash pairs (api/users.py); a login gives a key for SESSION_TTL_S
  SESSION_TTL_S     how long the key of a login lives (default 28800 = 8 h)
  POLICY_DOCS       comma-separated doc_ids the `policies` role may search (api/roles.py; default: the remote work
                    policy 2026 and 2023 and its wiki page)
"""
from __future__ import annotations

import os
import sys
from dataclasses import dataclass, field
from pathlib import Path

from dotenv import load_dotenv

from .roles import DEFAULT_POLICY_DOCS
from .users import parse_user_roles, parse_users

ROOT = Path(__file__).resolve().parents[1]
REPO = ROOT.parent


def task3_dir() -> Path:
    return Path(os.environ.get("TASK3_AGENT_DIR", REPO / "task3-agent")).resolve()


def import_task3() -> Path:
    """Put the agent of task 3 on sys.path (its packages agent/, tools/, mcp_server/ are imported as they are)."""
    d = task3_dir()
    if str(d) not in sys.path:
        sys.path.insert(0, str(d))
    return d


def parse_api_keys(text: str | None) -> dict[str, str]:
    """"id:key,id2:key2" -> {key: id}. A pair without an id, a short key or a repeated key is a configuration error."""
    keys: dict[str, str] = {}
    for pair in (text or "").split(","):
        pair = pair.strip()
        if not pair:
            continue
        client_id, sep, key = pair.partition(":")
        client_id, key = client_id.strip(), key.strip()
        if not sep or not client_id or len(key) < 16:
            raise ValueError("API_KEYS: every entry is client_id:key with a key of at least 16 characters")
        if key.startswith("change-me"):
            raise ValueError(f"API_KEYS: the key of {client_id!r} is the placeholder of .env.example; make a real one")
        if key in keys:
            raise ValueError(f"API_KEYS: the key of {client_id!r} is used twice")
        keys[key] = client_id
    return keys


@dataclass
class Settings:
    api_keys: dict[str, str] = field(default_factory=dict)      # key -> client_id
    model_key: str = ""
    model_faults: str | None = None   # MODEL_FAULTS: fake failures of the models (task3-agent/agent/failover.py), step 5.1
    trace_dir: Path = ROOT / "traces"
    redis_url: str = "redis://localhost:6379/0"
    cache_ttl_s: int = 86400
    rate_per_minute: int = 20
    daily_budget_usd: float = 1.0
    change_ttl_s: int = 900
    metrics_port: int = 0                   # off unless set (from_env: 9100): the tests make many apps
    users: dict[str, str] = field(default_factory=dict)         # username -> password hash (api/users.py)
    session_ttl_s: int = 28800
    user_roles: dict[str, str] = field(default_factory=dict)    # username -> role (api/roles.py); missing = product
    policy_docs: tuple = DEFAULT_POLICY_DOCS

    @classmethod
    def from_env(cls) -> "Settings":
        load_dotenv(ROOT / ".env")
        load_dotenv(REPO / ".env")
        return cls(api_keys=parse_api_keys(os.environ.get("API_KEYS")),
                   model_key=(os.environ.get("OPENROUTER_API_KEY") or "").strip(),
                   model_faults=os.environ.get("MODEL_FAULTS") or None,
                   trace_dir=Path(os.environ.get("API_TRACE_DIR", ROOT / "traces")),
                   redis_url=os.environ.get("REDIS_URL", "redis://localhost:6379/0"),
                   cache_ttl_s=int(os.environ.get("CACHE_TTL_S", 86400)),
                   rate_per_minute=int(os.environ.get("RATE_LIMIT_PER_MINUTE", 20)),
                   daily_budget_usd=float(os.environ.get("DAILY_BUDGET_USD", 1.0)),
                   change_ttl_s=int(os.environ.get("CHANGE_TTL_S", 900)),
                   metrics_port=int(os.environ.get("METRICS_PORT", 9100)),
                   users=parse_users(os.environ.get("UI_USERS")),
                   session_ttl_s=int(os.environ.get("SESSION_TTL_S", 28800)),
                   user_roles=parse_user_roles(os.environ.get("UI_USERS")),
                   policy_docs=tuple(d.strip() for d in os.environ.get("POLICY_DOCS", "").split(",") if d.strip())
                   or DEFAULT_POLICY_DOCS)
