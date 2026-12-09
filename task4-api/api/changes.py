"""Human confirmation of changes through the API (task 4, step 3.3).

The agent cannot change anything in one request any more than in task 3: a side-effect tool (create_test_ticket) runs
only after a person said yes to exactly its arguments. In the terminal the person answers y/N on the spot; over HTTP
nobody is waiting on the line, so the confirmation is split in two requests:

  1. POST /v1/ask "create a test case for ..."  The agent calls create_test_ticket. The checks of the tool run first
     (the user asked for a test case, the requirement was read in this request: tools/ticket_tool.py). Then ApiConfirmer
     stores the call in Redis under a random change_id and the tool does NOT run; the model is told the change waits
     (agent/loop.py, PENDING). The response lists it in pending_changes, and the answer ends with a note written by code.
  2. POST /v1/changes/{id}/approve  (or /reject)  The code runs the stored arguments, exactly, without the model:
     nothing the model or a document writes after step 1 can change what is approved.

The change_id is a secret of 24 random bytes, single use (GETDEL: two approvals at once run it once), lives CHANGE_TTL_S
(default 15 min) and belongs to the API key that proposed it: another key gets 404, as for an unknown id. The write
keeps the idempotency key of task 3 (the user's request + the requirement), so approving two proposals of the same test
case writes it once. Without Redis nothing can be stored: changes are declined, as before step 3.3."""
from __future__ import annotations

import asyncio
import json
import secrets
from datetime import datetime, timedelta, timezone

from . import metrics
from .settings import import_task3

import_task3()
from agent.confirm import Decision, preview  # noqa: E402
from agent.loop import receipt  # noqa: E402
from agent.trace import Trace  # noqa: E402
from tools.session import Session  # noqa: E402

PREFIX = "change:"
ID_PATTERN = r"^[A-Za-z0-9_-]{32}$"


def _now() -> datetime:
    return datetime.now(timezone.utc)


class ChangeStore:
    def __init__(self, redis, ttl_s: int = 900):
        self.redis, self.ttl_s = redis, ttl_s

    async def propose(self, client_id: str, tool: str, args: dict, request: str, run_id: str) -> dict:
        change_id = secrets.token_urlsafe(24)                       # 32 characters
        expires = (_now() + timedelta(seconds=self.ttl_s)).replace(microsecond=0)
        rec = {"change_id": change_id, "client_id": client_id, "tool": tool, "args": args, "request": request,
               "run_id": run_id, "created_at": _now().replace(microsecond=0).isoformat(),
               "expires_at": expires.isoformat()}
        await self.redis.set(PREFIX + change_id, json.dumps(rec, ensure_ascii=False), ex=self.ttl_s)
        return rec

    async def get(self, change_id: str, client_id: str) -> dict | None:
        """The change of this key; None for an unknown, expired, decided one, or one of another key."""
        raw = await self.redis.get(PREFIX + change_id)
        rec = json.loads(raw) if raw else None
        return rec if rec and rec.get("client_id") == client_id else None

    async def take(self, change_id: str, client_id: str) -> dict | None:
        """Removes the change and returns it, once: of two requests at the same moment only one gets it."""
        if await self.get(change_id, client_id) is None:            # another key's change is not touched
            return None
        raw = await self.redis.getdel(PREFIX + change_id)
        return json.loads(raw) if raw else None


class ApiConfirmer:
    """The confirmer of one API request (agent/confirm.py): stores the call, the tool does not run now."""

    def __init__(self, store: ChangeStore, client_id: str, request: str, run_id: str):
        self.store, self.client_id, self.request, self.run_id = store, client_id, request, run_id

    async def __call__(self, tool: str, args: dict) -> Decision:
        rec = await self.store.propose(self.client_id, tool, args, self.request, self.run_id)
        return Decision(False, "api", "stored for the person's approval",
                        pending={"change_id": rec["change_id"], "expires_at": rec["expires_at"]})


def public(rec: dict) -> dict:
    """What the client sees of a stored change (no client_id)."""
    cid = rec["change_id"]
    return {"change_id": cid, "tool": rec["tool"], "args": rec["args"], "preview": preview(rec["tool"], rec["args"]),
            "expires_at": rec["expires_at"], "approve_url": f"/v1/changes/{cid}/approve",
            "reject_url": f"/v1/changes/{cid}/reject"}


async def execute(rt, rec: dict, client_id: str, trace_id: str | None = None) -> dict:
    """Runs the approved change: the stored arguments, through the same tool and checks as in the agent, no model.
    Its own trace (events api, confirm, tool, stop) links to the request that proposed it (proposed_in)."""
    trace = Trace(rt.trace_dir, run_id=trace_id)
    trace.log("api", client_id=client_id, action="approve", change_id=rec["change_id"][:8], proposed_in=rec["run_id"])
    trace.log("confirm", name=rec["tool"], args=rec["args"], approved=True, by="api", note="approved by the person")
    ref = rec["args"].get("requirement_ref")
    # the requirement was checked as read when the change was proposed; the request is the one the person made
    session = Session(run_id=trace.run_id, request=rec["request"], seen_refs={ref} if ref else set())
    tools = rt.tools(session)
    out = await asyncio.to_thread(tools.execute, rec["tool"], json.dumps(rec["args"], ensure_ascii=False),
                                  rt.limits.tool_timeout_s)
    trace.log("tool", name=rec["tool"], arguments=rec["args"], ok=out.ok, error_kind=out.error_kind,
              attempts=out.attempts, result=out.content, latency_s=round(out.latency_s, 3))
    ran = out.attempts > 0
    rec_text = receipt([{"name": rec["tool"], "args": rec["args"], "ok": out.ok, "error_kind": out.error_kind,
                         "content": out.content}], rec["request"]) if ran else ""
    result = {}
    if out.ok:
        try:
            result = json.loads(out.content)
        except ValueError:
            result = {}
    status = ("duplicate" if result.get("duplicate") else "done") if out.ok else ("unknown" if ran else "failed")
    trace.log("stop", stop_reason="approved", complete=out.ok, answer=rec_text or out.content, receipt=rec_text or None)
    metrics.record_trace(trace.events, client_id)
    metrics.change_decided(status)
    return {"change_id": rec["change_id"], "status": status, "tool": rec["tool"], "result": result or None,
            "error_kind": out.error_kind, "error": None if out.ok else out.content, "receipt": rec_text or None,
            "run_id": trace.run_id}
