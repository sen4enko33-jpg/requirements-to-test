"""Long tasks in the background (task 4, step 1.6): a batch of questions answered one after another.

    POST /v1/jobs {"questions": [...]}  -> 202 {"job_id", "status_url"}; the work starts after the response is sent
    GET  /v1/jobs/{job_id}               -> JobStatus: queued / running / done / interrupted, progress, the answers

How it runs: FastAPI BackgroundTasks, in the same process as the API, after the 202 is sent. The state of a job is one
JSON value in Redis (job:<id>, TTL 7 days), written after every question, so the status survives a restart of the
server and can be read from any instance.

What a restart does: the task itself lives only in the memory of the process. A job that was queued or running when the
server stopped is NOT resumed: at the next start the server marks it `interrupted` (with the questions answered so far
kept), and the client submits the rest again. On a graceful stop uvicorn first waits for running background tasks (up
to --timeout-graceful-shutdown); a job cut there (its task cancelled) is marked interrupted at once, a job lost in a crash
or a kill stays `running` in Redis until the next start marks it. Its budget reservation stays (the real cost is
unknown), so an interrupted job never makes the daily budget look larger than it is.

Why BackgroundTasks and not a queue with a worker: one process, no second service to deploy and watch, and the job only
calls the same agent as /v1/ask. A queue (arq, RQ, Celery) would survive a restart and could resume or retry jobs, but
resuming needs every step to be safe to repeat: re-asking a question is (a cache hit, or one more model call), while a
change in the TMS would not be (step 3 makes changes possible through the API). For batches of at most 20 questions that
take a minute or two, losing an interrupted job and saying so honestly is cheaper than a worker; with longer jobs or
several API instances a queue would be the right choice.

Who sees a job: only the API key that created it; for any other key it does not exist (404, the same answer as for an
unknown id, so ids of other clients cannot be probed). Ids are random (uuid4)."""
from __future__ import annotations

import asyncio
import json
import logging
import uuid
from datetime import datetime, timezone

from . import metrics
from .limits import LimitsUnavailable

log = logging.getLogger("api.jobs")
PREFIX = "job:"
TTL_S = 7 * 86400
ACTIVE = ("queued", "running")


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class JobStore:
    """redis: a redis.asyncio client; None = no jobs (503, like the limits)."""

    def __init__(self, redis, ttl_s: int = TTL_S):
        self.redis, self.ttl_s = redis, ttl_s

    async def create(self, client_id: str, questions: list[str]) -> dict:
        job = {"job_id": uuid.uuid4().hex, "client_id": client_id, "status": "queued", "total": len(questions),
               "done": 0, "failed": 0, "cost_usd": 0.0, "created_at": _now(), "started_at": None, "finished_at": None,
               "error": None, "items": [{"question": q, "status": "pending", "response": None, "error": None}
                                        for q in questions]}
        await self.save(job)
        return job

    async def save(self, job: dict) -> None:
        await self._call("set", PREFIX + job["job_id"], json.dumps(job, ensure_ascii=False), ex=self.ttl_s)

    async def get(self, job_id: str) -> dict | None:
        raw = await self._call("get", PREFIX + job_id)
        return json.loads(raw) if raw is not None else None

    async def _call(self, command: str, *args, **kw):
        """Redis missing or failing -> LimitsUnavailable (503): without its store a job can neither start nor be read."""
        if self.redis is None:
            raise LimitsUnavailable("Redis is not connected")
        try:
            return await getattr(self.redis, command)(*args, **kw)
        except Exception as e:                                             # noqa: BLE001
            log.warning("jobs: Redis failed: %s: %s", type(e).__name__, e)
            raise LimitsUnavailable(str(e)) from e

    async def recover(self) -> int:
        """At start: jobs that were queued or running when the server stopped are marked interrupted -> how many."""
        if self.redis is None:
            return 0
        n = 0
        try:
            async for key in self.redis.scan_iter(match=PREFIX + "*", count=200):
                raw = await self.redis.get(key)
                if raw is None:
                    continue
                job = json.loads(raw)
                if job.get("status") in ACTIVE:
                    mark_interrupted(job, "the server restarted while the job was waiting or running; it is not "
                                          "resumed, submit the unanswered questions again")
                    await self.save(job)
                    n += 1
        except Exception as e:                                             # noqa: BLE001 - the server still starts
            log.warning("jobs: could not check old jobs at start: %s: %s", type(e).__name__, e)
        if n:
            log.warning("%d job(s) were interrupted by the last stop of the server", n)
        return n


def mark_interrupted(job: dict, why: str) -> None:
    job.update(status="interrupted", finished_at=_now(), error=why)


async def run_job(store: JobStore, job: dict, ask, settle) -> dict:
    """Answer the questions of the job one by one. ask(question) -> AskResponse; settle(cost_usd) gives back the unused
    part of the budget reservation at the end. A question that fails is recorded as an error and the job goes on.
    Cancelled (the server stops): the job is marked interrupted, the reservation is kept."""
    job.update(status="running", started_at=_now())
    metrics.JOBS.labels("queued").dec()
    metrics.JOBS.labels("running").inc()
    await store.save(job)
    try:
        for item in job["items"]:
            try:
                response = await ask(item["question"])
                item.update(status="ok", response=response.model_dump())
                job["cost_usd"] = round(job["cost_usd"] + response.usage.cost_usd, 6)
            except asyncio.CancelledError:
                raise
            except Exception as e:                                # noqa: BLE001 - one question, not the whole job
                log.exception("job %s: a question failed", job["job_id"])
                item.update(status="error", error="internal error; the server log has the details")
                job["failed"] += 1
            job["done"] += 1
            await store.save(job)
        job.update(status="done", finished_at=_now())
        await store.save(job)
        await settle(job["cost_usd"])
    except asyncio.CancelledError:
        mark_interrupted(job, "the server stopped while the job was running; it is not resumed")
        try:
            await asyncio.shield(store.save(job))
        finally:
            raise
    finally:
        metrics.JOBS.labels("running").dec()
    return job
