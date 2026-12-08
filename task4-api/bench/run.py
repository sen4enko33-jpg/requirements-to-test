"""Benchmark of the API (task 4, step 2): latency (TTFT, end-to-end, p50 / p99, split by stage) and the usage of every
request, on the real model. Costs money: about $0.0008 per request with gpt-4o-mini (~$0.055 for the default run).

    cd task4-api && ../task3-agent/.venv/bin/python -m bench.run --repeat 3      # needs Redis (REDIS_URL) and ../.env

What it does:
  1. starts the API (uvicorn, a subprocess) with the cache OFF (CACHE_TTL_S=0: the agent is measured, not the cache),
     limits high enough for the run, a random API key of its own and the traces in the run folder;
  2. the FIRST request after the start is the cold one and is reported on its own (the search models are already loaded
     by the lifespan; cold = the first connection to the model provider, first code paths);
  3. asks every question `--repeat` times through POST /v1/ask/stream (what a user sees): TTFT = time to the first
     `token` event (the first text of the answer: an agent step that only calls tools sends no text), end-to-end = time
     to the `done` event; both measured by the client;
  4. reads the trace of every request (run_id from `done`): time of the model calls, the time to the first token of
     the model, the tools, and inside search_corpus the embedding, vector search, BM25 and the reranker;
  5. writes bench/runs/<date-time>/: results.jsonl (one row per request), summary.json, summary.md. The traces stay
     in the run folder but are not committed (they hold the passages of the documents).

A request counts only when it finished normally: HTTP 200, a `done` event, and not `model_error` (the model service
did not answer: a partial result, its time says nothing about the agent). The machine must stay awake: on macOS the
benchmark runs `caffeinate -i` while it works, and a request during which the wall clock moved more than the
monotonic clock (the machine slept) is marked `slept` and left out (the first run, 20261208-115537, lost 22 of 67
requests that way: see its NOTE.md).

Percentiles: nearest-rank. With n requests p99 is the value below which 99 % of them are; for n < 100 that is the
slowest request, which the summary says."""
from __future__ import annotations

import argparse
import json
import math
import os
import secrets
import shutil
import signal
import statistics
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parents[1]
REPO = ROOT.parent
TESTSET = REPO / "task2-rag" / "rag" / "eval" / "testset.jsonl"
# 22 different questions of the test set of task 2: 16 answerable, 3 traps (a near miss in the corpus), 3 without an
# answer in the corpus (the agent should say it does not know: these are real traffic too)
QUESTION_IDS = [f"t{i:02d}" for i in range(1, 17)] + ["p01", "p02", "p03", "n01", "n02", "n03"]
STAGES = ("embed_query_s", "vector_s", "bm25_s", "rerank_s")


def load_questions(ids=QUESTION_IDS, path=TESTSET) -> list[dict]:
    rows = {r["id"]: r for r in (json.loads(l) for l in path.read_text(encoding="utf-8").splitlines() if l.strip())}
    return [{"id": i, "category": rows[i]["category"], "question": rows[i]["question"]} for i in ids]


# --- one request through the stream
def parse_sse(lines) -> "iter[tuple[str, dict]]":
    """Lines of an SSE body -> (event, data) pairs; comments (": ping") are skipped."""
    event, data = None, []
    for line in lines:
        if line == "":
            if event is not None:
                yield event, json.loads("\n".join(data)) if data else {}
            event, data = None, []
        elif line.startswith(":"):
            continue
        elif line.startswith("event:"):
            event = line[6:].strip()
        elif line.startswith("data:"):
            data.append(line[5:].strip())
    if event is not None:
        yield event, json.loads("\n".join(data)) if data else {}


SLEEP_GAP_S = 5.0          # wall clock ahead of the monotonic clock by more than this: the machine slept


def ask(client: httpx.Client, key: str, question: str, clock=time.perf_counter, wall=time.time) -> dict:
    """One question through POST /v1/ask/stream -> client-side times and the final AskResponse (or the error).
    slept: the wall clock moved SLEEP_GAP_S more than the monotonic one (perf_counter stops while macOS sleeps)."""
    t0, w0 = clock(), wall()

    def slept():
        return (wall() - w0) - (clock() - t0) > SLEEP_GAP_S

    ttft = None
    done, error, status = None, None, None
    with client.stream("POST", "/v1/ask/stream", headers={"X-API-Key": key}, json={"question": question},
                       timeout=180) as r:
        status = r.status_code
        if status != 200:
            r.read()
            return {"status": status, "error": r.text[:300], "e2e_s": clock() - t0, "ttft_s": None, "slept": slept()}
        for event, data in parse_sse(r.iter_lines()):
            if event == "token" and ttft is None:
                ttft = clock() - t0
            elif event == "done":
                done = data
            elif event == "error":
                error = data
    return {"status": status, "e2e_s": clock() - t0, "ttft_s": ttft, "done": done, "error": error, "slept": slept()}


