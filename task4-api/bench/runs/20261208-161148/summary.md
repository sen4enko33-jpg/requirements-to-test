# Benchmark 20261208-161148

Model `openai/gpt-4o-mini`, prompt `v9`, 22 questions x 3 runs + 1 cold request = 67 requests through `POST /v1/ask/stream`, cache off. Failed (left out of the numbers: not 200, model_error or the machine slept): 0 , of them slept: 0; cached: 0. Server start (process -> /health ok): 3.23 s. Wall time of the run: 199.3 s.

Warm requests (n = 66; with n < 100 the p99 is the slowest request):

| seconds | mean | p50 | p90 | p99 | max |
|---|---|---|---|---|---|
| TTFT (client, first text token) | 2.044 | 1.567 | 3.269 | 7.067 | 7.067 |
| end-to-end (client) | 2.914 | 2.557 | 4.062 | 7.759 | 7.759 |
| model calls | 2.202 | 1.921 | 3.421 | 6.812 | 6.812 |
| model: start -> first token (trace) | 2.029 | 1.552 | 3.255 | 7.05 | 7.05 |
| search_corpus (all) | 0.694 | 0.632 | 0.994 | 1.72 | 1.72 |
|   embedding of the query | 0.01 | 0.009 | 0.015 | 0.018 | 0.018 |
|   vector search | 0.003 | 0.003 | 0.006 | 0.012 | 0.012 |
|   BM25 | 0.004 | 0.004 | 0.007 | 0.008 | 0.008 |
|   rerank | 0.676 | 0.617 | 0.958 | 1.689 | 1.689 |
|   fusion, formatting | 0.001 | 0.001 | 0.001 | 0.002 | 0.002 |
| other tools | 0.0 | 0.0 | 0.0 | 0.001 | 0.001 |
| API, agent loop, network | 0.018 | 0.018 | 0.021 | 0.023 | 0.023 |

Share of the end-to-end time (sum over the warm requests):

| stage | share |
|---|---|
| model calls | 75.6% |
| search_corpus (all) | 23.8% |
| other tools | 0.0% |
| API, agent loop, network | 0.6% |
| embedding of the query | 0.3% |
| vector search | 0.1% |
| BM25 | 0.1% |
| rerank | 23.2% |
| fusion, formatting | 0.0% |

Cold request (the first after the start):

| id | ttft_s | e2e_s | model_s | model_ttft_s | search_s | rerank_s | overhead_s | steps |
|---|---|---|---|---|---|---|---|---|
| t01 | 2.08 | 3.246 | 2.492 | 2.07 | 0.741 | 0.7322 | 0.0129 | 1 |

Usage per warm request: tokens in mean 4946.939 (p50 4384; read from the provider's prompt cache: mean 4346.182), out mean 58.121, steps mean 1.288, searches mean 1.242; cost mean $0.000451, whole run $0.030067.
Stop reasons: {'answered': 67}. Requests without any text token (TTFT not measured): 0.
