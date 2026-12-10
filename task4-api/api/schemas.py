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


class PendingChange(BaseModel):
    change_id: str = Field(description="Secret id of the change: single use, only for the API key that proposed it.")
    tool: str
    args: dict = Field(description="Exactly what will be run on approval.")
    preview: str
    expires_at: str
    approve_url: str
    reject_url: str


class AskResponse(BaseModel):
    answer: str
    complete: bool = Field(description="False when a limit or a model error stopped the agent: the answer is partial.")
    stop_reason: str
    usage: Usage
    tool_calls: list[ToolCallInfo]
    run_id: str = Field(description="Id of the trace of this request.")
    prompt_version: str
    model: str = Field(description="The model that answered: a fallback when the main one failed (step 5.1).")
    failed_over: list[str] = Field(default_factory=list, description=(
        "The models that failed in this request before a fallback answered (empty: the main model answered)."))
    cached: bool = Field(False, description="True: the answer came from the cache; usage is then zero (nothing was spent).")
    cached_run_id: str | None = Field(None, description="For a cached answer: the run id of the request that made it.")
    pending_changes: list[PendingChange] = Field(default_factory=list, description=(
        "Changes the agent proposed: nothing has changed yet. POST approve_url runs exactly these arguments; "
        "reject_url drops the change; unapproved changes expire."))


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


class ChangeResult(BaseModel):
    change_id: str
    status: Literal["done", "duplicate", "failed", "unknown", "rejected"] = Field(description=(
        "done: written; duplicate: the same test case existed, nothing written; failed: did not run; unknown: it ran "
        "and failed, check the TMS before trying again; rejected: dropped, nothing written"))
    tool: str
    result: dict | None = None
    error_kind: str | None = None
    error: str | None = None
    receipt: str | None = Field(None, description="What changed, written by the code.")
    run_id: str | None = Field(None, description="Id of the trace of the approval.")


class LoginRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    username: str = Field(min_length=1, max_length=64)
    password: str = Field(min_length=1, max_length=256)


class LoginResponse(BaseModel):
    api_key: str = Field(description="Send it as X-API-Key on /v1; it works until expires_in_s or POST /auth/logout.")
    username: str
    role: str = Field(description="product: requirements and test cases; policies: company policies only (api/roles.py)")
    expires_in_s: int


class ErrorResponse(BaseModel):
    error: Literal["unauthorized", "forbidden", "validation_error", "rate_limited", "budget_exceeded", "limits_unavailable",
                   "not_found", "changes_unavailable", "model_unavailable", "internal_error"]
    detail: str | list
    retry_after_s: int | None = None
    run_id: str | None = None
