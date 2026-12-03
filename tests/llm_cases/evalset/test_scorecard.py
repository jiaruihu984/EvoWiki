import gzip
import json

from tests.llm_cases.evalset.scorecard import build, trial_metrics


def trial():
    return {"run_id": "r", "case_id": "c", "trial": 1, "category": "memory",
            "record": {"turns": [{"tools": [{"name": "read", "ok": False}]}]},
            "checks": [{"grader": "memory_has", "ok": False}],
            "trail": {"llm_calls": [{"purpose": "assistant.turn"}, {"purpose": "assistant.turn"},
                                    {"purpose": "assistant.consolidate"}],
                      "usage": [{"replayed": False, "cost_usd": 0.03},
                                {"replayed": True, "cost_usd": 0.03}]}}


def test_scorecard_separates_outcomes_rounds_effort_and_unobserved_trials(tmp_path):
    run = {"run_id": "r", "commit": "a", "cases": {"c": {"category": "memory"}},
           "case_hash": "b", "grader_hash": "c", "trace": {"complete": False}}
    (tmp_path / "memory").mkdir()
    with gzip.open(tmp_path / "memory/c--1.json.gz", "wt", encoding="utf-8") as file:
        json.dump(trial(), file)
    report = build(run, tmp_path)
    bucket = report["category_summary"]["memory"]
    assert bucket["outcomes"] == {"expected": 2, "failed": 1, "missing_trace": 1}
    assert bucket["decided"] == 1 and bucket["pass_rate_decided"] == 0
    effort = bucket["effort"]
    assert effort["assistant_model_rounds"] == {"observed": 1, "sum": 2}
    assert effort["user_turns"]["sum"] == effort["tool_errors"]["sum"] == 1
    assert effort["cost_usd"]["sum"] == 0.03 and effort["paid_responses"]["sum"] == 1


def test_unavailable_judge_and_absent_telemetry_do_not_look_like_success_or_zero_cost():
    b = trial()
    b["checks"] = [{"grader": "judge", "ok": False, "undecided": True}]
    b["record"]["turns"] = [{}]
    b["trail"] = {"usage": [{"replayed": False, "cost_usd": None}]}
    metrics = trial_metrics(b)
    assert metrics["outcome"] == "undecided"
    assert metrics["tool_calls"] is metrics["assistant_model_rounds"] is metrics["cost_usd"] is None


def test_task_can_succeed_while_its_tool_budget_fails():
    b = trial()
    b["checks"] = [{"grader": "page_written", "ok": True}, {"grader": "writer_efficiency", "ok": False}]
    metrics = trial_metrics(b)
    assert metrics["task_outcome"] == "passed"
    assert metrics["budget_outcome"] == metrics["outcome"] == "failed"
