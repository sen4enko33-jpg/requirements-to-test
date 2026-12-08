"""Checks of the cost of 1000 requests (task 4, step 2), on made-up usage: no model, no network.
python tests/test_cost.py"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import fakes  # noqa: F401  (puts task4-api on sys.path)

import yaml

from bench.cost import RERANK_TOP, compute, markdown, mean_chunk_tokens, per_request

FAILED = []


def check(name, cond):
    print(("ok   " if cond else "FAIL ") + name)
    if not cond:
        FAILED.append(name)


PRICES = yaml.safe_load((Path(__file__).resolve().parents[1] / "bench" / "prices.yaml").read_text(encoding="utf-8"))
check("prices: the date of the check and the sources are there", str(PRICES["checked"]) == "2026-12-08" and PRICES["sources"])
check("prices: the model of the agent has input, output and cache-read prices",
      {"input", "output", "input_cache_read"} <= set(PRICES["model"]))


def r(i, cost, cold=False, ok=True, tin=10_000, tout=100):
    return {"id": i, "ok": ok, "cold": cold, "cost_usd": cost, "tokens_in": tin, "tokens_out": tout, "steps": 2,
            "searches": 1, "embed_query_s": 0.01, "rerank_s": 0.5}


Q = {"a": "x" * 40, "b": "y" * 80}
pr = per_request([r("a", 0.001), r("b", 0.003), r("a", 9.0, cold=True), r("b", 9.0, ok=False)], Q)
check("per request: the cold request and the failures are left out", pr["n"] == 2 and abs(pr["cost_usd"] - 0.002) < 1e-12)
check("per request: query tokens ~ characters / 4", pr["query_tokens"] == 15)

LIST = (10_000 * 0.15 + 100 * 0.60) / 1e6                       # list price of one request of r()
c = compute({**pr, "cost_usd": LIST}, PRICES, chunk_tokens=250, max_cost_usd=0.02)
check("1000 requests = 1000 x the reported mean", abs(c["total_per_1000_usd"] - LIST * 1000) < 1e-9)
check("reported = list price -> no cached input implied", abs(c["model"]["implied_cached_input_share"]) < 1e-9)
all_cached = (10_000 * 0.075 + 100 * 0.60) / 1e6
c2 = compute({**pr, "cost_usd": all_cached}, PRICES, chunk_tokens=250, max_cost_usd=0.02)
check("reported = every input token at the cache price -> 100 % implied", abs(c2["model"]["implied_cached_input_share"] - 1) < 1e-9)
check("local embedding and rerank cost $0, their CPU time is counted",
      c["embedding"]["local_per_1000_usd"] == 0 and c["rerank"]["local_per_1000_usd"] == 0
      and abs(c["rerank"]["cpu_s_per_1000"] - 500) < 1e-9 and abs(c["embedding"]["cpu_s_per_1000"] - 10) < 1e-9)
check("hosted rerank: per token = searches x top passages x (passage + query) tokens",
      abs(c["rerank"]["tokens_per_request"] - RERANK_TOP * (250 + 15)) < 1e-9
      and abs(c["rerank"]["hosted"][0]["per_1000_usd"] - RERANK_TOP * 265 * 0.02 / 1e6 * 1000) < 1e-9)
check("hosted rerank: per request = searches x price", abs(c["rerank"]["hosted"][1]["per_1000_usd"] - 2.0) < 1e-9)
check("the judge is not in a request", c["judge"]["per_1000_usd"] == 0)
check("cache scenarios: 50 % hits halve the cost", abs(c["with_cache"]["50%"] - c["total_per_1000_usd"] / 2) < 1e-9)
check("the worst case comes from the limit of one request", c["worst_case_per_1000_usd"] == 20)
md = markdown("x", c)
check("the report has every part and the date of the prices",
      all(s in md for s in ("model", "embedding", "rerank", "LLM judge", "total", "2026-12-08", "inferred")))
check("the mean passage of the corpus has a sane number of tokens", 100 < mean_chunk_tokens() < 600)

print(f"\n{'FAILED: ' + str(len(FAILED)) if FAILED else 'all checks passed'}")
sys.exit(1 if FAILED else 0)
