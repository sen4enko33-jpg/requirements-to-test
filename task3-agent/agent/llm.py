"""Chat with a model that can call tools (OpenAI-compatible API: OpenRouter, Ollama, ...).

Unlike the client of task 2 (one prompt -> one structured answer), the agent sends the whole conversation
(system, user, assistant, tool messages) together with the list of tools, and the model answers either with text
or with tool calls. One call of `chat` = one step of the agent.

The client is asynchronous (task 4, step 1.1): `chat` is a coroutine on AsyncOpenAI, so an API server can run many
requests at once on one event loop; a synchronous SDK call inside `async def` would serve them one by one. The CLI and
the evaluations run the same coroutine with asyncio.run (agent/loop.py: run_agent)."""
from __future__ import annotations

import asyncio
import inspect
import json
import time
from dataclasses import dataclass, field
from typing import Awaitable, Callable, Protocol

import openai
from openai import AsyncOpenAI
from tenacity import AsyncRetrying, retry_if_exception_type, stop_after_attempt, wait_exponential

RETRYABLE = (openai.APIConnectionError, openai.RateLimitError, openai.InternalServerError)   # timeouts are APIConnectionError


@dataclass
class ToolCall:
    id: str
    name: str
    arguments: str          # raw JSON text as the model wrote it (validated by the tool registry, not here)


@dataclass
class ChatResult:
    content: str | None                                    # text of the model (the final answer when there are no tool calls)
    tool_calls: list[ToolCall] = field(default_factory=list)
    tokens_in: int = 0
    tokens_out: int = 0
    cost_usd: float = 0.0
    latency_s: float = 0.0
    attempts: int = 1
    finish_reason: str | None = None
    error: str | None = None                               # set when the call failed after all retries
    tokens_cached: int = 0                                 # input tokens the provider read from its prompt cache
    # why each failed attempt failed (task 4, step 4.1): "http_429", "http_503", "timeout", "connection", ... A call that
    # succeeded on its 3rd attempt has two entries here; a failed call ends with the kind of its last error.
    attempt_errors: list[str] = field(default_factory=list)
    # task 4, step 5.1 (agent/failover.py): the model that answered, and the models that failed before it in this call
    model: str | None = None
    failed_over: list[str] = field(default_factory=list)

    def assistant_message(self) -> dict:
        """The message to append to the conversation (the API needs the tool calls repeated back)."""
        msg = {"role": "assistant", "content": self.content}
        if self.tool_calls:
            msg["tool_calls"] = [{"id": c.id, "type": "function", "function": {"name": c.name, "arguments": c.arguments}}
                                 for c in self.tool_calls]
        return msg


class ChatModel(Protocol):
    """`chat` may be a coroutine (OpenAIChat) or a plain function (the scripted models of the tests): the loop awaits
    the result when it is awaitable."""
    name: str

    def chat(self, messages: list[dict], tools: list[dict],
             timeout_s: float | None = None) -> ChatResult | Awaitable[ChatResult]: ...