# --- what the trace says about one request
def breakdown(events: list[dict]) -> dict:
    """The events of one trace -> seconds by stage. model_s: all model calls; model_ttft_s: from the start of the
    request to the first token of the model (trace time); search_s / search stages: search_corpus; tools_other_s: every
    other tool (get_passage, the TMS ...)."""
    out = {"model_s": 0.0, "model_calls": 0, "tokens_cached": 0, "search_s": 0.0, "searches": 0, "tools_other_s": 0.0, "tools_other": [],
           "prefetch_used": 0, "prefetch_unused": 0,
           **{s: 0.0 for s in STAGES}, "model_ttft_s": None, "server_s": None}
    start = next((e["t"] for e in events if e["event"] == "start"), None)
    for e in events:
        if e["event"] == "model":
            out["model_s"] += e.get("latency_s") or 0.0
            out["model_calls"] += 1
            out["tokens_cached"] += e.get("tokens_cached") or 0
        elif e["event"] == "tool" or e["event"] == "prefetch":
            if e["event"] == "prefetch" or e.get("prefetch"):     # the search before the first model call (step 2.4)
                out["prefetch_used" if e["event"] == "tool" else "prefetch_unused"] += 1
            if e["event"] == "prefetch" or e["name"] == "search_corpus":
                out["search_s"] += e.get("latency_s") or 0.0
                out["searches"] += 1
                for s in STAGES:
                    out[s] += (e.get("stages") or {}).get(s, 0.0)
            else:
                out["tools_other_s"] += e.get("latency_s") or 0.0
                out["tools_other"].append(e["name"])
        elif e["event"] == "first_token" and out["model_ttft_s"] is None and start is not None:
            out["model_ttft_s"] = round(e["t"] - start, 3)
        elif e["event"] == "stop" and start is not None:
            out["server_s"] = round(e["t"] - start, 3)
    out["search_other_s"] = max(0.0, out["search_s"] - sum(out[s] for s in STAGES))   # fusion, filters, formatting
    return {k: (round(v, 4) if isinstance(v, float) else v) for k, v in out.items()}


def read_trace(trace_dir: Path, run_id: str) -> list[dict]:
    p = trace_dir / f"{run_id}.jsonl"
    return [json.loads(l) for l in p.read_text(encoding="utf-8").splitlines() if l.strip()] if p.exists() else []


def row(q: dict, run: int, cold: bool, r: dict, trace_dir: Path) -> dict:
    d = r.get("done") or {}
    u = d.get("usage") or {}
    b = breakdown(read_trace(trace_dir, d["run_id"])) if d.get("run_id") else {}
    e2e = r["e2e_s"]
    known = (b.get("model_s") or 0) + (b.get("search_s") or 0) + (b.get("tools_other_s") or 0)
    return {"id": q["id"], "category": q["category"], "run": run, "cold": cold, "status": r["status"],
            "ok": (r["status"] == 200 and bool(d) and not r.get("error") and d.get("stop_reason") != "model_error"
                   and not r.get("slept")),
            "slept": bool(r.get("slept")), "cached": d.get("cached"),
            "stop_reason": d.get("stop_reason"), "complete": d.get("complete"),
            "ttft_s": round(r["ttft_s"], 3) if r["ttft_s"] is not None else None, "e2e_s": round(e2e, 3),
            "steps": u.get("steps"), "tool_calls": [c["name"] for c in d.get("tool_calls", [])],
            "tokens_in": u.get("tokens_in"), "tokens_out": u.get("tokens_out"), "cost_usd": u.get("cost_usd"),
            **b, "overhead_s": round(max(0.0, e2e - known), 4) if b else None,
            "run_id": d.get("run_id"), "answer": d.get("answer"), "error": r.get("error")}


# --- statistics
def percentile(values: list[float], p: float) -> float | None:
    """Nearest rank: the smallest value with at least p % of the values at or below it."""
    v = sorted(x for x in values if x is not None)
    if not v:
        return None
    return v[max(0, math.ceil(p / 100 * len(v)) - 1)]


def stats(values) -> dict:
    v = [x for x in values if x is not None]
    if not v:
        return {"n": 0}
    return {"n": len(v), "mean": round(statistics.fmean(v), 3), "p50": round(percentile(v, 50), 3),
            "p90": round(percentile(v, 90), 3), "p99": round(percentile(v, 99), 3), "max": round(max(v), 3)}


