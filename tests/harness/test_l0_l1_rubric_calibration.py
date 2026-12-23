"""G7.3 verification: L0 zero-cost static sensor short-circuit + FailedMutation logging,
atomic binary rubric with hard quote-in-text verification, composite utility U edge cases
(comparable / unknown_price / zero_baseline / incomparable), ReplayResult.cost None preservation,
L1 >=4 unique probe enforcement, and swap/A-A/length calibration keeping JUDGE_CALIBRATED=False."""

from __future__ import annotations

from datetime import UTC, datetime

from evowiki.contracts.h1_rules import RuleItem
from evowiki.contracts.harness_pack import HarnessPack
from evowiki.harness import anchors
from evowiki.harness.diff import KeyOp, PackDiff
from evowiki.harness.l0_gate import L0SensorInput, run_l0_gate
from evowiki.harness.replay import ReplayResult
from evowiki.harness.replay_assistant import _cost, _latency
from evowiki.harness.rubric import (
    RubricVerdict,
    build_rubric_items,
    compute_composite_utility,
    evaluate_rubric_calibration,
    select_l1_probes,
    verify_rubric_verdicts,
)
from evowiki.llm.models import LLMCall
from evowiki.store.harness_rsi_ledger import InMemoryHarnessRsiStore

NOW = datetime(2026, 12, 21, 12, 0, tzinfo=UTC)


def _call(cost: float | None, latency: float | None = 0.5) -> LLMCall:
    return LLMCall(
        id="c1", input_hash="h", purpose="assistant.turn", prompt_version="v1",
        subject="u1", provider="fake", model="m", model_version=None, params={},
        raw_output="", parsed_output=None, cost=cost, latency=latency, ts=NOW,
    )


def test_l0_gate_short_circuits_invalid_diff_and_sensor_violations_and_logs_failed_mutation():
    ledger = InMemoryHarnessRsiStore()
    user_item = RuleItem(rule_id="r_u1", scope="H1.assistant", text="简洁回答", source="user")
    pack = HarnessPack(1, {"H1.assistant": [user_item.model_dump(mode="json")]})

    # 1. Diff attempting bulk string overwrite fails at L0 and logs FailedMutation
    bad_diff = PackDiff(ops=(KeyOp(name="H1.assistant", value="整段覆盖"),))
    res1 = run_l0_gate(bad_diff, pack, sources={}, defaults={}, ledger=ledger, user_id="u1", now=NOW)
    assert not res1.passed
    assert res1.recorded_mutation_id is not None
    logged = ledger.list_failed_mutations("u1", now=NOW)
    assert len(logged) == 1 and logged[0].failed_stage == "L0_static"

    # 2. Valid diff + broken cache prefix / ungrounded quote / missing expected tool fails at L0
    good_diff = PackDiff(ops=(KeyOp(name="H4.assistant.max_tool_calls", value=8),))
    sensor = L0SensorInput(
        output_text="这是一段回答，引用了未出现的话。",
        expected_tools=("read_page",),
        actual_tools=("search_sources",),
        tool_errors=2,
        tool_calls=4,
        prefix_hashes=("sha_a", "sha_b"),
        cited_quotes=("根本不在原文里的引文",),
        source_corpus="这里是真实原文内容。",
    )
    res2 = run_l0_gate(
        good_diff, HarnessPack(1, {}), sources={}, defaults={"H4.assistant.max_tool_calls": 6},
        sensor=sensor, ledger=ledger, user_id="u1", now=NOW,
    )
    assert not res2.passed
    assert not res2.cache_prefix_ok
    assert not res2.action_consistent
    assert res2.tool_error_rate == 0.5
    assert any("cache_prefix_broken" in f for f in res2.failures)
    assert any("citation_ungrounded" in f for f in res2.failures)
    assert any("action_inconsistent" in f for f in res2.failures)
    assert len(ledger.list_failed_mutations("u1", now=NOW)) == 2


