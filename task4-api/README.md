# Task 4: the agent as a hardened API

The agent of task 3 (`../task3-agent`, which searches the corpus of task 2) behind an HTTP API. Nothing is copied: the
API imports the agent as it is and wraps it.

```
client -> POST /v1/ask (X-API-Key) -> agent of task 3 (async loop) -> JSON answer
```

Status: step 1.3 of the case (FastAPI endpoints, schemas, API keys, SSE stream). Cache, rate limit, background jobs and
deployment come in the next sub-steps.

## Run

Set up task 3 first (its README: venv, index of task 2), then:

```bash
cd task4-api
../task3-agent/.venv/bin/pip install -r requirements.txt
# .env in the repository root: OPENROUTER_API_KEY=... and API_KEYS=client_id:key (see ../.env.example)
../task3-agent/.venv/bin/uvicorn api.app:app --port 8040
```

```bash
curl -s localhost:8040/health
curl -s -X POST localhost:8040/v1/ask -H "X-API-Key: $KEY" -H 'Content-Type: application/json' \
     -d '{"question": "How many days a week can employees work remotely?"}'
```

The OpenAPI schema is at `/docs` and `/openapi.json`.

## Endpoints

| method | path | what |
|---|---|---|
| GET | `/health` | the server is up: model, system prompt version, whether the TMS MCP server is connected (no key) |
| POST | `/v1/ask` | `{"question": "..."}` -> `AskResponse`: answer, `complete`, `stop_reason`, usage (steps, tokens, cost), tool calls, `run_id` of the trace |
| POST | `/v1/ask/stream` | the same question -> Server-Sent Events while the agent works (below) |

### The stream (`/v1/ask/stream`)

```bash
curl -N -X POST localhost:8040/v1/ask/stream -H "X-API-Key: $KEY" -H 'Content-Type: application/json' \
     -d '{"question": "How many days a week can employees work remotely?"}'
```

| event | data | when |
|---|---|---|
| `start` | `run_id`, `model`, `prompt_version` | first |
| `step` | `step` | a model call starts |
| `token` | `step`, `text` | a piece of the model's text, as the model writes it |
| `tool_start` / `tool` | `step`, `name` (+ `ok`, `error_kind`) | a tool runs / its result |
| `done` | the `AskResponse` | last: the final answer |
| `error` | `error: internal_error` | last, instead of `done`, when the agent crashed |

- Every stream ends with exactly one `done` or `error`. The `done` answer is the one to keep: it can differ from the
  tokens (a receipt of changes is added; a limit turns it into a partial result).
- 401 and 422 are checked before the stream starts and come as ordinary JSON.
- `: ping` comments every 15 s of silence keep proxies from closing the connection.
- If the client disconnects, the agent is cancelled: no more model calls are paid for, the trace ends with
  `stop_reason: cancelled`.
- The model call streams (`stream=True` with the usage in the last chunk). A failed call is retried only before the first
  token: after it a retry would send the text twice, so the request ends as a partial result (`model_error`).
- The trace records `first_token` (its `t` is the time to the first token, used by the benchmark of step 2).

Errors are JSON with `error` and `detail`:

| status | when |
|---|---|
| 401 `unauthorized` | no `X-API-Key` or an unknown key |
| 422 `validation_error` | the body does not match the schema: no/blank/too long (>2000) question, an unknown field, not JSON. Never 500 |
| 500 `internal_error` | an unexpected error; the client gets no details, the server log has the traceback |

A partial answer (a limit of task 3 or the model service down) is 200 with `complete: false` and the `stop_reason`.

## How it works

- **Async**: the agent loop of task 3 is a coroutine (`arun_agent`) on `AsyncOpenAI`; the tools (Chroma, SQLite, the
  MCP client) run in worker threads, so one slow request does not hold the others (`tests/test_api.py`: two requests
  of 0.5 s answer together in ~0.5 s).
- **Made once, in the lifespan** (`api/runtime.py`): the `AsyncOpenAI` client, the corpus with its search models
  (loaded before the first request), the connection to the TMS MCP server. **Per request**: the session (which passages
  this request saw), the tools bound to it, the trace (`traces/<run_id>.jsonl`, with the `client_id` of the key).
- **API keys**: `API_KEYS=client_id:key,...`; a key has at least 16 characters and is compared in constant time.
  The placeholder of `.env.example` is refused, and the server does not start without keys.
- **Changes are declined**: the API has no person to confirm a new test case yet, so `create_test_ticket` gets
  `not_confirmed` and writes nothing (as task 3 without a terminal). Confirmation through the API is step 3.
- The model is a FastAPI dependency (`get_model`): the tests replace it with `app.dependency_overrides`, so they never
  call the network.

## Tests (no network, no key)

```bash
for t in tests/test_*.py; do ../task3-agent/.venv/bin/python $t | tail -1; done
```
