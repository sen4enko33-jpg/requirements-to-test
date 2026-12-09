"""A trace as a timeline (task 4, step 4.1): every stage of one request with its time, tokens and cost.

    python -m api.trace_view <trace_id>            (from task4-api/; the id of X-Trace-Id or run_id of the answer)
    python -m api.trace_view path/to/trace.jsonl

The stages: the guardrails at the entry, the cache, the search (prefetch and the tool calls, with embed / vector / bm25 /
rerank), every model call (tokens, cost, the provider errors it retried), the guardrails on the way (personal data,
injection, citations), the confirmation of a change, and the end. At the bottom the time by kind of stage."""
from __future__ import annotations

import argparse
import json
import sys
from collections import defaultdict
from pathlib import Path

from .settings import ROOT


def load(ref: str, directory: Path) -> list[dict]:
    path = Path(ref)
    if not path.exists():
        path = directory / f"{ref}.jsonl"
    if not path.exists():
        raise SystemExit(f"no trace {ref!r} (looked for {path})")
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def _stages(st: dict | None) -> str:
    return " ".join(f"{k[:-2]} {v:.3f}" for k, v in (st or {}).items())


def rows(events: list[dict]) -> tuple[list[tuple], dict]:
    """-> (rows: t, stage, seconds, tokens, cost, note), seconds by kind of stage."""
    out, by_kind = [], defaultdict(float)
    for e in events:
        t, ev = e.get("t", 0.0), e["event"]
        if ev == "api":
            g = e.get("guard_s")
            if g is not None:
                by_kind["guardrails"] += g
            note = f"client {e.get('client_id')}" + (f", job {e['job_id']}" if e.get("job_id") else "") + (
                f", approves a change proposed in {e['proposed_in']}" if e.get("proposed_in") else "")
            out.append((t, "api: guardrails at the entry", g, "", None, note))
        elif ev == "start":
            g = e.get("guard_s")
            if g is not None:
                by_kind["guardrails"] += g
            out.append((t, "agent start: guardrails", g, "", None, f"model {e.get('model')}"))
        elif ev == "cache":
            out.append((t, "cache", None, "", None, ("hit" if e.get("hit") else "miss")
                        + (f", stored {e.get('stored')}" if "stored" in e else "") + (f" ({e['reason']})" if e.get("reason") else "")))
        elif ev == "prefetch":
            out.append((t, "prefetch", None, "", None, f"not used: {e['error_kind']}" if e.get("error_kind")
                        else "not used: nothing relevant"))
        elif ev == "model":
            lat = e.get("latency_s") or 0.0
            by_kind["model"] += lat
            calls = [c["name"] for c in e.get("tool_calls") or []]
            note = (f"calls {', '.join(calls)}" if calls else "answer") + (
                f"; retried after {', '.join(e['attempt_errors'])}" if e.get("attempt_errors") else "") + (
                f"; ERROR {e['error']}" if e.get("error") else "")
            out.append((t, f"model, step {e.get('step')}", lat,
                        f"{e.get('tokens_in', 0)}/{e.get('tokens_out', 0)}", e.get("cost_usd"), note))
        elif ev == "tool":
            lat = e.get("latency_s") or 0.0
            st = dict(e.get("stages") or {})
            guard = st.pop("guard_s", 0.0)
            by_kind["guardrails"] += guard
            search = sum(st.values())
            by_kind["search" if st else "tools"] += search if st else lat
            if st:
                by_kind["tools"] += max(0.0, lat - search)
            name = e.get("name") + (" (prefetch)" if e.get("prefetch") else "")
            note = ("ok" if e.get("ok") else f"ERROR {e.get('error_kind')}") + (f"; {_stages(st)}" if st else "") + (
                f"; guard {guard:.3f}" if guard else "") + (f"; retried after {e['attempt_errors']}" if e.get("attempt_errors") else "")
            out.append((t, f"tool {name}", lat, "", None, note))
        elif ev == "guardrail":
            what = {k: e[k] for k in ("found", "rules", "refs", "action") if e.get(k)}
            out.append((t, f"guardrail {e.get('kind')} ({e.get('where')})", None, "", None, json.dumps(what, ensure_ascii=False)))
        elif ev == "confirm":
            out.append((t, f"confirm {e.get('name')}", None, "", None,
                        f"{'approved' if e.get('approved') else 'not run'} by {e.get('by')}"
                        + (f", pending change {e['pending'][:8]}..." if e.get("pending") else "")))
        elif ev == "stop":
            out.append((t, f"stop: {e.get('stop_reason')}", e.get("elapsed_s"),
                        f"{e.get('tokens_in', '')}/{e.get('tokens_out', '')}" if "tokens_in" in e else "", e.get("cost_usd"),
                        f"steps {e.get('steps')}, tool calls {e.get('tool_calls')}" if "steps" in e else
                        ("from the cache" if e.get("cached") else "")))
    return out, dict(by_kind)


def render(events: list[dict]) -> str:
    if not events:
        return "(empty trace)"
    table, by_kind = rows(events)
    head = f"trace {events[0].get('run_id')}"
    start = next((e for e in events if e["event"] == "start"), None)
    if start:
        head += f"\nquestion: {start.get('question')}"
    lines = [head, f"{'t, s':>7}  {'stage':<38} {'took, s':>8}  {'tokens in/out':>13}  {'cost, $':>9}  note"]
    for t, stage, took, tok, cost, note in table:
        lines.append(f"{t:7.3f}  {stage:<38} {'' if took is None else f'{took:8.3f}':>8}  {tok:>13}  "
                     f"{'' if cost is None else f'{cost:9.5f}':>9}  {note}")
    stop = next((e for e in reversed(events) if e["event"] == "stop"), {})
    total = stop.get("elapsed_s") or (events[-1].get("t") or 0.0)
    if by_kind:
        parts = [f"{k} {v:.3f} s ({v / total:.0%})" if total else f"{k} {v:.3f} s" for k, v in
                 sorted(by_kind.items(), key=lambda kv: -kv[1]) if v > 0]
        lines.append(f"time by stage of {total:.3f} s: " + ", ".join(parts))
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("trace", help="a trace id (X-Trace-Id / run_id) or the path of a trace file")
    ap.add_argument("--dir", type=Path, default=ROOT / "traces", help="where the traces of the API are")
    a = ap.parse_args(argv)
    print(render(load(a.trace, a.dir)))


if __name__ == "__main__":
    sys.exit(main())