class OpenAIChat:
    """Any model behind an OpenAI-compatible chat API with tool calling.

    client: an AsyncOpenAI made by the caller (the API server makes one in its lifespan and shares it between requests).
    Without one the client is made on first use. An async HTTP client belongs to the event loop it was used on, so when
    `chat` runs on another loop (every asyncio.run of the CLI and the evaluations makes a new one) a new client is made
    for that loop instead of reusing connections of a closed loop."""

    def __init__(self, model: str, base_url: str, api_key: str, timeout_s: float = 60, max_retries: int = 3,
                 max_tokens: int = 1024, temperature: float = 0.0, price_per_1m: dict | None = None,
                 extra_body: dict | None = None, client: AsyncOpenAI | None = None, faults=None):
        self.name = model
        self.faults = faults            # agent/failover.py Faults: fake failures before every attempt (MODEL_FAULTS)
        self.timeout_s, self.max_retries, self.max_tokens, self.temperature = timeout_s, max_retries, max_tokens, temperature
        self.price = price_per_1m or {}
        self.extra_body = extra_body
        self.base_url, self._api_key = base_url, api_key
        self._client: AsyncOpenAI | None = client
        self._loop: asyncio.AbstractEventLoop | None = None    # the loop the client was made on (None: given by the caller)
        self.clients_made = 0                                    # for the tests: how many clients this model made itself

    def client(self) -> AsyncOpenAI:
        loop = asyncio.get_running_loop()
        if self._client is None or (self._loop is not None and self._loop is not loop):
            self._client = AsyncOpenAI(base_url=self.base_url, api_key=self._api_key, timeout=self.timeout_s,
                                       max_retries=0)       # our retries only
            self._loop = loop
            self.clients_made += 1
        return self._client

    async def aclose_owned(self) -> None:
        """Close the client this model made on the running loop (run_agent calls it before its loop ends). Otherwise its
        open connections are closed later by the garbage collector, after the loop is gone ("Event loop is closed" in
        the log of the first evaluation run of step 1.1). A client given by the caller is the caller's to close."""
        if self._client is not None and self._loop is asyncio.get_running_loop():
            client, self._client, self._loop = self._client, None, None
            await client.close()

    @staticmethod
    def _cached(usage) -> int:
        """usage.prompt_tokens_details.cached_tokens: the input tokens billed at the cache price (0 when not reported)."""
        details = getattr(usage, "prompt_tokens_details", None) if usage is not None else None
        return int(getattr(details, "cached_tokens", 0) or 0)

    def _cost(self, usage, tin: int, tout: int) -> float:
        reported = (usage.model_extra or {}).get("cost") if usage is not None else None
        if reported is not None:
            return float(reported)
        return (tin * self.price.get("input", 0) + tout * self.price.get("output", 0)) / 1e6

    def _request(self, messages: list[dict], tools: list[dict]) -> dict:
        kw = dict(model=self.name, messages=messages, temperature=self.temperature, max_tokens=self.max_tokens,
                  extra_body=self.extra_body)
        if tools:
            kw["tools"] = tools
        return kw

    @staticmethod
    def _check(res: ChatResult) -> ChatResult:
        """The answers that are failures although the API said 200."""
        if res.finish_reason == "length" and not res.tool_calls:
            res.error = "truncated: max_tokens reached"
        elif not res.content and not res.tool_calls:
            res.error = f"empty answer (finish_reason={res.finish_reason})"
        return res

    async def chat(self, messages: list[dict], tools: list[dict], timeout_s: float | None = None,
                   on_delta: Callable[[str], Awaitable[None] | None] | None = None) -> ChatResult:
        """on_delta: called with every piece of the text as the model writes it (task 4, step 1.3: the SSE stream of the
        API); the call then streams. Without it the answer comes in one piece."""
        timeout = min(self.timeout_s, timeout_s) if timeout_s else self.timeout_s
        if on_delta is not None:
            return await self._chat_stream(messages, tools, timeout, on_delta)
        attempts = 0
        errors: list[str] = []
        client = self.client()

        async def call():
            nonlocal attempts
            attempts += 1
            try:
                if self.faults is not None:
                    self.faults.check()
                return await client.with_options(timeout=timeout).chat.completions.create(**self._request(messages, tools))
            except Exception as e:
                errors.append(error_kind(e))
                raise

        start = time.perf_counter()
        try:
            resp = await AsyncRetrying(retry=retry_if_exception_type(RETRYABLE), stop=stop_after_attempt(self.max_retries),
                                       wait=wait_exponential(multiplier=1, max=20), reraise=True)(call)
        except Exception as e:
            return ChatResult(None, latency_s=time.perf_counter() - start, attempts=attempts, error=f"{type(e).__name__}: {e}",
                              attempt_errors=errors)
        latency = time.perf_counter() - start
        usage = resp.usage
        tin = usage.prompt_tokens if usage else 0
        tout = usage.completion_tokens if usage else 0
        res = ChatResult(None, tokens_in=tin, tokens_out=tout, cost_usd=self._cost(usage, tin, tout), latency_s=latency,
                         attempts=attempts, tokens_cached=self._cached(usage), attempt_errors=errors)
        provider_error = (resp.model_extra or {}).get("error")
        if provider_error:
            res.error = f"provider error: {json.dumps(provider_error, ensure_ascii=False)}"
            return res
        if not resp.choices:
            res.error = "empty response: no choices"
            return res
        choice = resp.choices[0]
        res.finish_reason = choice.finish_reason
        res.content = choice.message.content
        res.tool_calls = [ToolCall(c.id, c.function.name, c.function.arguments or "{}") for c in (choice.message.tool_calls or [])]
        return self._check(res)

    async def _chat_stream(self, messages: list[dict], tools: list[dict], timeout: float,
                           on_delta: Callable[[str], Awaitable[None] | None]) -> ChatResult:
        """The same call with stream=True: the text goes to on_delta piece by piece, the tool calls (their name and
        arguments also come in pieces, by index) and the usage (the last chunk, include_usage) are put together here.

        Retries: a connection error, 429 or 5xx is retried only while nothing was passed to on_delta. After the first
        piece a retry would send the text again from its start, so the call ends with the error instead (model_error,
        a partial result) - the client has seen half an answer, it must not see it twice."""
        client = self.client()
        start = time.perf_counter()
        attempt = 0
        errors: list[str] = []
        while True:
            attempt += 1
            sent = False
            content, calls, usage, finish, provider_error = [], {}, None, None, None
            try:
                async with asyncio.timeout(timeout):          # the whole stream, not one read
                    if self.faults is not None:
                        self.faults.check()
                    stream = await client.with_options(timeout=timeout).chat.completions.create(
                        **self._request(messages, tools), stream=True, stream_options={"include_usage": True})
                    async for chunk in stream:
                        provider_error = provider_error or (chunk.model_extra or {}).get("error")
                        if chunk.usage is not None:
                            usage = chunk.usage
                        for choice in chunk.choices:
                            finish = choice.finish_reason or finish
                            d = choice.delta
                            if d.content:
                                content.append(d.content)
                                sent = True
                                r = on_delta(d.content)
                                if inspect.isawaitable(r):
                                    await r
                            for tc in d.tool_calls or []:
                                c = calls.setdefault(tc.index, {"id": None, "name": "", "arguments": ""})
                                c["id"] = tc.id or c["id"]
                                if tc.function is not None:
                                    c["name"] += tc.function.name or ""
                                    c["arguments"] += tc.function.arguments or ""
                break
            except (*RETRYABLE, TimeoutError) as e:
                errors.append(error_kind(e))
                if not sent and attempt < self.max_retries and not isinstance(e, TimeoutError):
                    await asyncio.sleep(min(20, 2 ** (attempt - 1)))
                    continue
                why = " after a part of the answer was sent" if sent else ""
                return ChatResult("".join(content) or None, latency_s=time.perf_counter() - start, attempts=attempt,
                                  error=f"{type(e).__name__}{why}: {e}", attempt_errors=errors)
            except Exception as e:
                errors.append(error_kind(e))
                return ChatResult("".join(content) or None, latency_s=time.perf_counter() - start, attempts=attempt,
                                  error=f"{type(e).__name__}: {e}", attempt_errors=errors)
        tin = usage.prompt_tokens if usage else 0
        tout = usage.completion_tokens if usage else 0
        res = ChatResult("".join(content) or None, tokens_in=tin, tokens_out=tout, cost_usd=self._cost(usage, tin, tout),
                         latency_s=time.perf_counter() - start, attempts=attempt, finish_reason=finish,
                         tokens_cached=self._cached(usage), attempt_errors=errors)
        if provider_error:
            res.error = f"provider error: {json.dumps(provider_error, ensure_ascii=False)}"
            return res
        res.tool_calls = [ToolCall(c["id"] or f"call_{i}", c["name"], c["arguments"] or "{}") for i, c in sorted(calls.items())]
        return self._check(res)


