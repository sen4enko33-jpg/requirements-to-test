"""What kind of answer the agent gave, read from its text (task 4, step 4.2): shared by the eval checks (evals/make_tasks.py)
and the metrics of the API (the share of "I don't know" answers).

The phrase list grew run by run in task 3 (see the comments); phrase lists are brittle, every run words a refusal
differently, so the metric counts an answer as "I don't know" only when it also cites no passage."""
from __future__ import annotations

import re

IDK = ("do not contain", "does not contain", "don't contain", "do not cover", "does not cover", "not covered", "no information",
       "not mentioned", "not specified", "don't know", "do not know", "не містять", "не містить", "немає інформації",
       "не вказано", "не згадується", "не знайдено", "не знайшов", "не можу знайти",
       # added after the first run: right answers that the list missed (c01: "The documents do not specify ...")
       "do not specify", "does not specify", "not stated", "не уточнюється", "не визначено",
       # second run: c02 "REQ-99 does not appear to be explicitly listed"
       "not listed", "does not appear", "do not appear", "не перелічено", "не наведено",
       # third run: "REQ-99 ... is not explicitly found in the documents". Phrase lists are brittle (every run words the
       # refusal differently); "not found" is the last widening, see REPORT.md (limits of the checks)
       "not found", "not explicitly found")
REF = re.compile(r"\[[A-Za-z0-9_.-]+#\d{4}\]")


def is_dont_know(answer: str | None) -> bool:
    """An answer that says the documents do not cover the question and cites nothing."""
    text = (answer or "").lower()
    return bool(text) and not REF.search(text) and any(p in text for p in IDK)
