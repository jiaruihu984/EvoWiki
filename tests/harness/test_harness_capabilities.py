"""G7.1 verification: Lab/RSI capability readiness boundaries, JUDGE_CALIBRATED safety anchor,
and 6-role alignment of `harness/improver_prompt.py`."""

from __future__ import annotations

from evowiki.harness import anchors, improver_prompt
from evowiki.harness.capabilities import evaluate_rsi_capabilities
from evowiki.service.wiring.llm_wiring import lab_enabled


def test_lab_defaults_disabled_and_judge_calibrated_reflects_anchor():
    assert lab_enabled({}) is False
    assert anchors.JUDGE_CALIBRATED is False


def test_four_distinct_capability_statuses_and_ready_state():
    # 1. lab_disabled (default)
    r_off = evaluate_rsi_capabilities(
        lab_on=False, has_learning_model=True, has_independent_judge=True,
    )
    assert r_off.lab_enabled is False
    assert r_off.propose_only is (not anchors.JUDGE_CALIBRATED)
    assert r_off.judge_calibrated is anchors.JUDGE_CALIBRATED
    for name in ("propose", "forge_tool", "propose_patch"):
        c = r_off.by_name(name)
        assert c.status == "lab_disabled" and not c.available

    # 2. no_independent_judge (single vendor)
    r_single = evaluate_rsi_capabilities(
        lab_on=True, has_learning_model=True, has_independent_judge=False,
    )
    for name in ("propose", "forge_tool", "propose_patch"):
        assert r_single.by_name(name).status == "no_independent_judge"

    # 3. missing_dependency (per-capability isolation: propose stays ready even if wasmtime/git/simulator missing!)
    r_dep = evaluate_rsi_capabilities(
        lab_on=True, has_learning_model=True, has_independent_judge=True,
        has_wasm_runtime=False, has_git_worktree=True, has_simulator=False,
    )
    assert r_dep.by_name("propose").status == "ready"
    assert r_dep.by_name("propose").available is True
    assert r_dep.by_name("forge_tool").status == "missing_dependency"
    assert "wasmtime" in r_dep.by_name("forge_tool").missing
    assert r_dep.by_name("propose_patch").status == "missing_dependency"
    assert "simulator" in r_dep.by_name("propose_patch").missing

    # 4. quota_exhausted
    r_quota = evaluate_rsi_capabilities(
        lab_on=True, has_learning_model=True, has_independent_judge=True,
        quota_exhausted=True,
    )
    for name in ("propose", "forge_tool", "propose_patch"):
        assert r_quota.by_name(name).status == "quota_exhausted"
        assert not r_quota.by_name(name).available

    # 5. All ready (propose_only mirrors `not anchors.JUDGE_CALIBRATED`)
    r_ready = evaluate_rsi_capabilities(
        lab_on=True, has_learning_model=True, has_independent_judge=True,
        has_wasm_runtime=True, has_git_worktree=True, has_simulator=True,
    )
    assert r_ready.summary_blockers == ()
    assert r_ready.propose_only is (not anchors.JUDGE_CALIBRATED)
    assert r_ready.judge_calibrated is False
    for name in ("propose", "forge_tool", "propose_patch"):
        assert r_ready.by_name(name).status == "ready"


def test_improver_prompt_removes_h10_and_adds_planner_call_tool_delta_guidance():
    text = improver_prompt.SYSTEM
    assert "H10" not in text
    assert "planner" in text
    assert "call_tool" in text
    assert "DeltaOp" in text
    assert "FailedMutation" in text
