# This run is NOT a valid measurement

The machine (a MacBook) slept while the benchmark ran: the run took 3 h 13 min (11:55-15:08) instead of ~6 min. The
start times of the requests (the `run_id`) show gaps of ~900 s every few requests (macOS sleep with short dark wakes),
while every request itself took 3-7 s.

- 22 of 67 requests ended with `model_error`: each is the request that was running when the machine fell asleep
  (`TimeoutError` with no message, 0.5-2 s of monotonic time) or one sent right after a wake, before the network was
  back (`APIConnectionError` after 3 attempts: almost all of run 3).
- `summary.md` says "Failed: 0": a fault of the benchmark at that time, which counted a 200 with `model_error` as a
  success. Fixed in the same sub-step: a `model_error` or a request during which the machine slept is a failure and
  is left out of the numbers; on macOS the benchmark keeps the machine awake (`caffeinate -i`).
- The latency numbers of this run mix normal requests with requests cut by sleep; do not use them. The usage of the
  45 answered requests is real (cost of the whole run $0.0366).
- Seen in the answers, independent of the sleep: 3 of 45 answers to English questions came in Ukrainian
  (t03 twice, n02), against rule 0 of the system prompt v9 ("reply in the language of the user's last message").

The results are kept as they were written (results.jsonl, summary.*); only this note was added.
