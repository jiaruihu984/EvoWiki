"""What a run cost its user and its owner, from the stored traces, with no model call: speed, tokens and cache,
stability, the path taken, and the outcome. A number that was not recorded is None, never 0.

  python -m tests.llm_cases.evalset.run metrics RUN_ID [--relay relay.jsonl]"""

import json
import math
from collections import Counter
from collections.abc import Iterable
from datetime import datetime
from pathlib import Path

from tests.llm_cases.evalset import trace
from tests.llm_cases.evalset.scorecard import verdict


def spread(values: Iterable[float | None]) -> dict | None:
    """n, median, p95 (nearest rank) and worst of the values that were recorded."""
    v = sorted(x for x in values if x is not None)
    if not v:
        return None
    at = lambda q: round(v[max(0, math.ceil(q * len(v)) - 1)], 2)
    return {"n": len(v), "p50": at(0.5), "p95": at(0.95), "max": round(v[-1], 2)}


def share(part: float, whole: float) -> float | None:
    return round(part / whole, 4) if whole else None


def _when(ts) -> float:
    return (ts if isinstance(ts, datetime) else datetime.fromisoformat(str(ts))).timestamp()


def measure(bundles: list[dict], relay: list[dict] | None = None) -> dict:
    turns = [t for b in bundles for t in b["record"].get("turns", ())]
    calls = [c for b in bundles for c in b["trail"]["llm_calls"] if not c.get("served_from")]
    attempts = [a for b in bundles for a in b["trail"]["llm_attempts"]]
    usage = [u for b in bundles for u in b["trail"]["usage"] if not u["replayed"]]
    tools = [x for t in turns for x in t["tools"]]
    timing = [t.get("timing") or {} for t in turns]
    seen = [u for u in usage if u.get("cache_read_tokens") is not None]
    fresh = sum(u["input_tokens"] or 0 for u in seen)
    read, written = (sum(u.get(k) or 0 for u in seen) for k in ("cache_read_tokens", "cache_write_tokens"))
    costs = [u["cost_usd"] for u in usage]
    cost = sum(map(float, costs)) if costs and None not in costs else None
    results = Counter(verdict(b["record"], b["checks"]) for b in bundles)
    bad = [a for a in attempts if a["status"] != "accepted"]
    out = {
        "speed": {
            "turn_first_event_s": spread(t.get("first_event") for t in timing),
            "turn_first_text_s": spread(t.get("first_text") for t in timing),
            "turn_total_s": spread(t.get("seconds") for t in turns),
            "model_call_s": spread(c.get("latency") for c in calls),
        },
        "tokens": {
            "input": sum(u["input_tokens"] or 0 for u in usage) + sum(u.get("cache_read_tokens") or 0 for u in usage)
            + sum(u.get("cache_write_tokens") or 0 for u in usage),
            "output": sum(u["output_tokens"] or 0 for u in usage),
            "cache_hit": share(read, fresh + read + written),
            "calls_reporting_cache": len(seen), "calls": len(usage),
            "cache_hit_by_purpose": {
                p: share(sum(u["cache_read_tokens"] for u in rows),
                         sum((u["input_tokens"] or 0) + u["cache_read_tokens"] + (u.get("cache_write_tokens") or 0) for u in rows))
                for p in sorted({u["purpose"] for u in seen}) for rows in [[u for u in seen if u["purpose"] == p]]},
            "cost_usd": None if cost is None else round(cost, 6),
            "cost_per_done_task_usd": None if cost is None or not results["passed"] else round(cost / results["passed"], 6),
        },
        "stability": {
            "failed_attempts": len(bad), "attempts": len(attempts), "failed_attempt_types": dict(Counter(a["error_type"] or a["status"] for a in bad)),
            "turns_with_error": sum(bool(t["errors"]) for t in turns), "turns": len(turns),
            "trials_the_rig_broke": sum(bool(b["record"].get("harness_error")) for b in bundles),
        },
        "path": {
            "model_rounds_per_turn": share(sum(c["purpose"] == "assistant.turn" for c in calls), len(turns)),
            "tool_calls_per_turn": share(len(tools), len(turns)),
            "tool_failed": share(sum(t.get("ok") is False for t in tools), len(tools)),
            "tools": dict(Counter(t["name"] for t in tools).most_common()),
            "over_budget_trials": sum(any(c["grader"] == "tool_efficiency" and not c["ok"] for c in b["checks"]) for b in bundles),
        },
        "outcome": {
            "trials": len(bundles), **results,
            "done_rate": share(results["passed"], results["passed"] + results["failed"]),
            "failed_checks": dict(Counter(c["grader"] for b in bundles for c in b["checks"]
                                          if not c["ok"] and not c.get("diagnostic")).most_common()),
        },
    }
    if relay is not None:
        rows = _during(relay, calls, attempts)
        done = [r for r in rows if r.get("status") == 200]
        out["platform"] = {
            "requests": len(rows), "refused_429": sum(r["sends"] for r in rows) - len(done) - sum(r.get("status") not in (200, 429) for r in rows),
            "queue_s": spread(r.get("queue_s") for r in done), "first_token_s": spread(r.get("first_token_s") for r in done),
            "model_s": spread(r.get("model_s") for r in done),
            "output_tokens_per_s": spread(r["completion_tokens"] / (r["model_s"] - r["first_token_s"]) for r in done
                                          if r.get("completion_tokens") and r.get("first_token_s") is not None
                                          and r["model_s"] - r["first_token_s"] > 0.2),
        }
    return out


def _during(relay: list[dict], calls: list[dict], attempts: list[dict]) -> list[dict]:
    """The relay's rows of this run: POSTs that arrived between its first call's start and its last call's end."""
    ends = [(_when(c["ts"]), c.get("latency") or 0) for c in (*calls, *attempts)]
    if not ends:
        return []
    first, last = min(t - s for t, s in ends) - 2, max(t for t, _ in ends)
    return [r for r in relay if r.get("method") == "POST" and first <= r["at"] <= last]


def read_run(run_id: str) -> list[dict]:
    return [trace.read(p) for p in sorted((trace.root() / run_id).rglob("*.json.gz"))]


def read_relay(path: Path) -> list[dict]:
    return [json.loads(x) for x in path.read_text(encoding="utf-8").splitlines() if x.strip()]
