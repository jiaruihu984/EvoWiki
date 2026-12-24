"""Summarize public evaluation trials without sending records to a model."""

from collections import Counter, defaultdict
from pathlib import Path

from tests.llm_cases.evalset import spec, trace


def verdict(record, checks, *, diagnostics=False):
    if not diagnostics:
        checks = [c for c in checks if not c.get("diagnostic")]
    if record.get("harness_error") or not checks or any(c.get("undecided") for c in checks):
        return "undecided"
    return "passed" if all(c["ok"] for c in checks) else "failed"


def trial_metrics(bundle: dict) -> dict:
    record, trail = bundle["record"], bundle["trail"]
    checks = bundle.get("checks", [])
    # A missing observation is different from an observed zero.
    turns = record.get("turns")
    tools = ([t for turn in turns for t in turn["tools"]]
             if turns is not None and all("tools" in turn for turn in turns) else None)
    calls = trail.get("llm_calls")
    usage = trail.get("usage")
    billed = [u for u in usage if not u["replayed"]] if usage is not None else None
    budget_names = {"tool_efficiency", "writer_efficiency"}
    task_checks = [c for c in checks if c["grader"] not in budget_names]
    budget_checks = [c for c in checks if c["grader"] in budget_names]
    return {
        "case": bundle["case_id"], "trial": bundle["trial"], "category": bundle["category"],
        "outcome": verdict(record, checks),
        "task_outcome": verdict(record, task_checks),
        "budget_outcome": verdict(record, budget_checks, diagnostics=True) if budget_checks else None,
        "failed_checks": [c["grader"] for c in checks if not c["ok"]],
        "user_turns": len(turns) if turns is not None else None,
        "assistant_model_rounds": (sum(c["purpose"] == "assistant.turn" for c in calls)
                                   if calls is not None else None),
        "paid_responses": len(billed) if billed is not None else None,
        "cost_usd": (round(sum(float(u["cost_usd"]) for u in billed), 6)
                     if billed is not None and all(u["cost_usd"] is not None for u in billed)
                     else None),
        "tool_path": [t["name"] for t in tools] if tools is not None else None,
        "tool_errors": (sum(t["ok"] is False for t in tools)
                        if tools is not None and all(isinstance(t.get("ok"), bool) for t in tools)
                        else None),
        "tool_calls": len(tools) if tools is not None else None,
    }


def build(run: dict, directory: Path, budget_cases: dict[str, spec.Case] | None = None) -> dict:
    if run.get("rescored_from"):
        raise ValueError("Use the original run ID. Stored traces carry the original verdicts.")
    trials = []
    coverage = defaultdict(Counter)
    for cid, case in run["cases"].items():
        category = case["category"]
        k = run.get("trials_requested") or spec.CATEGORIES[category][1]
        coverage[category]["expected"] += k
        for epoch in range(1, k + 1):
            path = directory / category / f"{cid}--{epoch}.json.gz"
            if not path.is_file():
                coverage[category]["missing_trace"] += 1
                trials.append({"case": cid, "category": category, "trial": epoch, "outcome": "missing_trace"})
                continue
            bundle = trace.read(path)
            if (bundle["run_id"], bundle["category"], bundle["case_id"], bundle["trial"]) != (
                    run["run_id"], category, cid, epoch):
                raise ValueError(f"Trace identity mismatch: {path.name}")
            metrics = trial_metrics(bundle)
            if budget_cases and cid in budget_cases:
                case_def = budget_cases[cid]
                writer = [g["writer_efficiency"] for g in case_def.grade if "writer_efficiency" in g]
                if writer:
                    from tests.llm_cases.evalset.graders import writer_efficiency
                    from tests.llm_cases.evalset.writer_efficiency import writer_observations

                    effort = writer_observations(bundle["trail"])
                    metrics["writer_model_rounds"] = effort.get("model_rounds")
                    metrics["writer_tool_path"] = [t["name"] for t in effort["tools"]] if effort["complete"] else None
                    record = dict(bundle["record"], writer_effort=effort)
                    results = [writer_efficiency(record, **policy) for policy in writer]
                    metrics["current_budget_checks"] = [
                        {"ok": None if r.undecided else r.ok, "basis": r.basis} for r in results]
                policies = [g["tool_efficiency"] for g in case_def.grade if "tool_efficiency" in g]
                if policies:
                    from tests.llm_cases.evalset.graders import tool_efficiency

                    record = dict(bundle["record"], assistant_model_rounds=metrics["assistant_model_rounds"])
                    if [s["say"] for s in case_def.steps if "say" in s] != [
                            t.get("say") for t in record.get("turns", [])]:
                        metrics["current_budget_checks"] = [{"ok": None, "basis": "用例对话已变化"}]
                    else:
                        results = [tool_efficiency(record, **policy) for policy in policies]
                        metrics["current_budget_checks"] = [
                            {"ok": None if result.undecided else result.ok, "basis": result.basis}
                            for result in results]
            coverage[category][metrics["outcome"]] += 1
            trials.append(metrics)
    summaries = {}
    for category, counts in coverage.items():
        rows = [r for r in trials if r["category"] == category and r["outcome"] != "missing_trace"]
        effort = {}
        for key in ("user_turns", "assistant_model_rounds", "tool_calls", "tool_errors", "paid_responses", "cost_usd"):
            values = [r[key] for r in rows if r[key] is not None]
            effort[key] = {"observed": len(values), "sum": round(sum(values), 6) if values else None}
        decided = counts["passed"] + counts["failed"]
        current = [c["ok"] for row in rows for c in row.get("current_budget_checks", [])]
        summaries[category] = {"outcomes": dict(counts), "decided": decided,
                               "pass_rate_decided": counts["passed"] / decided if decided else None,
                               "task_outcomes": dict(Counter(r["task_outcome"] for r in rows)),
                               "current_budget_outcomes": {"passed": current.count(True), "failed": current.count(False),
                                                           "undecided": current.count(None)},
                               "effort": effort}
    return {"run_id": run["run_id"], "commit": run["commit"], "model": run.get("selected_model"),
            "models_used": run.get("models_used"), "case_hash": run["case_hash"],
            "grader_hash": run["grader_hash"], "trace_complete_at_run": run["trace"]["complete"],
            "category_summary": summaries, "trials": trials}
