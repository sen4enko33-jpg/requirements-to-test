"""The HTTP API over the agent of task 3:  uvicorn api.app:app  (from task4-api/)

  POST /v1/ask         {"question": "..."} -> the answer as JSON (AskResponse)
  POST /v1/ask/stream  the same question -> Server-Sent Events while the agent works, `done` = AskResponse (api/sse.py)
  GET  /health         is the server ready (no key needed)

Every /v1 request needs the header X-API-Key (settings: API_KEYS). A request that does not match the schema gets 422,
never 500; an unexpected error gets 500 with the run id only (the details go to the server log, not to the client).

The model is a dependency (get_model): the tests replace it with a scripted one through app.dependency_overrides, so
they never call the network."""
from __future__ import annotations

import hmac
import logging
from contextlib import asynccontextmanager
from typing import Awaitable, Callable

from fastapi import Depends, FastAPI, Header, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, StreamingResponse

from .runtime import Runtime, build_runtime, run_question
from .schemas import AskRequest, AskResponse, ErrorResponse, ToolCallInfo, Usage
from .settings import Settings
from .sse import event_stream

log = logging.getLogger("api")


class Unauthorized(Exception):
    pass


def create_app(settings: Settings | None = None,
               build: Callable[[Settings], Awaitable[Runtime]] = build_runtime) -> FastAPI:
    """settings: None = from the environment; build: makes the Runtime in the lifespan (tests pass a light one)."""

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        s = settings or Settings.from_env()
        if not s.api_keys:
            raise RuntimeError("API_KEYS is empty: no client could call the API (see .env.example)")
        app.state.settings = s
        app.state.runtime = await build(s)
        try:
            yield
        finally:
            await app.state.runtime.close()

    app = FastAPI(title="Requirements agent API", version="1.0", lifespan=lifespan,
                  responses={401: {"model": ErrorResponse}, 422: {"model": ErrorResponse}})

    @app.exception_handler(RequestValidationError)
    async def _invalid(request: Request, exc: RequestValidationError):
        errors = [{"loc": list(e.get("loc", [])), "msg": e.get("msg", ""), "type": e.get("type", "")} for e in exc.errors()]
        return JSONResponse(status_code=422, content={"error": "validation_error", "detail": errors})

    @app.exception_handler(Unauthorized)
    async def _unauthorized(request: Request, exc: Unauthorized):
        return JSONResponse(status_code=401, content={"error": "unauthorized", "detail": str(exc)},
                            headers={"WWW-Authenticate": "ApiKey"})

    @app.exception_handler(Exception)
    async def _crash(request: Request, exc: Exception):
        log.exception("unhandled error on %s", request.url.path)
        return JSONResponse(status_code=500, content={"error": "internal_error",
                                                      "detail": "internal error; the server log has the details"})

    @app.get("/health")
    async def health(rt: Runtime = Depends(get_runtime)) -> dict:
        return {"status": "ok", "model": getattr(rt.model, "name", None), "prompt_version": rt.prompt_version,
                "tms_mcp": rt.mcp is not None}

    @app.post("/v1/ask", response_model=AskResponse)
    async def ask(body: AskRequest, client_id: str = Depends(require_client), rt: Runtime = Depends(get_runtime),
                  model=Depends(get_model)) -> AskResponse:
        result, _ = await run_question(rt, model, body.question, client_id)
        return to_response(result, rt, model)

    @app.post("/v1/ask/stream", response_class=StreamingResponse,
              responses={200: {"content": {"text/event-stream": {}},
                               "description": "SSE: start, step, token, tool_start, tool, then done (or error)"}})
    async def ask_stream(body: AskRequest, client_id: str = Depends(require_client), rt: Runtime = Depends(get_runtime),
                         model=Depends(get_model)) -> StreamingResponse:
        """The same question as /v1/ask, answered as Server-Sent Events while the agent works. The key and the body are
        checked before the stream starts: 401 and 422 are ordinary JSON responses."""
        async def run(on_event) -> dict:
            result, _ = await run_question(rt, model, body.question, client_id, on_event=on_event)
            return to_response(result, rt, model).model_dump()

        return StreamingResponse(event_stream(run), media_type="text/event-stream",
                                 headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})

    return app


def to_response(result, rt: Runtime, model) -> AskResponse:
    u = result.usage
    return AskResponse(
        answer=result.answer, complete=result.complete, stop_reason=result.stop_reason,
        usage=Usage(steps=u["steps"], tool_calls=u["tool_calls"], tokens_in=u["tokens_in"], tokens_out=u["tokens_out"],
                    cost_usd=u["cost_usd"], elapsed_s=u["elapsed_s"]),
        tool_calls=[ToolCallInfo(name=c["name"], ok=c["ok"], error_kind=c["error_kind"]) for c in result.tool_calls],
        run_id=result.run_id, prompt_version=rt.prompt_version, model=getattr(model, "name", "?"))


# --- dependencies (module level, so the tests can override them by identity)
def get_runtime(request: Request) -> Runtime:
    return request.app.state.runtime


def get_model(rt: Runtime = Depends(get_runtime)):
    return rt.model


def require_client(request: Request, x_api_key: str | None = Header(default=None, alias="X-API-Key")) -> str:
    """-> the client_id of the key. Compared in constant time against every known key."""
    if not x_api_key:
        raise Unauthorized("missing X-API-Key header")
    found = None
    for key, client_id in request.app.state.settings.api_keys.items():
        if hmac.compare_digest(key.encode(), x_api_key.encode()):
            found = client_id
    if found is None:
        raise Unauthorized("unknown API key")
    return found


# The app for uvicorn (api.app:app). Nothing is read here: the settings and the runtime are made in the lifespan, so
# importing this module (the tests) needs no environment.
app = create_app()