def test_atomic_binary_rubric_enforces_5_to_8_items_and_hard_quote_verification():
    items = build_rubric_items(
        feedback_questions=["先给直觉例子再推导公式", "不要堆砌术语"],
        memory_questions=["优先用 Python 代码示例"],
    )
    assert 5 <= len(items) <= 8
    assert items[0].source == "user_feedback"
    assert items[2].source == "user_memory"

    text = "先看一个直觉例子：把梯度想成下山最陡的方向。下面用 Python 代码演示一次更新。"
    verdicts = [
        RubricVerdict(criterion_id=items[0].criterion_id, passed=True, quote="把梯度想成下山最陡的方向"),
        RubricVerdict(criterion_id=items[1].criterion_id, passed=True, quote="编造的不存在的引文"),
        RubricVerdict(criterion_id=items[2].criterion_id, passed=True, quote="Python 代码演示一次更新"),
        RubricVerdict(criterion_id=items[3].criterion_id, passed=True, quote=""),
        RubricVerdict(criterion_id=items[4].criterion_id, passed=False, quote=""),
    ]
    verified, pass_rate, violations = verify_rubric_verdicts(items, verdicts, text)
    # Only items[0] and items[2] have valid verbatim quotes; items[1] (ungrounded) & items[3] (empty) flipped False!
    assert verified[0].passed is True
    assert verified[1].passed is False
    assert verified[2].passed is True
    assert verified[3].passed is False
    assert pass_rate == round(2 / len(items), 6)
    assert any("ungrounded_quote" in v for v in violations)
    assert any("empty_quote" in v for v in violations)


def test_composite_utility_handles_all_four_statuses_and_replay_preserves_unpriced_none():
    # Replay assistant _cost preserves None instead of masking as 0.0!
    assert _cost([_call(0.02), _call(None)]) is None
    assert _cost([_call(0.02), _call(0.03)]) == 0.05
    assert _latency([_call(0.01, 0.4), _call(0.01, 0.6)]) == 1.0
    rr = ReplayResult(case_id="c1", text="ok", writer_provider="p", run_id="r1", cost=None, latency_s=1.2)
    assert rr.cost is None and rr.latency_s == 1.2

    # 1. Comparable: higher cost & latency penalize utility
    u_cmp = compute_composite_utility(
        pass_rate=0.8, cost_base=0.10, cost_cand=0.20, latency_base=2.0, latency_cand=4.0,
    )
    assert u_cmp.status == "comparable"
    assert u_cmp.cost_penalty == 0.15
    assert u_cmp.latency_penalty == 0.10
    assert u_cmp.utility == 0.55

    # 2. Cheaper / faster candidate has zero penalty
    u_fast = compute_composite_utility(
        pass_rate=0.8, cost_base=0.20, cost_cand=0.10, latency_base=4.0, latency_cand=2.0,
    )
    assert u_fast.status == "comparable" and u_fast.utility == 0.8

    # 3. Unknown price (cost None) -> NEVER treated as 0.0
    u_unp = compute_composite_utility(
        pass_rate=0.8, cost_base=0.10, cost_cand=None, latency_base=2.0, latency_cand=2.0,
    )
    assert u_unp.status == "unknown_price" and u_unp.utility is None

    # 4. Zero baseline -> NEVER divides by zero
    u_zero = compute_composite_utility(
        pass_rate=0.8, cost_base=0.0, cost_cand=0.10, latency_base=2.0, latency_cand=2.0,
    )
    assert u_zero.status == "zero_baseline" and u_zero.utility is None

    # 5. Missing latency / NaN -> incomparable
    u_inc = compute_composite_utility(
        pass_rate=0.8, cost_base=0.10, cost_cand=0.10, latency_base=None, latency_cand=2.0,
    )
    assert u_inc.status == "incomparable" and u_inc.utility is None


def test_l1_probe_selection_requires_at_least_4_unique_probes_2_fail_2_anchor():
    # Insufficient: duplicate case shared between fail & anchor leaves only 3 unique probes
    bad = select_l1_probes(["f1", "f2"], ["f2", "a1"])
    assert not bad.ready and bad.status == "insufficient_evidence"

    # Sufficient: 2 failures + 2 distinct anchors -> 4 probes (up to 5)
    ok = select_l1_probes(["f1", "f2", "f3"], ["a1", "a2", "a3"])
    assert ok.ready and ok.status == "ready"
    assert len(ok.all_ids) == 5
    assert len(set(ok.all_ids)) == 5
    assert set(ok.failure_ids) >= {"f1", "f2"}
    assert set(ok.anchor_ids) >= {"a1", "a2"}


def test_calibration_controls_measure_aa_swap_length_and_mirror_judge_calibrated():
    rep = evaluate_rubric_calibration(
        aa_scores=[(0.8, 0.8), (0.6, 0.6), (1.0, 1.0)],
        swap_pairs=[(1, 1), (-1, -1), (0, 0)],
        length_pairs=[(0.8, 0.8), (0.8, 0.8), (0.6, 0.6)],
    )
    assert rep.aa_false_positive_rate == 0.0
    assert rep.swap_agreement_rate == 1.0
    assert rep.length_bias_rate == 0.0
    assert rep.judge_calibrated is anchors.JUDGE_CALIBRATED
    assert anchors.JUDGE_CALIBRATED is False
