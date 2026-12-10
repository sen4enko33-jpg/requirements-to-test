"""Metrics of the API by the four golden signals (task 4, step 4.2), in the Prometheus format.

They are served on their own port (METRICS_PORT, default 9100), not by the API: like Redis, the port is not published
by compose, so only what runs in the compose network (Prometheus, step 4.3) reads them. Nothing here needs a key: the
labels are the client_id of a key (never the key), routes, kinds and reasons - no question, no answer, no personal data.

  latency     agent_http_request_duration_seconds{route}       every request, by route
              agent_model_call_duration_seconds                 every model call (retries included)
              agent_stage_duration_seconds{stage}               search stages (embed, vector, bm25, rerank), guardrails
  traffic     agent_http_requests_total{route,method,status}
              agent_answers_total{client_id,stop_reason,cached,dont_know}
              agent_tokens_total{kind}, agent_cost_usd_total{client_id}, agent_tool_calls_total{tool,outcome}
  errors      agent_model_calls_total{outcome}                  ok / error (after the retries)
              agent_provider_errors_total{kind}                 every failed attempt: http_429 of the provider, http_5xx,
                                                                timeout, connection
              agent_guardrail_events_total{kind,action}         pii masked, injection blocked / removed, citation removed
              5xx: agent_http_requests_total{status=~"5.."}; "I don't know": agent_answers_total{dont_know="true"}
  saturation  agent_limit_rejections_total{kind}                our 429 (rate_limited, budget_exceeded), 503 (no Redis)
              agent_budget_spent_usd{client_id}, agent_budget_daily_usd    today's spending against the daily budget
              agent_jobs{state}                                 background jobs queued / running
              agent_http_requests_in_flight
              agent_changes_total{outcome}                      changes proposed / approved / rejected (step 3.3)

The agent's own metrics are read from its trace (record_trace): one place that already has every model call, tool call
and guardrail event, so the metrics and the traces cannot disagree."""
from __future__ import annotations

from prometheus_client import (CollectorRegistry, Counter, Gauge, Histogram, disable_created_metrics, generate_latest,
                               start_http_server)

from .settings import import_task3
from .users import USER_PREFIX

import_task3()
from agent.answers import is_dont_know  # noqa: E402

disable_created_metrics()                 # no *_created series: a timestamp per series that nothing here reads
REGISTRY = CollectorRegistry()
SECONDS = (0.05, 0.1, 0.25, 0.5, 1, 2, 3, 5, 8, 13, 20, 30, 60, 120)
FAST = (0.001, 0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2, 5)

HTTP_REQUESTS = Counter("agent_http_requests_total", "HTTP requests", ["route", "method", "status"], registry=REGISTRY)
HTTP_LATENCY = Histogram("agent_http_request_duration_seconds", "Time to the response headers", ["route"],
                         buckets=SECONDS, registry=REGISTRY)
IN_FLIGHT = Gauge("agent_http_requests_in_flight", "HTTP requests being handled", registry=REGISTRY)

ANSWERS = Counter("agent_answers_total", "Answers of the agent", ["client_id", "stop_reason", "cached", "dont_know"],
                  registry=REGISTRY)
MODEL_CALLS = Counter("agent_model_calls_total", "Model calls, after their retries", ["outcome"], registry=REGISTRY)
MODEL_LATENCY = Histogram("agent_model_call_duration_seconds", "One model call, retries included", buckets=SECONDS,
                          registry=REGISTRY)
PROVIDER_ERRORS = Counter("agent_provider_errors_total", "Failed attempts of model calls by kind (retried or not)",
                          ["kind"], registry=REGISTRY)
FALLBACKS = Counter("agent_model_fallbacks_total", "Model calls that went to a fallback model after the main one failed "
                    "(step 5.1), by the model that took them and whether it answered", ["model", "outcome"], registry=REGISTRY)
TOKENS = Counter("agent_tokens_total", "Tokens of the model", ["kind"], registry=REGISTRY)
COST = Counter("agent_cost_usd_total", "Money spent on the model", ["client_id"], registry=REGISTRY)
TOOL_CALLS = Counter("agent_tool_calls_total", "Tool calls by outcome (ok or the error kind)", ["tool", "outcome"],
                     registry=REGISTRY)
STAGES = Histogram("agent_stage_duration_seconds", "Stages inside tool calls and the guardrails", ["stage"],
                   buckets=FAST, registry=REGISTRY)
GUARDRAILS = Counter("agent_guardrail_events_total", "Guardrail events", ["kind", "action"], registry=REGISTRY)
CHANGES = Counter("agent_changes_total", "Changes proposed and decided by a person", ["outcome"], registry=REGISTRY)

