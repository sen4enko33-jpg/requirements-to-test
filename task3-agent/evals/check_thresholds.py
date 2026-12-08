"""Fail (exit 1) when a full evaluation run misses a threshold of evals/thresholds.json (the gate of an optimisation).
    python -m evals.check_thresholds evals/runs/<run>"""
from __future__ import annotations

import json
import sys
from pathlib import Path

THRESHOLDS = Path(__file__).with_name("thresholds.json")


def check(summary: dict, t: dict) -> list[tuple[str, bool, str]]:
    """-> (name, ok, detail) for every threshold."""
    out = []
    for k, v in t.get("min", {}).items():
        out.append((f"{k} >= {v}", summary.get(k) is not None and summary[k] >= v, str(summary.get(k))))
    for k, v in t.get("max", {}).items():
        out.append((f"{k} <= {v}", summary.get(k) is not None and summary[k] <= v, str(summary.get(k))))
    cats = summary.get("pass_rate_by_category", {})
    for c, v in t.get("min_category", {}).items():
        if c not in cats:
            out.append((f"category {c} >= {v}", False, "the category is not in the run"))
            continue
        passed, n = (int(x) for x in cats[c].split("/"))
        out.append((f"category {c} >= {v}", n > 0 and passed / n >= v - 1e-9, cats[c]))
    return out


def main(argv=None) -> int:
    argv = argv if argv is not None else sys.argv[1:]
    if not argv:
        sys.exit("usage: python -m evals.check_thresholds evals/runs/<run>")
    summary = json.loads((Path(argv[0]) / "summary.json").read_text(encoding="utf-8"))
    results = check(summary, json.loads(THRESHOLDS.read_text(encoding="utf-8")))
    for name, ok, detail in results:
        print(f"{'ok  ' if ok else 'FAIL'} {name}: {detail}")
    bad = [r for r in results if not r[1]]
    print(f"\n{'FAILED: ' + str(len(bad)) if bad else 'all thresholds met'}")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
