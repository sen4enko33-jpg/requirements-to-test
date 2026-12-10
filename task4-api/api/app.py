"""The HTTP API over the agent of task 3:  uvicorn api.app:app  (from task4-api/)

  POST /v1/ask         {"question": "..."} -> the answer as JSON (AskResponse)
  POST /v1/ask/stream  the same question -> Server-Sent Events while the agent works, `done` = AskResponse (api/sse.py)
  POST /v1/jobs        {"questions": [...]} -> 202 + job_id; answered in the background (api/jobs.py)
  GET  /v1/jobs/{id}   the state of a job and its answers
  GET  /v1/changes/{id}          a change the agent proposed (pending_changes of an answer), as it will run
  POST /v1/changes/{id}/approve  the person approves: the code runs exactly the stored arguments (api/changes.py)
  POST /v1/changes/{id}/reject   the person refuses: the change is dropped, nothing is written
  POST /auth/login     {"username", "password"} -> a temporary API key of that user (api/users.py)
  POST /auth/logout    the key of a login stops working
  GET  /health         is the server ready (no key needed)
  GET  /               the chat UI (api/ui/: login, then questions through /v1/ask/stream); no key needed for the page

Every /v1 request needs the header X-API-Key (settings: API_KEYS, or the key of a login) and is counted against the limits of its key
(api/limits.py: requests per minute, USD per day -> 429 with Retry-After; Redis down -> 503). A request that does not
match the schema gets 422, never 500; an unexpected error gets 500 without details (they go to the server log).

The model is a dependency (get_model): the tests replace it with a scripted one through app.dependency_overrides, so
they never call the network."""
from __future__ import annotations

import asyncio
import hmac
import logging
import time
from contextlib import asynccontextmanager
from pathlib import Path as FsPath
from typing import Awaitable, Callable

from fastapi import BackgroundTasks, Depends, FastAPI, Header, Path, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse

from . import changes, logs, metrics
from .jobs import run_job
from .limits import LimitExceeded, LimitsUnavailable
from .runtime import Runtime, answer, build_runtime
from .schemas import (AskRequest, AskResponse, ChangeResult, ErrorResponse, JobAccepted, JobRequest, JobStatus,
                      LoginRequest, LoginResponse, PendingChange)
from .settings import Settings
from .sse import event_stream
from .roles import may_write
from .users import TOKEN_PREFIX, USER_PREFIX, TooManyAttempts, check_login
from agent.trace import Trace  # noqa: E402 (api.runtime put task 3 on the path)

log = logging.getLogger("api")


class Unauthorized(Exception):
    pass


class NotFound(Exception):
    pass


class Forbidden(Exception):
    pass


class ChangesUnavailable(Exception):
    pass


MODEL_RETRY_AFTER_S = 30

# The chat UI: four files, served as they are. The CSP lets the page load only its own script and style and talk only
# to this server; no inline script, no outside source, no framing. With the page writing server text only as text
# (api/ui/app.js), a document with an injected <script> cannot run anything in the browser.
UI_DIR = FsPath(__file__).resolve().parent / "ui"
UI_FILES = {"app.js": "text/javascript; charset=utf-8", "md.js": "text/javascript; charset=utf-8",
            "style.css": "text/css; charset=utf-8"}
UI_HEADERS = {
    "Content-Security-Policy": "default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; "
                               "img-src 'self'; base-uri 'none'; form-action 'self'; frame-ancestors 'none'",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "X-Frame-Options": "DENY",
    "Cache-Control": "no-cache",
}


class ModelUnavailable(Exception):
    """No model answered (the main one and its fallbacks, step 5.1): 503 with Retry-After, not a 200 with no answer."""

    def __init__(self, run_id: str):
        super().__init__(run_id)
        self.run_id = run_id


