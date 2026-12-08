"""Cost of 1000 requests from the real usage of a benchmark run (task 4, step 2). No model call, no money.

    cd task4-api && ../task3-agent/.venv/bin/python -m bench.cost bench/runs/<run>     -> bench/cost/<run>.md / .json

Every part of a request is counted, each in its own row:
  - the model: the cost the provider reported for every call (usage.cost), checked against tokens x the list price;
  - the embedding of the search query and the reranker: they run locally on the CPU of the API ($0 to a provider);
    their CPU time is measured (the trace), and what the same work would cost through a hosted API is shown beside it
    (tokens: the query ~ 4 characters a token; the reranker reads RERANK_TOP passages of the corpus' mean length);
  - the judge: not in the path of a request ($0 per request); it runs only in the manual evaluation.
Prices: bench/prices.yaml, with the date they were checked."""
from __future__ import annotations

import json
import statistics
import sys
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
REPO = ROOT.parent
CHUNKS = REPO / "task2-rag" / "rag" / "data" / "chunks.jsonl"
TASK3_CONFIG = REPO / "task3-agent" / "config.yaml"
TASK3_FULL_EVAL = REPO / "task3-agent" / "evals" / "runs" / "20261128-164246" / "summary.json"   # 49 tasks x 3, v9
RERANK_TOP = 20                  # passages the reranker reads per search (task2-rag/rag/retrieval/factory.py)
CHARS_PER_TOKEN = 4
HIT_RATES = (0.0, 0.2, 0.5)


def mean_chunk_tokens(path: Path = CHUNKS) -> float:
    return statistics.fmean(json.loads(l)["n_tokens"] for l in path.read_text(encoding="utf-8").splitlines() if l.strip())


def per_request(rows: list[dict], questions: dict[str, str]) -> dict:
    """Means over the counted requests (finished normally, not the cold one)."""
    rows = [r for r in rows if r["ok"] and not r["cold"]]
    m = lambda k: statistics.fmean((r.get(k) or 0) for r in rows)          # noqa: E731
    q_tokens = statistics.fmean(len(questions[r["id"]]) / CHARS_PER_TOKEN for r in rows)
    return {"n": len(rows), "cost_usd": m("cost_usd"), "tokens_in": m("tokens_in"), "tokens_out": m("tokens_out"),
            "steps": m("steps"), "searches": m("searches"), "embed_query_s": m("embed_query_s"), "rerank_s": m("rerank_s"),
            "query_tokens": q_tokens}


def compute(pr: dict, prices: dict, chunk_tokens: float, max_cost_usd: float, daily_budget_usd: float = 1.0,
            eval_summary: dict | None = None) -> dict:
    p = prices["model"]
    k = 1000
    model_list = (pr["tokens_in"] * p["input"] + pr["tokens_out"] * p["output"]) / 1e6
    input_part = pr["tokens_in"] * p["input"] / 1e6
    out_part = pr["tokens_out"] * p["output"] / 1e6
    # the provider bills a cached input token at input_cache_read: the share of cached input tokens that explains the
    # reported cost (an inference: the cached tokens are not recorded yet)
    saving_per_cached = pr["tokens_in"] * (p["input"] - p["input_cache_read"]) / 1e6
    implied_cached = (model_list - pr["cost_usd"]) / saving_per_cached if saving_per_cached else None
    emb_tokens = pr["searches"] * pr["query_tokens"]
    rr_tokens = pr["searches"] * RERANK_TOP * (chunk_tokens + pr["query_tokens"])
    hosted_rerank = []
    for h in prices["rerank_hosted"]:
        per = pr["searches"] * h["per_request"] if "per_request" in h else rr_tokens * h["input"] / 1e6
        hosted_rerank.append({"id": h["id"], "per_request_usd": per, "per_1000_usd": per * k})
    emb_hosted = emb_tokens * prices["embedding_hosted"]["input"] / 1e6
    total = pr["cost_usd"]                                  # local embedding and rerank: $0 to a provider
    out = {
        "requests_measured": pr["n"], "prices_checked": str(prices["checked"]),
        "per_request": pr,
        "model": {"reported_per_1000_usd": pr["cost_usd"] * k, "list_price_per_1000_usd": model_list * k,
                  "input_share_of_list": input_part / model_list if model_list else None,
                  "reported_share_of_list": pr["cost_usd"] / model_list if model_list else None,
                  "implied_cached_input_share": (min(1.0, max(0.0, implied_cached)) if implied_cached is not None else None),
                  "output_part_per_1000_usd": out_part * k},
        "embedding": {"local_per_1000_usd": 0.0, "cpu_s_per_1000": pr["embed_query_s"] * k,
                      "tokens_per_request": emb_tokens, "hosted_id": prices["embedding_hosted"]["id"],
                      "hosted_per_1000_usd": emb_hosted * k},
        "rerank": {"local_per_1000_usd": 0.0, "cpu_s_per_1000": pr["rerank_s"] * k, "tokens_per_request": rr_tokens,
                   "hosted": hosted_rerank},
        "judge": {"per_1000_usd": 0.0, "id": prices["judge"]["id"],
                  "note": "not in the path of a request; only in the manual evaluation of task 2"},
        "total_per_1000_usd": total * k,
        "with_cache": {f"{int(h * 100)}%": total * (1 - h) * k for h in HIT_RATES},
        "worst_case_per_1000_usd": max_cost_usd * k,
        "requests_per_daily_budget": int(daily_budget_usd / total) if total else None,
    }
    if eval_summary:
        out["evaluation_run"] = {"run": eval_summary.get("run"), "runs": eval_summary.get("runs"),
                                 "cost_usd": eval_summary.get("cost_total_usd")}
    return out


