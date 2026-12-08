"""Input and output of the API (Pydantic). A request that does not match gets 422 with the field and the reason;
unknown fields are rejected too, so a typo ("questoin") is an error and not a silently empty request."""
from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator


class AskRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    question: str = Field(min_length=3, max_length=2000, description="The question about the requirements documents.",
                          examples=["How many days a week can employees work remotely?"])

    @field_validator("question")
    @classmethod
    def _not_blank(cls, v: str) -> str:
        v = v.strip()
        if len(v) < 3:
            raise ValueError("the question needs at least 3 characters that are not spaces")
        if "\x00" in v:
            raise ValueError("the question contains a NUL character")
        return v


class Usage(BaseModel):
    steps: int
    tool_calls: int
    tokens_in: int
    tokens_out: int
    cost_usd: float
    elapsed_s: float


class ToolCallInfo(BaseModel):
    name: str
    ok: bool
    error_kind: str | None = None


class AskResponse(BaseModel):
    answer: str
    complete: bool = Field(description="False when a limit or a model error stopped the agent: the answer is partial.")
    stop_reason: str
    usage: Usage
    tool_calls: list[ToolCallInfo]
    run_id: str = Field(description="Id of the trace of this request.")
    prompt_version: str
    model: str
    cached: bool = Field(False, description="True: the answer came from the cache; usage is then zero (nothing was spent).")
    cached_run_id: str | None = Field(None, description="For a cached answer: the run id of the request that made it.")


class ErrorResponse(BaseModel):
    error: Literal["unauthorized", "validation_error", "rate_limited", "budget_exceeded", "limits_unavailable",
                   "internal_error"]
    detail: str | list
    retry_after_s: int | None = None
