"""Input and output of the API (Pydantic). A request that does not match gets 422 with the field and the reason;
unknown fields are rejected too, so a typo ("questoin") is an error and not a silently empty request."""
from __future__ import annotations

from typing import Annotated, Literal

from pydantic import AfterValidator, BaseModel, ConfigDict, Field

MAX_JOB_QUESTIONS = 20


def _question(v: str) -> str:
    v = v.strip()
    if len(v) < 3:
        raise ValueError("the question needs at least 3 characters that are not spaces")
    if "\x00" in v:
        raise ValueError("the question contains a NUL character")
    return v


Question = Annotated[str, Field(min_length=3, max_length=2000), AfterValidator(_question)]


class AskRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    question: Question = Field(description="The question about the requirements documents.",
                               examples=["How many days a week can employees work remotely?"])


class JobRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    questions: list[Question] = Field(min_length=1, max_length=MAX_JOB_QUESTIONS,
                                      description=f"1 to {MAX_JOB_QUESTIONS} questions, answered one after another.")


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


JobState = Literal["queued", "running", "done", "interrupted"]


class JobItem(BaseModel):
    question: str
    status: Literal["pending", "ok", "error"]
    response: AskResponse | None = None
    error: str | None = None


class JobAccepted(BaseModel):
    job_id: str
    status: JobState
    status_url: str


class JobStatus(BaseModel):
    job_id: str
    status: JobState = Field(description="queued -> running -> done; interrupted: the server stopped while it ran "
                                         "(the job is not resumed, submit it again)")
    total: int
    done: int = Field(description="questions finished, with an answer or with an error")
    failed: int
    cost_usd: float
    created_at: str
    started_at: str | None = None
    finished_at: str | None = None
    error: str | None = None
    items: list[JobItem]


class ErrorResponse(BaseModel):
    error: Literal["unauthorized", "validation_error", "rate_limited", "budget_exceeded", "limits_unavailable",
                   "not_found", "internal_error"]
    detail: str | list
    retry_after_s: int | None = None