def summarize(rows: list[dict], meta: dict) -> dict:
    warm = [r for r in rows if not r["cold"] and r["ok"]]
    cold = [r for r in rows if r["cold"]]
    metrics = ("ttft_s", "e2e_s", "model_s", "model_ttft_s", "search_s", *STAGES, "search_other_s", "tools_other_s",
               "overhead_s")
    total = {m: sum(r.get(m) or 0 for r in warm) for m in ("e2e_s", "model_s", "search_s", "tools_other_s", "overhead_s",
                                                          *STAGES, "search_other_s")}
    share = {m: round(total[m] / total["e2e_s"], 3) for m in total if m != "e2e_s"} if total["e2e_s"] else {}
    costs = [r["cost_usd"] for r in warm if r["cost_usd"] is not None]
    return {**meta, "requests": len(rows), "warm": len(warm), "failed": sum(not r["ok"] for r in rows),
            "failed_ids": [f"{r['id']}/run{r['run']}" + (" (slept)" if r.get("slept") else f" ({r['stop_reason'] or r['status']})")
                           for r in rows if not r["ok"]],
            "slept": sum(bool(r.get("slept")) for r in rows),
            "cached": sum(bool(r["cached"]) for r in rows),
            "no_text_token": sum(r["ttft_s"] is None for r in warm),
            "latency": {m: stats([r.get(m) for r in warm]) for m in metrics},
            "share_of_e2e": share,
            "cold": [{k: r.get(k) for k in ("id", "ttft_s", "e2e_s", "model_s", "model_ttft_s", "search_s", "rerank_s",
                                            "overhead_s", "steps")} for r in cold],
            "usage": {"tokens_in": stats([r["tokens_in"] for r in warm]), "tokens_out": stats([r["tokens_out"] for r in warm]),
                      "tokens_cached": stats([r.get("tokens_cached") for r in warm]),
                      "steps": stats([r["steps"] for r in warm]), "searches": stats([r["searches"] for r in warm]),
                      "cost_usd": {"mean": round(statistics.fmean(costs), 6) if costs else None,
                                   "total": round(sum(r["cost_usd"] or 0 for r in rows), 6)}},
            "stop_reasons": {s: sum(r["stop_reason"] == s for r in rows) for s in sorted({r["stop_reason"] for r in rows if r["stop_reason"]})}}


def markdown(s: dict) -> str:
    L = s["latency"]
    lines = [f"# Benchmark {s['run']}", "",
             f"Model `{s['model']}`, prompt `{s['prompt_version']}`, {s['questions']} questions x {s['repeat']} runs + 1 cold "
             f"request = {s['requests']} requests through `POST /v1/ask/stream`, cache off. Failed (left out of the numbers: "
             f"not 200, model_error or the machine slept): {s['failed']} {s['failed_ids'] or ''}, of them slept: {s['slept']}; "
             f"cached: {s['cached']}. Server start (process -> /health ok): {s['server_start_s']} s. Wall time of the run: "
             f"{s.get('wall_s')} s.", "",
             f"Warm requests (n = {s['warm']}; with n < 100 the p99 is the slowest request):", "",
             "| seconds | mean | p50 | p90 | p99 | max |", "|---|---|---|---|---|---|"]
    names = {"ttft_s": "TTFT (client, first text token)", "e2e_s": "end-to-end (client)", "model_s": "model calls",
             "model_ttft_s": "model: start -> first token (trace)", "search_s": "search_corpus (all)",
             "embed_query_s": "  embedding of the query", "vector_s": "  vector search", "bm25_s": "  BM25",
             "rerank_s": "  rerank", "search_other_s": "  fusion, formatting", "tools_other_s": "other tools",
             "overhead_s": "API, agent loop, network"}
    for m, name in names.items():
        x = L[m]
        if x.get("n"):
            lines.append(f"| {name} | {x['mean']} | {x['p50']} | {x['p90']} | {x['p99']} | {x['max']} |")
    lines += ["", "Share of the end-to-end time (sum over the warm requests):", "", "| stage | share |", "|---|---|"]
    lines += [f"| {names.get(k, k).strip()} | {v:.1%} |" for k, v in s["share_of_e2e"].items()]
    lines += ["", "Cold request (the first after the start):", "", "| " + " | ".join(s["cold"][0]) + " |",
              "|" + "---|" * len(s["cold"][0]), "| " + " | ".join(str(v) for v in s["cold"][0].values()) + " |"] if s["cold"] else []
    u = s["usage"]
    lines += ["", f"Usage per warm request: tokens in mean {u['tokens_in'].get('mean')} (p50 {u['tokens_in'].get('p50')}; "
              f"read from the provider's prompt cache: mean {u.get('tokens_cached', {}).get('mean')}), "
              f"out mean {u['tokens_out'].get('mean')}, steps mean {u['steps'].get('mean')}, searches mean "
              f"{u['searches'].get('mean')}; cost mean ${u['cost_usd']['mean']}, whole run ${u['cost_usd']['total']}.",
              f"Stop reasons: {s['stop_reasons']}. Requests without any text token (TTFT not measured): {s['no_text_token']}."]
    return "\n".join(lines) + "\n"