def create_app(settings: Settings | None = None,
               build: Callable[[Settings], Awaitable[Runtime]] = build_runtime) -> FastAPI:
    """settings: None = from the environment; build: makes the Runtime in the lifespan (tests pass a light one)."""

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        logs.install()                                   # the server log is masked too (api/logs.py, step 3.1)
        s = settings or Settings.from_env()
        if not s.api_keys and not s.users:
            raise RuntimeError("API_KEYS and UI_USERS are empty: no client could call the API (see .env.example)")
        app.state.settings = s
        app.state.runtime = await build(s)
        rt = app.state.runtime
        rt.user_roles, rt.policy_docs = dict(s.user_roles), tuple(s.policy_docs)
        if "policies" in rt.user_roles.values():                 # a typo in POLICY_DOCS would leave them nothing
            missing = [d for d in rt.policy_docs if d not in rt.corpus.documents]
            if missing:
                raise RuntimeError(f"POLICY_DOCS: unknown doc_ids {missing}")
        await app.state.runtime.jobs.recover()        # jobs cut by the last stop -> interrupted (api/jobs.py)
        metrics.BUDGET_DAILY.set(s.daily_budget_usd)
        served = metrics.serve(s.metrics_port) if s.metrics_port else None   # step 4.2: its own internal port
        try:
            yield
        finally:
            if served:
                served[0].shutdown()
            await app.state.runtime.close()

    app = FastAPI(title="Requirements agent API", version="1.0", lifespan=lifespan,
                  responses={401: {"model": ErrorResponse}, 422: {"model": ErrorResponse}})

    @app.middleware("http")
    async def trace_ids(request: Request, call_next):
        """Every request gets its trace id (step 4.1): the X-Trace-Id header, the run_id and the trace file of the agent,
        and the id in every log line of the request, ending with one access line (method, path, status, seconds)."""
        tid = Trace.new_id()
        request.state.trace_id = tid
        token = logs.trace_id.set(tid)
        start, status = time.perf_counter(), 500
        metrics.IN_FLIGHT.inc()
        try:
            response = await call_next(request)
            status = response.status_code
            response.headers["X-Trace-Id"] = tid
            return response
        finally:
            took = time.perf_counter() - start            # a stream: the time to its headers, its answer is in the trace
            route = metrics.route_of(request)
            metrics.IN_FLIGHT.dec()
            metrics.HTTP_REQUESTS.labels(route, request.method, str(status)).inc()
            metrics.HTTP_LATENCY.labels(route).observe(took)
            if request.url.path != "/health":            # the health check of compose every 10 s is noise
                log.info("%s %s %d %.3fs", request.method, request.url.path, status, took)
            logs.trace_id.reset(token)

    @app.exception_handler(RequestValidationError)
    async def _invalid(request: Request, exc: RequestValidationError):
        errors = [{"loc": list(e.get("loc", [])), "msg": e.get("msg", ""), "type": e.get("type", "")} for e in exc.errors()]
        return JSONResponse(status_code=422, content={"error": "validation_error", "detail": errors})

    @app.exception_handler(Unauthorized)
    async def _unauthorized(request: Request, exc: Unauthorized):
        return JSONResponse(status_code=401, content={"error": "unauthorized", "detail": str(exc)},
                            headers={"WWW-Authenticate": "ApiKey"})

    @app.exception_handler(LimitExceeded)
    async def _limited(request: Request, exc: LimitExceeded):
        metrics.LIMITED.labels(exc.kind).inc()
        return JSONResponse(status_code=429, content={"error": exc.kind, "detail": exc.detail,
                                                      "retry_after_s": exc.retry_after_s},
                            headers={"Retry-After": str(exc.retry_after_s), **_rate_headers(request)})

    @app.exception_handler(LimitsUnavailable)
    async def _no_limits(request: Request, exc: LimitsUnavailable):
        metrics.LIMITED.labels("limits_unavailable").inc()
        return JSONResponse(status_code=503, content={"error": "limits_unavailable",
                                                      "detail": "the limits of API keys cannot be checked now; try later"},
                            headers={"Retry-After": "30"})

    @app.exception_handler(TooManyAttempts)
    async def _too_many_logins(request: Request, exc: TooManyAttempts):
        metrics.LIMITED.labels("login").inc()
        return JSONResponse(status_code=429, content={"error": "rate_limited", "retry_after_s": exc.retry_after_s,
                                                      "detail": "too many failed logins for this username; try later"},
                            headers={"Retry-After": str(exc.retry_after_s)})

    @app.exception_handler(ChangesUnavailable)
    async def _no_changes(request: Request, exc: ChangesUnavailable):
        return JSONResponse(status_code=503, content={"error": "changes_unavailable",
                                                      "detail": "proposed changes are kept in Redis, which is not available"},
                            headers={"Retry-After": "30"})

    @app.exception_handler(ModelUnavailable)
    async def _no_model(request: Request, exc: ModelUnavailable):
        return JSONResponse(status_code=503, content={
            "error": "model_unavailable", "retry_after_s": MODEL_RETRY_AFTER_S, "run_id": exc.run_id,
            "detail": "the model service does not answer now (the main model and its fallback); try again later"},
            headers={"Retry-After": str(MODEL_RETRY_AFTER_S), **_rate_headers(request)})

    @app.exception_handler(Forbidden)
    async def _forbidden(request: Request, exc: Forbidden):
        return JSONResponse(status_code=403, content={"error": "forbidden", "detail": str(exc)})

    @app.exception_handler(NotFound)
    async def _not_found(request: Request, exc: NotFound):
        return JSONResponse(status_code=404, content={"error": "not_found", "detail": str(exc)})

    @app.exception_handler(Exception)
    async def _crash(request: Request, exc: Exception):
        log.exception("unhandled error on %s", request.url.path)
        return JSONResponse(status_code=500, content={"error": "internal_error",
                                                      "detail": "internal error; the server log has the details"})

    @app.get("/health")
    async def health(rt: Runtime = Depends(get_runtime)) -> dict:
        return {"status": "ok", "model": getattr(rt.model, "name", None), "prompt_version": rt.prompt_version,
                "tms_mcp": rt.mcp is not None, "cache": rt.cache.redis is not None,
                "limits": rt.limiter.redis is not None, "prefetch": rt.prefetch_k}

    @app.get("/", include_in_schema=False)
    async def ui_page() -> FileResponse:
        return FileResponse(UI_DIR / "index.html", media_type="text/html; charset=utf-8", headers=UI_HEADERS)

    @app.get("/ui/{name}", include_in_schema=False)
    async def ui_file(name: str) -> FileResponse:
        if name not in UI_FILES:                       # only the listed files: no path from the URL reaches the disk
            raise NotFound("no such file")
        return FileResponse(UI_DIR / name, media_type=UI_FILES[name], headers=UI_HEADERS)

    @app.post("/auth/login", response_model=LoginResponse,
              responses={429: {"model": ErrorResponse}, 503: {"model": ErrorResponse}})
    async def login(body: LoginRequest, rt: Runtime = Depends(get_runtime)) -> LoginResponse:
        """A user of the chat UI (UI_USERS) -> a temporary API key. A wrong password and an unknown user are the same 401;
        after LOGIN_ATTEMPTS failures of a username in 15 min it gets 429. The password is never logged or stored."""
        users = app.state.settings.users
        if rt.sessions.redis is None:
            raise LimitsUnavailable("Redis is not connected")       # 503: no keys of logins, no counters of failures
        await rt.sessions.check_attempts(body.username)
        # PBKDF2 takes ~0.3 s of CPU: in a thread, so the other requests are not held
        if not await asyncio.to_thread(check_login, users, body.username, body.password):
            await rt.sessions.failed(body.username)
            log.info("login failed")                                  # no name: it may be a mistyped password
            raise Unauthorized("wrong username or password")
        await rt.sessions.succeeded(body.username)
        key, ttl = await rt.sessions.create(body.username)
        log.info("login: %s%s", USER_PREFIX, body.username)
        return LoginResponse(api_key=key, username=body.username, role=rt.role_of(USER_PREFIX + body.username),
                             expires_in_s=ttl)

    @app.post("/auth/logout", status_code=204, responses={401: {"model": ErrorResponse}})
    async def logout(client_id: str = Depends(require_client), rt: Runtime = Depends(get_runtime),
                     x_api_key: str | None = Header(default=None, alias="X-API-Key")) -> Response:
        """The key of a login stops working at once; a key of API_KEYS is not changed (it lives in the settings)."""
        if client_id.startswith(USER_PREFIX):
            await rt.sessions.drop(x_api_key)
        return Response(status_code=204)

    @app.post("/v1/ask", response_model=AskResponse,
              responses={429: {"model": ErrorResponse},
                         503: {"model": ErrorResponse, "description": "limits_unavailable, or model_unavailable: no "
                               "model answered (Retry-After)"}})
    async def ask(body: AskRequest, request: Request, response: Response, client_id: str = Depends(rate_limited),
                  rt: Runtime = Depends(get_runtime), model=Depends(get_model)) -> AskResponse:
        # the budget is reserved only now, after the body was validated: a 422 never holds money
        reservation = await rt.limiter.reserve(client_id)
        # a crash keeps the reservation (safe side)
        result = await answer(rt, model, body.question, client_id, trace_id=request.state.trace_id)
        await rt.limiter.settle(reservation, result.usage.cost_usd)
        await metrics.observe_budget(rt.limiter, client_id)
        if result.stop_reason == "model_error" and not result.pending_changes:
            # step 5.1: no model answered; the cache was already tried first (a cached question never gets here)
            raise ModelUnavailable(result.run_id)
        response.headers.update(_rate_headers(request, reservation, result.usage.cost_usd))
        return result

    @app.post("/v1/ask/stream", response_class=StreamingResponse,
              responses={200: {"content": {"text/event-stream": {}},
                               "description": "SSE: start, step, token, tool_start, tool, then done (or error)"},
                         429: {"model": ErrorResponse}, 503: {"model": ErrorResponse}})
    async def ask_stream(body: AskRequest, request: Request, client_id: str = Depends(rate_limited),
                         rt: Runtime = Depends(get_runtime), model=Depends(get_model)) -> StreamingResponse:
        """The same question as /v1/ask, answered as Server-Sent Events while the agent works. The key, the body, the
        rate and the budget are checked before the stream starts: 401, 422, 429 and 503 are ordinary JSON responses."""
        reservation = await rt.limiter.reserve(client_id)
        trace_id = request.state.trace_id

        async def run(on_event) -> dict:
            result = await answer(rt, model, body.question, client_id, on_event=on_event, trace_id=trace_id)
            await rt.limiter.settle(reservation, result.usage.cost_usd)  # cancelled or crashed: the reservation stays
            await metrics.observe_budget(rt.limiter, client_id)
            return result.model_dump()

        return StreamingResponse(event_stream(run), media_type="text/event-stream",
                                 headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no",
                                          **_rate_headers(request, reservation)})

    @app.post("/v1/jobs", status_code=202, response_model=JobAccepted,
              responses={429: {"model": ErrorResponse}, 503: {"model": ErrorResponse}})
    async def create_job(body: JobRequest, request: Request, response: Response, background: BackgroundTasks,
                         client_id: str = Depends(rate_limited), rt: Runtime = Depends(get_runtime),
                         model=Depends(get_model)) -> JobAccepted:
        """Up to 20 questions answered one after another in the background. 202 at once with the job id; the answers are
        read with GET /v1/jobs/{job_id}. A job of n questions counts as n requests and reserves the budget of n."""
        n = len(body.questions)
        if n > 1:                                   # rate_limited counted one already
            request.state.rate = await rt.limiter.hit(client_id, n - 1)
        reservation = await rt.limiter.reserve(client_id, n)
        questions = [(await asyncio.to_thread(logs.pii.mask, q))[0] for q in body.questions]   # Redis gets the masks
        job = await rt.jobs.create(client_id, questions)
        metrics.JOBS.labels("queued").inc()
        await metrics.observe_budget(rt.limiter, client_id)      # the reservation of the whole job is spent now

        async def ask(question: str) -> AskResponse:
            return await answer(rt, model, question, client_id, job_id=job["job_id"])

        async def settle(cost_usd: float) -> None:
            await rt.limiter.settle(reservation, cost_usd)
            await metrics.observe_budget(rt.limiter, client_id)

        background.add_task(run_job, rt.jobs, job, ask, settle)
        url = f"/v1/jobs/{job['job_id']}"
        response.headers.update({"Location": url, **_rate_headers(request, reservation)})
        return JobAccepted(job_id=job["job_id"], status=job["status"], status_url=url)

    @app.get("/v1/jobs/{job_id}", response_model=JobStatus,
             responses={404: {"model": ErrorResponse}, 503: {"model": ErrorResponse}})
    async def get_job(job_id: str = Path(pattern=r"^[0-9a-f]{32}$"), client_id: str = Depends(require_client),
                      rt: Runtime = Depends(get_runtime)) -> JobStatus:
        """The state of a job of this API key. A job of another key is 404, like an unknown one. Reading the state is not
        counted against the rate: a client polls it."""
        job = await rt.jobs.get(job_id)
        if job is None or job.get("client_id") != client_id:
            raise NotFound("no such job for this API key (jobs are kept 7 days)")
        return JobStatus(**{k: v for k, v in job.items() if k != "client_id"})

    NO_CHANGE = "no such change for this API key (unknown, expired, already approved or rejected)"
    CHANGE_ID = Path(pattern=changes.ID_PATTERN)

    def _may_change(rt: Runtime, client_id: str) -> None:
        if not may_write(rt.role_of(client_id)):
            raise Forbidden("your role cannot change the TMS")      # api/roles.py: policies users only read

    def _store(rt: Runtime) -> changes.ChangeStore:
        if rt.changes.redis is None:
            raise ChangesUnavailable()                 # 503: without Redis no change was ever stored
        return rt.changes

    @app.get("/v1/changes/{change_id}", response_model=PendingChange,
             responses={404: {"model": ErrorResponse}, 503: {"model": ErrorResponse}})
    async def get_change(change_id: str = CHANGE_ID, client_id: str = Depends(require_client),
                         rt: Runtime = Depends(get_runtime)) -> PendingChange:
        rec = await _store(rt).get(change_id, client_id)
        if rec is None:
            raise NotFound(NO_CHANGE)
        return PendingChange(**changes.public(rec))

    @app.post("/v1/changes/{change_id}/approve", response_model=ChangeResult,
              responses={404: {"model": ErrorResponse}, 429: {"model": ErrorResponse}, 503: {"model": ErrorResponse}})
    async def approve_change(request: Request, response: Response, change_id: str = CHANGE_ID,
                             client_id: str = Depends(rate_limited), rt: Runtime = Depends(get_runtime)) -> ChangeResult:
        """Runs the change exactly as stored, without the model. Once: a second approval is 404. No model call, so the
        budget is not touched; the request counts against the rate of the key."""
        _may_change(rt, client_id)
        rec = await _store(rt).take(change_id, client_id)
        if rec is None:
            raise NotFound(NO_CHANGE)
        response.headers.update(_rate_headers(request))
        return ChangeResult(**await changes.execute(rt, rec, client_id, request.state.trace_id))

    @app.post("/v1/changes/{change_id}/reject", response_model=ChangeResult,
              responses={404: {"model": ErrorResponse}, 503: {"model": ErrorResponse}})
    async def reject_change(change_id: str = CHANGE_ID, client_id: str = Depends(require_client),
                            rt: Runtime = Depends(get_runtime)) -> ChangeResult:
        _may_change(rt, client_id)
        rec = await _store(rt).take(change_id, client_id)
        if rec is None:
            raise NotFound(NO_CHANGE)
        log.info("change %s... rejected by %s", change_id[:8], client_id)
        metrics.change_decided("rejected")
        return ChangeResult(change_id=change_id, status="rejected", tool=rec["tool"])

    return app


