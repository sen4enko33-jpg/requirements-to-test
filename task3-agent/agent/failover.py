"""Failover between models (task 4, step 5.1): when the main model does not answer - a timeout, a connection error, a
429 or a 5xx of the provider, after its own retries - the same call goes to the next model of `model.fallbacks`
(config.yaml), another vendor behind the same API. Errors that another model would repeat or that are ours (400, 401,
a truncated or empty answer) do not switch.

A stream that already sent a part of its text is not switched: the next model would start the answer again, and the
client has seen half of it. The fallback answers with the time the call has left, not a new timeout.

Fake failures of the models, to see the switch without an outage (like FAULTS of the tools, tools/faults.py):

    MODEL_FAULTS=503 python main.py "..."              the main model answers 503 to every attempt
    MODEL_FAULTS=primary:timeout                       the main model times out (raised at once, no waiting)
    MODEL_FAULTS=all:503                               every model fails: the agent stops with model_error
    MODEL_FAULTS=primary:429*2                         the first 2 attempts fail, the retry of the main model works
    MODEL_FAULTS=fallback:503,primary:500

An item is [target:]kind[*n]; target is primary (the default), fallback (every fallback model) or all. Kinds: timeout,
429, 500, 502, 503, 400 (a request error: it must not switch). The fault is raised where the HTTP request would be
sent, so the retries, their backoff and attempt_errors of the trace work as for a real failure."""
from __future__ import annotations

import inspect
import re
import time
from dataclasses import dataclass, field
from typing import Awaitable, Callable

import httpx
import openai

from .llm import ChatResult

KINDS = ("timeout", "429", "500", "502", "503", "400")
ITEM = re.compile(r"^(?:(?P<target>primary|fallback|all):)?(?P<kind>timeout|429|500|502|503|400)(?:\*(?P<n>\d+))?$")
# kinds of attempt_errors (agent/llm.py: error_kind) after which another model may answer
SWITCH = re.compile(r"^(timeout|connection|http_429|http_5\d\d)$")
MIN_LEFT_S = 2.0      # a fallback with less time than this would only time out


@dataclass
class ModelFault:
    kind: str
    target: str = "primary"
    times: int | None = None      # None: every attempt
    used: int = 0

    def applies(self, role: str) -> bool:
        return (self.target == "all" or self.target == role) and (self.times is None or self.used < self.times)


def parse(spec: str | None) -> list[ModelFault]:
    out = []
    for item in (spec or "").replace(" ", "").split(","):
        if not item:
            continue
        m = ITEM.match(item)
        if not m:
            raise ValueError(f"MODEL_FAULTS: bad item {item!r} (expected [primary|fallback|all:]kind[*n], kinds {KINDS})")
        out.append(ModelFault(m["kind"], m["target"] or "primary", int(m["n"]) if m["n"] else None))
    return out


def make_error(kind: str, url: str = "https://fault.invalid/chat/completions") -> Exception:
    """The exception the OpenAI SDK raises for this failure."""
    req = httpx.Request("POST", url)
    if kind == "timeout":
        return openai.APITimeoutError(request=req)
    code = int(kind)
    resp = httpx.Response(code, request=req)
    cls = {400: openai.BadRequestError, 429: openai.RateLimitError}.get(code, openai.InternalServerError)
    return cls(f"fault injected: {code}", response=resp, body=None)


class Faults:
    """The faults of one model (role: primary or fallback). check() is called before every HTTP attempt."""

    def __init__(self, faults: list[ModelFault], role: str):
        self.faults, self.role = faults, role

    def check(self) -> None:
        for f in self.faults:
            if f.applies(self.role):
                f.used += 1
                raise make_error(f.kind)


def switchable(res: ChatResult) -> bool:
    """Could another model answer this call? Only failures of the provider, not of the request or of the answer."""
    if not res.error:
        return False
    if res.error.startswith("provider error"):      # an error in the body of a 200 (OpenRouter: upstream failed)
        return True
    return bool(res.attempt_errors) and bool(SWITCH.match(res.attempt_errors[-1]))


def _streams(model) -> bool:
    try:
        return "on_delta" in inspect.signature(model.chat).parameters
    except (TypeError, ValueError):
        return False


@dataclass
class FailoverChat:
    """The main model first, then the fallbacks in order. `name` is the main model (the cache key and the response
    keep it); ChatResult.model says which one answered, ChatResult.failed_over which ones failed before it."""
    models: list
    name: str = field(init=False)

    def __post_init__(self):
        self.name = self.models[0].name

    async def chat(self, messages: list[dict], tools: list[dict], timeout_s: float | None = None,
                   on_delta: Callable[[str], Awaitable[None] | None] | None = None) -> ChatResult:
        start = time.perf_counter()
        failed: list[str] = []
        errors: list[str] = []
        attempts = 0
        sent = False

        def delta(text: str):
            nonlocal sent
            sent = True
            return on_delta(text)

        for i, m in enumerate(self.models):
            left = None if timeout_s is None else timeout_s - (time.perf_counter() - start)
            if i and left is not None and left < MIN_LEFT_S:
                break
            kw = {"timeout_s": left}
            if on_delta is not None and _streams(m):     # a model that cannot stream answers in one piece
                kw["on_delta"] = delta
            res = await m.chat(messages, tools, **kw)
            attempts += res.attempts
            errors += res.attempt_errors
            res.model = m.name
            res.failed_over = list(failed)
            res.attempts, res.attempt_errors = attempts, list(errors)
            res.latency_s = time.perf_counter() - start
            if not res.error or not switchable(res) or sent or i == len(self.models) - 1:
                return res
            failed.append(m.name)
        res.error = f"{res.error} (no time left for a fallback model)"
        return res

    async def aclose_owned(self) -> None:
        for m in self.models:
            close = getattr(m, "aclose_owned", None)
            if close is not None:
                await close()