# --- the server of the run
def start_server(out: Path, key: str, port: int, redis_url: str, budget: float) -> tuple[subprocess.Popen, float]:
    env = {**os.environ, "API_KEYS": f"bench:{key}", "CACHE_TTL_S": "0", "RATE_LIMIT_PER_MINUTE": "1000",
           "DAILY_BUDGET_USD": str(budget), "REDIS_URL": redis_url, "API_TRACE_DIR": str(out / "traces")}
    log = (out / "server.log").open("w")
    t0 = time.perf_counter()
    proc = subprocess.Popen([sys.executable, "-m", "uvicorn", "api.app:app", "--port", str(port)], cwd=ROOT, env=env,
                            stdout=log, stderr=subprocess.STDOUT)
    base = f"http://127.0.0.1:{port}"
    while time.perf_counter() - t0 < 120:
        if proc.poll() is not None:
            raise SystemExit(f"the server stopped at start, see {out / 'server.log'}")
        try:
            h = httpx.get(base + "/health", timeout=1)
            if h.status_code == 200:
                if not h.json().get("limits"):
                    proc.terminate()
                    raise SystemExit(f"Redis at {redis_url} does not answer: start one (docker run -p 6379:6379 redis)")
                return proc, time.perf_counter() - t0
        except httpx.HTTPError:
            pass
        time.sleep(0.2)
    proc.terminate()
    raise SystemExit("the server did not start in 120 s")


def keep_awake():
    """macOS: `caffeinate -i -w <this pid>` keeps the machine from idle sleep while the benchmark runs (a closed lid
    still sleeps; the `slept` check catches that). Elsewhere: None."""
    exe = shutil.which("caffeinate")
    return subprocess.Popen([exe, "-i", "-w", str(os.getpid())]) if exe else None


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--repeat", type=int, default=3)
    ap.add_argument("--only", help="comma-separated question ids (default: the 22 of QUESTION_IDS)")
    ap.add_argument("--port", type=int, default=8077)
    ap.add_argument("--redis-url", default=os.environ.get("REDIS_URL", "redis://localhost:6379/0"))
    ap.add_argument("--budget", type=float, default=2.0, help="daily USD budget of the run's API key")
    ap.add_argument("--label", default="", help="a note written to the summary (e.g. 'before', 'after')")
    a = ap.parse_args(argv)
    qs = load_questions(a.only.split(",") if a.only else QUESTION_IDS)
    run = datetime.now().strftime("%Y%m%d-%H%M%S")
    out = ROOT / "bench" / "runs" / run
    out.mkdir(parents=True)
    key = secrets.token_hex(16)
    wall0 = time.time()
    awake = keep_awake()
    proc, start_s = start_server(out, key, a.port, a.redis_url, a.budget)
    rows = []
    try:
        with httpx.Client(base_url=f"http://127.0.0.1:{a.port}") as client:
            health = client.get("/health").json()
            plan = [(0, qs[0], True)] + [(r, q, False) for r in range(1, a.repeat + 1) for q in qs]
            for i, (r, q, cold) in enumerate(plan, 1):
                res = ask(client, key, q["question"])
                rows.append(row(q, r, cold, res, out / "traces"))
                x = rows[-1]
                print(f"[{i}/{len(plan)}] run {r} {q['id']}{' (cold)' if cold else ''}: {x['status']} "
                      f"ttft {x['ttft_s']} e2e {x['e2e_s']} steps {x['steps']} ${x['cost_usd']} {x['stop_reason']}",
                      flush=True)
    finally:
        if awake is not None:
            awake.terminate()
        proc.send_signal(signal.SIGINT)
        try:
            proc.wait(timeout=30)
        except subprocess.TimeoutExpired:
            proc.kill()
    with (out / "results.jsonl").open("w", encoding="utf-8") as f:
        for x in rows:
            f.write(json.dumps(x, ensure_ascii=False) + "\n")
    meta = {"run": run, "label": a.label, "model": health.get("model"), "prompt_version": health.get("prompt_version"),
            "prefetch": health.get("prefetch"), "questions": len(qs), "repeat": a.repeat, "server_start_s": round(start_s, 2),
            "question_ids": [q["id"] for q in qs], "wall_s": round(time.time() - wall0, 1),
            "kept_awake": awake is not None}
    s = summarize(rows, meta)
    (out / "summary.json").write_text(json.dumps(s, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    (out / "summary.md").write_text(markdown(s), encoding="utf-8")
    print("\n" + markdown(s))
    print(f"-> {out}")
    return 0 if s["failed"] == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