# --- dependencies (module level, so the tests can override them by identity)
def get_runtime(request: Request) -> Runtime:
    return request.app.state.runtime


def get_model(rt: Runtime = Depends(get_runtime)):
    return rt.model


async def require_client(request: Request, x_api_key: str | None = Header(default=None, alias="X-API-Key")) -> str:
    """-> the client_id of the key: a key of API_KEYS (compared in constant time against every one), or the key of a
    login (api/users.py) -> user:<name>. A login key without Redis cannot be checked: 503, never a guess."""
    if not x_api_key:
        raise Unauthorized("missing X-API-Key header")
    found = None
    for key, client_id in request.app.state.settings.api_keys.items():
        if hmac.compare_digest(key.encode(), x_api_key.encode()):
            found = client_id
    if found is None and x_api_key.startswith(TOKEN_PREFIX) and len(x_api_key) <= 128:
        sessions = request.app.state.runtime.sessions
        if sessions.redis is None:
            raise LimitsUnavailable("Redis is not connected")
        name = await sessions.user_of(x_api_key)
        if name is not None and name in request.app.state.settings.users:   # a user removed from UI_USERS: key is dead
            found = USER_PREFIX + name
    if found is None:
        raise Unauthorized("unknown API key")
    return found


async def rate_limited(request: Request, client_id: str = Depends(require_client),
                       rt: Runtime = Depends(get_runtime)) -> str:
    """Counts the request against the per-minute limit of its key (api/limits.py) -> the client_id, or 429 / 503."""
    request.state.rate = await rt.limiter.hit(client_id)
    return client_id


def _rate_headers(request: Request, reservation=None, cost_usd: float | None = None) -> dict:
    """X-RateLimit-* of this minute and, once the budget was touched, what is left of today's budget."""
    h = {}
    rate = getattr(request.state, "rate", None)
    if rate is not None:
        h.update({"X-RateLimit-Limit": str(rate.limit), "X-RateLimit-Remaining": str(rate.remaining),
                  "X-RateLimit-Reset": str(rate.reset_s)})
    if reservation is not None:
        rt = request.app.state.runtime
        spent = reservation.spent_after - reservation.amount + (cost_usd if cost_usd is not None else reservation.amount)
        h["X-Budget-Remaining-USD"] = f"{max(0.0, rt.limiter.daily_usd - spent):.4f}"
    return h


# The app for uvicorn (api.app:app). Nothing is read here: the settings and the runtime are made in the lifespan, so
# importing this module (the tests) needs no environment.
app = create_app()
