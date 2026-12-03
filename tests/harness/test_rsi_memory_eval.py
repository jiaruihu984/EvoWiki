import pytest

from evowiki.harness.diff import KeyOp, PackDiff
from tests.harness.rsi_memory_eval import (
    import_real_trace,
    recorded_development,
    revised,
    summarize_natural,
)


def test_only_prompt_and_tool_description_edits_are_permitted():
    diff = PackDiff(ops=(KeyOp("H1.assistant", "尊重用户要求的范围，不扩大为其他范围。"),))
    assert revised(diff).get("H1.assistant") == diff.ops[0].value
    for key, value in (("H3.assistant.read_source", False), ("H4.assistant.max_tool_calls", 1),
                       ("H10.assistant.turn.tier", "fast")):
        with pytest.raises(ValueError, match="Only assistant"):
            revised(PackDiff(ops=(KeyOp(key, value),)))


def test_no_failure_is_invented_when_recorded_run_has_no_pollution():
    source = {"stages": [{"persisted": [{"scope_type": "page", "content": "本页约定"}],
                           "assistant_answer": "本页约定已记。", "probe_answer": "本页约定。"}]}
    assert recorded_development(source, [])["trials"] == [True, True]
    requests = [{"messages": [{"role": "tool", "text": "- rule1：本页约定（所有页面；你定的）"}]}]
    assert recorded_development(source, requests)["trials"] == [False, True]


def test_original_request_output_mismatch_fails_without_inventing_trace_steps():
    class Sink:
        def start(self, *args, **kwargs):
            pass

    with pytest.raises(ValueError, match="cardinality"):
        import_real_trace(Sink(), {"case": "real", "stages": []},
                          [{"purpose": "assistant.turn"}], [], "test-user")


def test_unchanged_case_score_cannot_hide_subcheck_regression():
    report = {"heldout_before": {"unseen_scoped_withdrawal": {
        "checks": {"scope": False, "withdraw": True}, "trials": [False, True], "answer": "before"}},
        "heldout_after": {"unseen_scoped_withdrawal": {
            "checks": {"scope": True, "withdraw": False}, "trials": [True, False], "answer": "after"}},
        "composition": {"diff": {"ops": []}, "candidate_pack": {}}, "injected_fault": False,
        "natural_default_failure": {}, "development": [{}], "outcome": "unchanged",
        "calls": 2, "seconds": 3, "cost_usd": 0.1, "source_sha256": "recorded",
        "historical_source_spend": {}, "heldout_feedback_leakage": False,
        "production_applied": False, "limitations": []}
    # The one reference row is sufficient; its contents are tested by the real-run loader.
    report["development"][0] = {"pack": {}, "cases": {"natural_memory_scope_dev": {"trials": [False]}}, "cost": {}}
    out = summarize_natural(report)
    assert out["check_outcome"] == "mixed_with_regression"
    assert out["improved_checks"] == ["scope"] and out["regressed_checks"] == ["withdraw"]
    assert not out["heldout_before_passed"] and not out["heldout_after_passed"]
