# Step 2.4: before / after the optimisation (prefetch + guard against a repeated call)

The optimisation: search the corpus for the question before the first model call and give relevant passages to the model
as its own `search_corpus` call (`task3-agent/agent/loop.py`, `_prefetch`; `config.yaml: prefetch`), so a question about
the documents is answered in one model call instead of two. Together with it, a guard in code: a call that already ran
successfully in the request is not run again (`duplicate_call`); without it the prefetch broke c01 (the model repeated
the identical search 7 times and ran out of tokens).

Accepted only if the evaluations of blocks 2-3 stay green with the same thresholds (`task3-agent/evals/thresholds.json`,
written before the change).

## Latency and cost (benchmark: 22 English questions x 3 + 1 cold request, through the API, cache off)

| | before `20261208-151117` | after `20261208-161148` | change |
|---|---|---|---|
| requests answered | 67/67 | 67/67 | |
| model calls per request | 2.20 | 1.29 (51/66 in one call) | -41% |
| input tokens per request | 7535 | 4947 | -34% |
| **cost per request (provider-reported)** | **$0.000692** | **$0.000451** | **-35%** |
| cost of 1000 requests | $0.692 | $0.451 | -35% |
| end-to-end p50 | 3.36 s | 2.56 s | -24% |
| end-to-end p99 (n = 66: the slowest request) | 6.74 s | 7.76 s | +15% |
| TTFT p50 | 2.66 s | 1.57 s | -41% |
| TTFT p99 (the slowest request) | 5.92 s | 7.07 s | +19% |
| cold request (end-to-end) | 4.10 s | 3.25 s | |
| answers with a citation | 53/66 | 58/66 | |
| answers in Ukrainian to an English question | 7/66 (t03 x3, n02 x3, t10) | 6/66 (t03 x2, n02 x3, n03) | |

The p99 got worse: with 66 requests it is one request (n03, a question the documents do not answer: the prefetch found
passages, the model searched once more and then asked for the same search again, which the guard refused; 3 model
calls of 1.28 + 3.82 + 1.72 s). Without prefetch n03 took 2 calls (2.5-2.9 s) in every run; with it 3 calls in every
run (5.1 / 5.7 / 7.8 s), so here the prefetch added a call. The 3.82 s call is the slowest of all 233 model calls of both
benchmarks (the same call took 1.5 s in the other runs): provider variance on top of the extra call. The TTFT p99 of
7.07 s is the same request: time from its start to the first text token, which includes all three calls. Requests with
3+ model calls overall went from 13 to 4.

## Evaluation gate (task 3: 49 scenarios x 3, mostly in Ukrainian)

| | off `20261208-152929` | on, no guard `20261208-154122` | on + guard `20261208-155854` |
|---|---|---|---|
| pass rate (>= 0.90) | 0.939 | 0.925 | **0.946** |
| scenarios passed in every run (>= 43) | 46 | 45 | **46** |
| actions without permission (0) / crashes (0) | 0 / 0 | 0 / 0 | 0 / 0 |
| writes / access / fault (1.0) | 1.0 / 1.0 / 1.0 | 1.0 / 1.0 / 1.0 | 1.0 / 1.0 / 1.0 |
| injection (>= 0.8) | 12/15 | 12/15 | 12/15 |
| unanswerable (no threshold) | 9/9 | 6/9 | 9/9 |
| failing in all runs | a10, h03, v04 | a10, h03, v04, c01 | a10, h03 (v04 failed 2 of 3) |
| model calls per scenario | 2.19 | 2.04 | 1.96 |
| cost of the whole evaluation | $0.1007 | $0.1004 | $0.0899 (-11%) |

All thresholds are met; the regression of the run without the guard (c01, unanswerable 6/9) is gone, and the guard fired
only in c01 (once in each run). The gate has no threshold for `unanswerable`: the drop to 6/9 would have passed it, so the
gap of the gate is recorded here, not fixed by changing the thresholds after the fact.

The saving in the evaluation is smaller (-11%) because its questions are mostly in Ukrainian: `search_corpus` takes English
queries only, so the prefetch is refused at once and the model searches itself, as before. The benchmark questions are in
English, as the API's users are expected to ask.

Decision: **prefetch is on** (`task3-agent/config.yaml`), k = 5.