def error_kind(e: BaseException) -> str:
    """A short kind of a provider error for the trace and the metrics (429 of the provider vs ours, 5xx, timeouts)."""
    if isinstance(e, (TimeoutError, openai.APITimeoutError)):
        return "timeout"
    if isinstance(e, openai.APIStatusError):
        return f"http_{e.status_code}"
    if isinstance(e, openai.APIConnectionError):
        return "connection"
    return type(e).__name__


def make_model(cfg: dict, api_key: str, client: AsyncOpenAI | None = None, failover: bool = True,
               faults: str | None = None):
    """client: a shared AsyncOpenAI (the API server's lifespan); None = the model makes its own on first use.
    failover: the models of model.fallbacks answer when the main one fails (agent/failover.py); the evaluations turn it
    off, they measure the main model. faults: MODEL_FAULTS, fake failures of the models."""
    from .failover import FailoverChat, Faults, parse
    m = cfg["model"]
    spec = parse(faults)

    def one(over: dict, role: str) -> OpenAIChat:
        c = {**m, **over}
        return OpenAIChat(c["model"], c["base_url"], api_key, c.get("timeout_s", 60), c.get("max_retries", 3),
                          c.get("max_tokens", 1024), c.get("temperature", 0.0), c.get("price_per_1m"), c.get("extra_body"),
                          client=client, faults=Faults(spec, role) if spec else None)

    main = one({}, "primary")
    fallbacks = (m.get("fallbacks") or []) if failover else []
    if not fallbacks:
        return main
    return FailoverChat([main] + [one(f, "fallback") for f in fallbacks])
