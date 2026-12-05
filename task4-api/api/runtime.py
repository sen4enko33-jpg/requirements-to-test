"""What the server makes once, in its lifespan, and shares between requests; and one request of the agent.

Made once (slow or holding connections): the config of task 3, the AsyncOpenAI client of the model, the corpus with its
search models (loaded before the first request), the TMS file and the connection to the TMS MCP server.
Made per request (cheap, must not leak between users): the Session (which passages this request has seen, the user's
message for the idempotency key), the tool registry bound to it, the trace, the limits."""
from __future__ import annotations

import asyncio
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from .settings import Settings, import_task3

TASK3 = import_task3()

from agent.confirm import deny_all  # noqa: E402
from agent.limits import Limits  # noqa: E402
from agent.llm import make_model  # noqa: E402
from agent.loop import AgentResult, arun_agent  # noqa: E402
from agent.trace import Trace  # noqa: E402
from tools.build import build_registry  # noqa: E402
from tools.corpus import Corpus  # noqa: E402
from tools.mcp_tools import McpTmsStore, mcp_tools, open_server  # noqa: E402
from tools.registry import ToolRegistry  # noqa: E402
from tools.session import Session  # noqa: E402
from tools.tms import Tms  # noqa: E402


def load_config() -> dict:
    return yaml.safe_load((TASK3 / "config.yaml").read_text(encoding="utf-8"))


def load_system_prompt(version: str) -> str:
    return (TASK3 / "prompts" / f"system_{version}.md").read_text(encoding="utf-8").strip()


@dataclass
class Runtime:
    cfg: dict
    corpus: Corpus
    system_prompt: str
    limits: Limits
    trace_dir: Path | None
    model: Any = None                     # the agent's ChatModel (None in tests: they give one through dependency_overrides)
    tms: Tms | None = None
    mcp: Any = None                       # McpConnection, or None when the server did not start
    closers: list = field(default_factory=list)

    @property
    def prompt_version(self) -> str:
        return str(self.cfg.get("system_prompt", "?"))

    def tools(self, session: Session) -> ToolRegistry:
        """The tools of one request, bound to its session. Test cases are written only through the MCP server."""
        hidden = (self.cfg.get("mcp", {}).get("tms") or {}).get("hidden", ())
        return build_registry(self.cfg, self.corpus, self.tms, session, quiet=True,
                              extra_tools=mcp_tools(self.mcp, hidden) if self.mcp else [],
                              ticket_store=McpTmsStore(self.mcp))

    async def close(self) -> None:
        for close in reversed(self.closers):
            try:
                result = close()
                if asyncio.iscoroutine(result):
                    await result
            except Exception as e:                   # noqa: BLE001 - shutting down: report and go on
                print(f"[shutdown] {type(e).__name__}: {e}", file=sys.stderr)


async def build_runtime(settings: Settings) -> Runtime:
    """The real runtime (main server). Fails fast without a model key: a server that cannot answer should not start."""
    if not settings.model_key or settings.model_key == "your-key-here":
        raise RuntimeError("OPENROUTER_API_KEY is not set (.env in the repository root)")
    from openai import AsyncOpenAI

    cfg = load_config()
    m = cfg["model"]
    client = AsyncOpenAI(base_url=m["base_url"], api_key=settings.model_key, timeout=m.get("timeout_s", 60),
                         max_retries=0)                               # one client for the whole server
    corpus = Corpus()
    await asyncio.to_thread(corpus.warm_up)                           # search models load now, not in the first request
    tms = Tms()
    mcp = await asyncio.to_thread(open_server, cfg, "tms", tms.path)
    rt = Runtime(cfg, corpus, load_system_prompt(cfg["system_prompt"]), Limits.from_config(cfg["limits"]),
                 settings.trace_dir, model=make_model(cfg, settings.model_key, client=client), tms=tms, mcp=mcp)
    rt.closers = [client.close, tms.close] + ([lambda: asyncio.to_thread(mcp.close)] if mcp else [])
    return rt


async def run_question(rt: Runtime, model, question: str, client_id: str, on_event=None) -> tuple[AgentResult, Trace]:
    """One question of one client. Changes are declined (deny_all): a person confirming them through the API is step 3.
    on_event: the events of the agent (agent/loop.py) for the SSE stream; the first one is `start` with the run id.
    A request cancelled from outside (the client of a stream went away) ends its trace with stop_reason cancelled."""
    trace = Trace(rt.trace_dir)
    session = Session(run_id=trace.run_id, request=question)
    trace.log("api", client_id=client_id, prompt_version=rt.prompt_version, stream=on_event is not None)
    if on_event is not None:
        await on_event("start", {"run_id": trace.run_id, "model": getattr(model, "name", "?"),
                                 "prompt_version": rt.prompt_version})
    try:
        result = await arun_agent(question, model, rt.tools(session), rt.limits, rt.system_prompt, trace,
                                  confirm=deny_all, on_event=on_event)
    except asyncio.CancelledError:
        trace.log("stop", stop_reason="cancelled", complete=False, answer=None)
        raise
    return result, trace
