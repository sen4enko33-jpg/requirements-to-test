# Benchmark 20261208-151117

Model `openai/gpt-4o-mini`, prompt `v9`, 22 questions x 3 runs + 1 cold request = 67 requests through `POST /v1/ask/stream`, cache off. Failed (left out of the numbers: not 200, model_error or the machine slept): 0 , of them slept: 0; cached: 0. Server start (process -> /health ok): 3.16 s. Wall time of the run: 253.0 s.

Warm requests (n = 66; with n < 100 the p99 is the slowest request):

| seconds | mean | p50 | p90 | p99 | max |
|---|---|---|---|---|---|
| TTFT (client, first text token) | 2.961 | 2.657 | 4.412 | 5.92 | 5.92 |
| end-to-end (client) | 3.714 | 3.36 | 5.253 | 6.739 | 6.739 |
| model calls | 3.031 | 2.763 | 4.559 | 5.429 | 5.429 |
| model: start -> first token (trace) | 2.946 | 2.642 | 4.397 | 5.903 | 5.903 |
| search_corpus (all) | 0.664 | 0.635 | 1.209 | 1.48 | 1.48 |
|   embedding of the query | 0.009 | 0.009 | 0.015 | 0.016 | 0.016 |
|   vector search | 0.005 | 0.004 | 0.009 | 0.014 | 0.014 |
|   BM25 | 0.004 | 0.004 | 0.006 | 0.01 | 0.01 |
|   rerank | 0.645 | 0.615 | 1.178 | 1.458 | 1.458 |
|   fusion, formatting | 0.001 | 0.001 | 0.002 | 0.003 | 0.003 |
| other tools | 0.0 | 0.0 | 0.0 | 0.001 | 0.001 |
| API, agent loop, network | 0.019 | 0.019 | 0.021 | 0.025 | 0.025 |

Share of the end-to-end time (sum over the warm requests):

| stage | share |
|---|---|
| model calls | 81.6% |
| search_corpus (all) | 17.9% |
| other tools | 0.0% |
| API, agent loop, network | 0.5% |
| embedding of the query | 0.2% |
| vector search | 0.1% |
| BM25 | 0.1% |
| rerank | 17.4% |
| fusion, formatting | 0.0% |

Cold request (the first after the start):

| id | ttft_s | e2e_s | model_s | model_ttft_s | search_s | rerank_s | overhead_s | steps |
|---|---|---|---|---|---|---|---|---|
| t01 | 3.143 | 4.095 | 3.26 | 3.131 | 0.82 | 0.7991 | 0.0153 | 2 |

Usage per warm request: tokens in mean 7535.424 (p50 6873), out mean 74.409, steps mean 2.197, searches mean 1.167; cost mean $0.000692, whole run $0.046333.
Stop reasons: {'answered': 67}. Requests without any text token (TTFT not measured): 0.
