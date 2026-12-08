# Benchmark 20261208-115537

Model `openai/gpt-4o-mini`, prompt `v9`, 22 questions x 3 runs + 1 cold request = 67 requests through `POST /v1/ask/stream`, cache off. Failed: 0, cached: 0. Server start (process -> /health ok): 2.76 s.

Warm requests (n = 66; with n < 100 the p99 is the slowest request):

| seconds | mean | p50 | p90 | p99 | max |
|---|---|---|---|---|---|
| TTFT (client, first text token) | 3.624 | 3.29 | 5.31 | 6.836 | 6.836 |
| end-to-end (client) | 4.016 | 3.729 | 6.05 | 16.901 | 16.901 |
| model calls | 3.155 | 3.012 | 4.484 | 15.357 | 15.357 |
| model: start -> first token (trace) | 3.61 | 3.274 | 5.293 | 6.819 | 6.819 |
| search_corpus (all) | 0.824 | 0.633 | 2.123 | 3.289 | 3.289 |
|   embedding of the query | 0.007 | 0.007 | 0.015 | 0.038 | 0.038 |
|   vector search | 0.004 | 0.003 | 0.009 | 0.016 | 0.016 |
|   BM25 | 0.003 | 0.003 | 0.008 | 0.014 | 0.014 |
|   rerank | 0.809 | 0.62 | 2.105 | 3.251 | 3.251 |
|   fusion, formatting | 0.001 | 0.001 | 0.002 | 0.007 | 0.007 |
| other tools | 0.0 | 0.0 | 0.0 | 0.001 | 0.001 |
| API, agent loop, network | 0.036 | 0.018 | 0.132 | 0.255 | 0.255 |

Share of the end-to-end time (sum over the warm requests):

| stage | share |
|---|---|
| model calls | 78.6% |
| search_corpus (all) | 20.5% |
| other tools | 0.0% |
| API, agent loop, network | 0.9% |
| embedding of the query | 0.2% |
| vector search | 0.1% |
| BM25 | 0.1% |
| rerank | 20.1% |
| fusion, formatting | 0.0% |

Cold request (the first after the start):

| id | ttft_s | e2e_s | model_s | model_ttft_s | search_s | rerank_s | overhead_s | steps |
|---|---|---|---|---|---|---|---|---|
| t01 | 2.662 | 3.517 | 2.782 | 2.649 | 0.721 | 0.7035 | 0.0137 | 2 |

Usage per warm request: tokens in mean 5252.318 (p50 6219), out mean 53.636, steps mean 1.879, searches mean 0.833; cost mean $0.000546, whole run $0.036562.
Stop reasons: {'answered': 45, 'model_error': 22}. Requests without any text token (TTFT not measured): 21.
