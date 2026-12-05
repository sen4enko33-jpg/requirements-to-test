"""Server-Sent Events: the agent runs as a task, its events go through a queue to the HTTP response as they happen.

    event: start        {"run_id", "model", "prompt_version"}
    event: step         {"step"}                       a model call starts
    event: token        {"step", "text"}               a piece of the model's text
    event: tool_start   {"step", "name"}
    event: tool         {"step", "name", "ok", "error_kind"}
    event: done         the AskResponse: the final answer (with the receipt of changes, or the partial result)
    event: error        {"error": "internal_error", "detail"}   the agent crashed; nothing else follows
    : ping                                             a comment every PING_S of silence, so proxies keep the connection

Every stream ends with exactly one `done` or one `error`. The tokens of a step that ends with a tool call are the model's
note, not the answer; the answer is the `done` event (a client that shows tokens should replace them with it).

When the client goes away the response generator is closed: the agent task is cancelled, so it makes no more model calls
(they cost money) and its trace ends with stop_reason cancelled."""
from __future__ import annotations

import asyncio
import json
import logging
from typing import AsyncIterator, Awaitable, Callable

log = logging.getLogger("api")
PING_S = 15.0
_END = object()

OnEvent = Callable[[str, dict], Awaitable[None]]


def format_event(kind: str, data: dict) -> str:
    return f"event: {kind}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"


async def event_stream(run: Callable[[OnEvent], Awaitable[dict]], ping_s: float = PING_S) -> AsyncIterator[str]:
    """run(on_event) runs the agent, calls on_event for its events and returns the payload of the `done` event."""
    queue: asyncio.Queue = asyncio.Queue()

    async def on_event(kind: str, data: dict) -> None:
        await queue.put((kind, data))

    async def work() -> None:
        try:
            await queue.put(("done", await run(on_event)))
        except asyncio.CancelledError:
            raise
        except Exception:                                        # noqa: BLE001 - reported to the client as an event
            log.exception("the agent failed inside a stream")
            await queue.put(("error", {"error": "internal_error",
                                       "detail": "internal error; the server log has the details"}))
        finally:
            queue.put_nowait(_END)

    task = asyncio.create_task(work())
    try:
        while True:
            try:
                item = await asyncio.wait_for(queue.get(), ping_s)
            except TimeoutError:
                yield ": ping\n\n"
                continue
            if item is _END:
                break
            yield format_event(*item)
    finally:
        if not task.done():                                      # the client went away before the end
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