LIMITED = Counter("agent_limit_rejections_total", "Requests refused by the limits of the API", ["kind"],
                  registry=REGISTRY)
BUDGET_SPENT = Gauge("agent_budget_spent_usd", "Spent today (UTC) by an API key, reservations included", ["client_id"],
                     registry=REGISTRY)
BUDGET_DAILY = Gauge("agent_budget_daily_usd", "The daily budget of every API key", registry=REGISTRY)
JOBS = Gauge("agent_jobs", "Background jobs of this process", ["state"], registry=REGISTRY)


# The series the alerts and the dashboards divide by exist from the start at 0: a series that appears only with its first
# event makes rate() and ratios empty until then (an alert on the 429 share could not fire on the first burst).
for _k in ("http_429", "http_500", "http_502", "http_503", "timeout", "connection"):
    PROVIDER_ERRORS.labels(_k)
for _k in ("ok", "error"):
    MODEL_CALLS.labels(_k)
for _k in ("rate_limited", "budget_exceeded", "limits_unavailable"):
    LIMITED.labels(_k)
for _k in ("queued", "running"):
    JOBS.labels(_k)
for _k, _a in (("injection", "blocked"), ("injection", "removed"), ("citation", "removed"), ("pii", "masked")):
    GUARDRAILS.labels(_k, _a)


def route_of(request) -> str:
    """The route template (/v1/changes/{change_id}/approve), never the raw path: an id in a label would make a series
    per request."""
    route = request.scope.get("route")
    return getattr(route, "path", None) or "unmatched"


def client_label(client_id: str) -> str:
    """The client_id as a label: users of the chat UI (user:<name>) are one label, `users`, so no name is a label."""
    return "users" if client_id.startswith(USER_PREFIX) else client_id


def record_trace(events: list[dict], client_id: str | None) -> None:
    """The metrics of one request of the agent, from the events of its trace."""
    for e in events:
        ev = e.get("event")
        if ev == "model":
            MODEL_CALLS.labels("error" if e.get("error") else "ok").inc()
            MODEL_LATENCY.observe(e.get("latency_s") or 0.0)
            for kind in e.get("attempt_errors") or []:
                PROVIDER_ERRORS.labels(kind).inc()
            if e.get("failed_over"):
                FALLBACKS.labels(e.get("model") or "?", "error" if e.get("error") else "ok").inc()
            TOKENS.labels("in").inc(e.get("tokens_in") or 0)
            TOKENS.labels("out").inc(e.get("tokens_out") or 0)
            TOKENS.labels("cached").inc(e.get("tokens_cached") or 0)
            if client_id:
                COST.labels(client_label(client_id)).inc(e.get("cost_usd") or 0.0)
        elif ev == "tool":
            TOOL_CALLS.labels(e.get("name") or "?", "ok" if e.get("ok") else (e.get("error_kind") or "error")).inc()
            for stage, s in (e.get("stages") or {}).items():
                STAGES.labels(stage[:-2] if stage.endswith("_s") else stage).observe(s)
        elif ev in ("api", "start") and e.get("guard_s") is not None:
            STAGES.labels("guard").observe(e["guard_s"])
        elif ev == "guardrail":
            GUARDRAILS.labels(e.get("kind") or "?", e.get("action") or ("masked" if e.get("kind") == "pii" else "?")).inc()
        elif ev == "confirm" and e.get("pending"):
            CHANGES.labels("proposed").inc()
        elif ev == "stop":
            reason = e.get("stop_reason") or "?"
            if reason == "approved":
                continue                                    # an approval is counted by changes(), not as an answer
            ANSWERS.labels(client_label(client_id) if client_id else "?", reason, str(bool(e.get("cached"))).lower(),
                           str(reason == "answered" and is_dont_know(e.get("answer"))).lower()).inc()


def change_decided(status: str) -> None:
    """done / duplicate / failed / unknown (an approval) or rejected."""
    CHANGES.labels("rejected" if status == "rejected" else f"approved_{status}").inc()


async def observe_budget(limiter, client_id: str) -> None:
    try:
        if client_id.startswith(USER_PREFIX):
            return                                      # per user it would carry the name; total is in COST
        BUDGET_SPENT.labels(client_id).set(await limiter.spent_today(client_id))
    except Exception:                                   # noqa: BLE001 - a metric must never fail a request
        pass


def render() -> bytes:
    return generate_latest(REGISTRY)


def serve(port: int, addr: str = "0.0.0.0"):
    """The metrics server, in a thread of this process (one uvicorn worker) -> (server, thread)."""
    return start_http_server(port, addr=addr, registry=REGISTRY)