def markdown(run: str, c: dict) -> str:
    pr, m, e, r = c["per_request"], c["model"], c["embedding"], c["rerank"]
    rows = [
        ("model (`%s`), provider-reported usage.cost" % "openai/gpt-4o-mini", pr["cost_usd"], m["reported_per_1000_usd"],
         f"{pr['tokens_in']:.0f} tokens in + {pr['tokens_out']:.0f} out, {pr['steps']:.2f} calls; at the list price "
         f"${m['list_price_per_1000_usd']:.3f} / 1000 (input {m['input_share_of_list']:.0%} of it); reported = "
         f"{m['reported_share_of_list']:.0%} of the list price, which fits the provider's prompt cache reading "
         f"~{m['implied_cached_input_share']:.0%} of the input tokens at half price (inferred, not recorded)"),
        ("embedding of the query (local bge-small, CPU)", 0.0, 0.0,
         f"{e['cpu_s_per_1000']:.1f} CPU-s / 1000; hosted `{e['hosted_id']}` would be ${e['hosted_per_1000_usd']:.5f} / 1000"),
        ("rerank (local MiniLM cross-encoder, CPU)", 0.0, 0.0,
         f"{r['cpu_s_per_1000']:.0f} CPU-s / 1000 ({pr['searches']:.2f} searches x {RERANK_TOP} passages); hosted: "
         + ", ".join(f"`{h['id']}` ${h['per_1000_usd']:.2f}" for h in r["hosted"]) + " / 1000"),
        ("LLM judge", 0.0, 0.0, c["judge"]["note"]),
    ]
    lines = [f"# Cost of 1000 requests (benchmark {run})", "",
             f"From the usage of {c['requests_measured']} measured requests (warm, finished normally; cache off). Prices "
             f"checked {c['prices_checked']} (`bench/prices.yaml`).", "",
             "| part | per request, USD | per 1000 requests, USD | how |", "|---|---|---|---|"]
    lines += [f"| {a} | {b:.6f} | {d:.3f} | {h} |" for a, b, d, h in rows]
    lines += [f"| **total** | **{c['total_per_1000_usd'] / 1000:.6f}** | **{c['total_per_1000_usd']:.3f}** | |", "",
              "With the answer cache (a hit costs $0; the hit rate depends on the traffic, these are scenarios): "
              + ", ".join(f"{k} hits -> ${v:.3f}" for k, v in c["with_cache"].items()) + " per 1000.", "",
              f"Upper bound: the limit of one request is ${c['worst_case_per_1000_usd'] / 1000:.2f}, so at most "
              f"${c['worst_case_per_1000_usd']:.0f} per 1000. The default daily budget of an API key ($1) is about "
              f"{c['requests_per_daily_budget']} requests at the measured mean."]
    if "evaluation_run" in c:
        ev = c["evaluation_run"]
        lines += ["", f"Not per request: a full evaluation of the agent (task 3, {ev['runs']} runs, run {ev['run']}) cost "
                      f"${ev['cost_usd']}; the LLM judge of task 2 (`{c['judge']['id']}`) runs only in its manual evaluation."]
    return "\n".join(lines) + "\n"


def main(argv=None) -> int:
    argv = argv if argv is not None else sys.argv[1:]
    if not argv:
        sys.exit("usage: python -m bench.cost bench/runs/<run>")
    run_dir = Path(argv[0])
    from bench.run import load_questions
    rows = [json.loads(l) for l in (run_dir / "results.jsonl").read_text(encoding="utf-8").splitlines() if l.strip()]
    summary = json.loads((run_dir / "summary.json").read_text(encoding="utf-8"))
    questions = {q["id"]: q["question"] for q in load_questions(summary["question_ids"])}
    prices = yaml.safe_load((ROOT / "bench" / "prices.yaml").read_text(encoding="utf-8"))
    cfg = yaml.safe_load(TASK3_CONFIG.read_text(encoding="utf-8"))
    ev = json.loads(TASK3_FULL_EVAL.read_text(encoding="utf-8")) if TASK3_FULL_EVAL.exists() else None
    c = compute(per_request(rows, questions), prices, mean_chunk_tokens(), cfg["limits"]["max_cost_usd"], 1.0, ev)
    out = ROOT / "bench" / "cost"
    out.mkdir(exist_ok=True)
    (out / f"{run_dir.name}.json").write_text(json.dumps(c, indent=2) + "\n", encoding="utf-8")
    md = markdown(run_dir.name, c)
    (out / f"{run_dir.name}.md").write_text(md, encoding="utf-8")
    print(md)
    return 0


if __name__ == "__main__":
    sys.exit(main())
