"""Chat with a model that can call tools (OpenAI-compatible API: OpenRouter, Ollama, ...).

Unlike the client of task 2 (one prompt -> one structured answer), the agent sends the whole conversation
(system, user, assistant, tool messages) together with the list of tools, and the model answers either with text
or with tool calls. One call of `chat` = one step of the agent.

The client is asynchronous (task 4, step 1.1): `chat` is a coroutine on AsyncOpenAI, so an API server can run many
requests at once on one event loop; a synchronous SDK call inside `async def` would serve them one by one. The CLI and
the evaluations run the same coroutine with asyncio.run (agent/loop.py: run_agent)."""
from __future__ import annotations

import asyncio
import json
import time
from dataclasses import dataclass, field
from typing import Awaitable, Protocol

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
                 extra_body: dict | None = None, client: AsyncOpenAI | None = None):
        self.name = model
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

    def _cost(self, usage, tin: int, tout: int) -> float:
        reported = (usage.model_extra or {}).get("cost") if usage is not None else None
        if reported is not None:
            return float(reported)
        return (tin * self.price.get("input", 0) + tout * self.price.get("output", 0)) / 1e6

    async def chat(self, messages: list[dict], tools: list[dict], timeout_s: float | None = None) -> ChatResult:
        timeout = min(self.timeout_s, timeout_s) if timeout_s else self.timeout_s
        attempts = 0
        client = self.client()

        async def call():
            nonlocal attempts
            attempts += 1
            kw = dict(model=self.name, messages=messages, temperature=self.temperature, max_tokens=self.max_tokens,
                      extra_body=self.extra_body)
            if tools:
                kw["tools"] = tools
            return await client.with_options(timeout=timeout).chat.completions.create(**kw)

        start = time.perf_counter()
        try:
            resp = await AsyncRetrying(retry=retry_if_exception_type(RETRYABLE), stop=stop_after_attempt(self.max_retries),
                                       wait=wait_exponential(multiplier=1, max=20), reraise=True)(call)
        except Exception as e:
            return ChatResult(None, latency_s=time.perf_counter() - start, attempts=attempts, error=f"{type(e).__name__}: {e}")
        latency = time.perf_counter() - start
        usage = resp.usage
        tin = usage.prompt_tokens if usage else 0
        tout = usage.completion_tokens if usage else 0
        res = ChatResult(None, tokens_in=tin, tokens_out=tout, cost_usd=self._cost(usage, tin, tout), latency_s=latency,
                         attempts=attempts)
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
        if choice.finish_reason == "length" and not res.tool_calls:
            res.error = "truncated: max_tokens reached"
        elif not res.content and not res.tool_calls:
            res.error = f"empty answer (finish_reason={choice.finish_reason})"
        return res


def make_model(cfg: dict, api_key: str, client: AsyncOpenAI | None = None) -> OpenAIChat:
    """client: a shared AsyncOpenAI (the API server's lifespan); None = the model makes its own on first use."""
    m = cfg["model"]
    return OpenAIChat(m["model"], m["base_url"], api_key, m.get("timeout_s", 60), m.get("max_retries", 3),
                      m.get("max_tokens", 1024), m.get("temperature", 0.0), m.get("price_per_1m"), m.get("extra_body"),
                      client=client)
