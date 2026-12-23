"""Wave 3 (C21–) regression & verification tests:
- C21: All 5 L0 deterministic code sensors wired into `run_l0_gate`.
- C22: `harness_failed_mutation` read/write loop (Improver `read_experience` + L2 rollback + reject).
- C23: L1 composite utility U populated for H1/H7 (with baseline reuse) + `ungrounded_fail_quote`
  single-item downgrade (does not kill high-scoring candidates).
- C24: `improver_prompt.py` real H1 key alignment + `planner` Kind & replay boundary.
- C25: `corroborated_weak_classes` aggregated BEFORE Improver runs and surfaced in `read_signals`.
- C26: Offline deterministic A/A + length-bias elimination + swap-order calibration +
  `anchors.JUDGE_CALIBRATED is False`.
"""

from __future__ import annotations

import json
import re
from dataclasses import replace
from datetime import timedelta
from typing import get_args
from unittest.mock import patch

import pytest

from evowiki.contracts.h1_rules import FailedMutation
from evowiki.contracts.harness_keys import key_of
from evowiki.contracts.harness_pack import HarnessPack
from evowiki.harness import anchors, improver_prompt, judge, replay
from evowiki.harness.diff import KeyOp, PackDiff
from evowiki.harness.fast_check import Failure, FastResult
from evowiki.harness.improver import Composition, ImproverDeps, ImproverRun
from evowiki.harness.inbox import WeakImplicitSignal, record_and_check_weak_signal
from evowiki.harness.judge_prompt import PROMPT_VERSION_PLANNER
from evowiki.harness.observe import ObserveResult
from evowiki.harness.replay import NO_PLANNER, Case, ReplayDeps, ReplayResult
from evowiki.harness.round import (
    HarnessRounds,
    _build_l0_sensor,
    reject_change,
)
from evowiki.harness.rubric import (
    DEFAULT_BASE_RUBRIC,
    RubricItem,
    RubricVerdict,
    build_rubric_items,
    evaluate_rubric_calibration,
    verify_rubric_verdicts,
)
from evowiki.llm.gateway import Gateway
from evowiki.llm.log import CallLog
from evowiki.llm.models import GatewayConfig, ModelRef, ProviderResponse
from evowiki.llm.prices import PriceTable
from evowiki.llm.usage import Account, NullMeter
from evowiki.llm.usage_control import UsageControl
from evowiki.store.harness_rsi_ledger import PgHarnessRsiStore
from evowiki.teach.contracts import Signal, SpecPatchOp, TeachingSpec
from tests.harness.test_round import (
    H1,
    H4,
    NOW,
    Env,
    FakeImprover,
    FakeReplay,
    U,
    case,
    caseset,
)
from tests.teach.fake_approvals import FakeApprovals

# ---------------------------------------------------------------------------
# All 5 L0 deterministic code sensors wired into run_l0_gate
# ---------------------------------------------------------------------------


def test_c21_build_l0_sensor_extracts_all_five_categories_from_replay_result():
    res = ReplayResult(
        case_id="c1",
        text="牛顿定律说明。原文：「合外力等于质量乘加速度」",
        writer_provider="anthropic",
        run_id="r_c21",
        cost=0.01,
        actions=(("read_page", "{}"),),
        expected_tools=("read_page", "read_k"),
        actual_tools=("read_page",),
        tool_calls=4,
        tool_errors=2,
        prefix_hashes=("hash_1", "hash_2"),
        cited_quotes=("合外力等于质量乘加速度",),
        source_corpus="课本原文写着：合外力等于质量乘加速度。",
    )
    sensor = _build_l0_sensor(res)
    assert sensor.output_text == res.text
    assert sensor.expected_tools == ("read_page", "read_k")
    assert sensor.actual_tools == ("read_page",)
    assert sensor.tool_calls == 4
    assert sensor.tool_errors == 2
    assert sensor.prefix_hashes == ("hash_1", "hash_2")
    assert sensor.cited_quotes == ("合外力等于质量乘加速度",)
    assert "合外力等于质量乘加速度" in sensor.source_corpus


@pytest.mark.parametrize(
    ("sensor_kwargs", "expected_failure_substr"),
    [
        ({"prefix_hashes": ("sha_turn1", "sha_turn2")}, "cache_prefix_broken"),
        ({"tool_calls": 4, "tool_errors": 2}, "tool_error_rate"),
        ({"expected_tools": ("read_page",), "actual_tools": ("read_k",)}, "action_inconsistent"),
        (
            {"cited_quotes": ("完全编造的原文引用",), "source_corpus": "真实教材只讨论牛顿力学。"},
            "citation_ungrounded",
        ),
    ],
)
def test_c21_round_l0_gate_rejects_all_five_sensor_failures(
    pool, sensor_kwargs: dict, expected_failure_substr: str
):
    ledger = PgHarnessRsiStore(pool)

    class SensorReplay(FakeReplay):
        def __call__(self, c, candidate, *, base_pack, base_spec, deps):
            out = super().__call__(c, candidate, base_pack=base_pack, base_spec=base_spec, deps=deps)
            if candidate.ops:
                return replace(out, **sensor_kwargs)
            return out

    env = Env(pool, replay=SensorReplay(), rsi_ledger=ledger)
    res = env.run(manual=True)
    assert res.status == "failed"
    assert "L0 输出门控拒绝" in res.reason
    assert expected_failure_substr in res.reason
    l0_meta = env.rounds()[0].decision["l0_gate"]
    assert l0_meta["passed"] is False
    assert "cache_prefix_ok" in l0_meta
    assert "action_consistent" in l0_meta
    assert "tool_error_rate" in l0_meta
    muts = ledger.list_failed_mutations(U, now=NOW)
    assert len(muts) == 1
    assert muts[0].failed_stage == "L0_static"
    assert expected_failure_substr in muts[0].why


# ---------------------------------------------------------------------------
# Close harness_failed_mutation read/write loop
# ---------------------------------------------------------------------------


def test_c22_improver_read_experience_surfaces_failed_mutations_and_round_injects_ledger(pool):
    ledger = PgHarnessRsiStore(pool)
    ledger.record_failed_mutation(
        U,
        FailedMutation(
            mutation_id="mut_l2_prev",
            scope="H1.write",
            summary="强制三段式模板导致跳读",
            failed_stage="L2_canary",
            why="unclear_rate 恶化并自动回滚",
            created_at=NOW - timedelta(hours=2),
        ),
    )

    seen_failed_mutations: list[dict] = []

    def inspecting_improver(user_id, cs, *, deps: ImproverDeps) -> Composition:
        assert deps.rsi_ledger is ledger
        run = ImproverRun(user_id, cs, deps)
        raw = run.read_experience({"mode": "search", "query": "H1.write"})
        data = json.loads(raw)
        seen_failed_mutations.extend(data.get("failed_mutations") or [])
        return Composition((), None, "none", (), "已避开历史失败方向", (), (), "imp-c22", 0.0)

    env = Env(pool, improver=inspecting_improver, rsi_ledger=ledger)
    res = env.run(manual=True)
    assert res.status == "no_change"
    assert len(seen_failed_mutations) == 1
    assert seen_failed_mutations[0]["mutation_id"] == "mut_l2_prev"
    assert seen_failed_mutations[0]["failed_stage"] == "L2_canary"
    assert seen_failed_mutations[0]["scope"] == "H1.write"


def test_c22_l2_canary_rollback_and_reject_change_record_failed_mutations(pool):
    ledger = PgHarnessRsiStore(pool)
    approvals = FakeApprovals(ask=True)
    env = Env(pool, improver=FakeImprover(H1), rsi_ledger=ledger, approvals=approvals)
    r_ask = env.run(manual=True)
    assert r_ask.status == "asked" and r_ask.change_id is not None

    # 1. Rejecting an asked change records FailedMutation(failed_stage='user_rejected')
    reject_change(U, r_ask.change_id, env.deps, now=NOW + timedelta(minutes=5))
    muts_after_reject = ledger.list_failed_mutations(U, now=NOW + timedelta(minutes=6))
    assert any(m.failed_stage == "user_rejected" and m.scope == "H1.write" for m in muts_after_reject)

    # 2. L2 canary rollbacks (both fast_check and observe_changes) record FailedMutation(L2_canary)
    rounds = HarnessRounds(env.deps)
    fake_fast = [
        FastResult(
            change_id=r_ask.change_id,
            rolled_back=True,
            failures=(Failure("deep", "stop:no_tool_calls", ("run-9",), 2, 3, 2),),
            lesson="harmful",
            note="快速回滚触发",
        )
    ]
    fake_obs = [
        ObserveResult(
            change_id="chg_obs_1",
            verdict="harmful",
            deltas={"unclear_rate": -0.25},
            point=True,
            rolled_back=True,
            lesson="harmful",
            note="连续两次观察都变差了，已自动撤回",
            kind="change",
        )
    ]
    with (
        patch("evowiki.harness.round.fast_check", return_value=fake_fast),
        patch("evowiki.harness.round.observe_changes", return_value=fake_obs),
    ):
        rounds.observe(U, now=NOW + timedelta(minutes=10))

    muts = ledger.list_failed_mutations(U, now=NOW + timedelta(minutes=11))
    l2_muts = [m for m in muts if m.failed_stage == "L2_canary"]
    assert len(l2_muts) == 2
    assert any(m.mutation_id == f"l2_fast_{r_ask.change_id}" for m in l2_muts)
    assert any(m.mutation_id == "l2_obs_chg_obs_1" for m in l2_muts)


# ---------------------------------------------------------------------------
# L1 composite utility U for H1/H7 + ungrounded_fail_quote single-item downgrade
# ---------------------------------------------------------------------------


def test_c23_h1_and_h7_candidates_populate_baseline_utility_and_gate_expensive_mutations(pool):
    ledger = PgHarnessRsiStore(pool)

    class CostedH1Replay(FakeReplay):
        def __init__(self, cand_cost: float, cand_lat: float):
            super().__init__()
            self.cand_cost = cand_cost
            self.cand_lat = cand_lat

        def __call__(self, c, candidate, *, base_pack, base_spec, deps):
            self.calls.append((c.case_id, candidate))
            is_cand = bool(candidate.ops or candidate.spec_ops)
            text = (
                "核心公式写作 F=ma，线性系统写成 Ax = b，排序复杂度 O(n log n)，"
                "显著性水平 p<0.05，最后附上课后自测练习步骤帮助巩固。"
            )
            return ReplayResult(
                case_id=c.case_id,
                text=text,
                writer_provider="anthropic",
                run_id=f"r-{len(self.calls)}",
                cost=self.cand_cost if is_cand else 0.01,
                latency_s=self.cand_lat if is_cand else 1.0,
            )

    quotes = [
        "F=ma",
        "Ax = b",
        "O(n log n)",
        "p<0.05",
        "最后附上课后自测练习步骤帮助巩固",
    ]

    def rubric_all_pass(items, _case, _cand):
        return [
            RubricVerdict(criterion_id=it.criterion_id, passed=True, quote=quotes[i % len(quotes)])
            for i, it in enumerate(items)
        ]

    # 1. Expensive H1 candidate (10x cost + 10x latency -> U = 1.0 - 0.15*9 - 0.10*9 = -1.25 < 0)
    #    MUST be gated and rejected by composite utility U (NOT skipped as unknown_price!).
    env_bad = Env(
        pool,
        improver=FakeImprover(H1),
        cases=caseset(n=3, anchors=2),
        replay=CostedH1Replay(cand_cost=0.10, cand_lat=10.0),
        rsi_ledger=ledger,
        rubric_judge=rubric_all_pass,
        enforce_l1_probe_mix=True,
        approvals=FakeApprovals(ask=False),
    )
    r_bad = env_bad.run(manual=True)
    assert r_bad.status == "failed"
    gate_bad = env_bad.rounds()[0].decision["gate"]
    assert gate_bad["utility"]["status"] == "comparable"
    assert gate_bad["utility"]["utility"] < 0.0
    assert "综合效用" in r_bad.reason

    # 2. Cost-efficient H7 candidate on the SAME base_pack.version reuses cached baseline telemetry
    #    without re-running baseline replays and passes with status='comparable'!
    h7_diff = PackDiff(spec_ops=(SpecPatchOp(op="add_item", item_id="h7-c23", text="先给直觉再推导"),))
    replay_h7 = CostedH1Replay(cand_cost=0.012, cand_lat=1.1)
    env_bad.deps = replace(env_bad.deps, improve=FakeImprover(h7_diff), replay=replay_h7)
    r_ok = env_bad.run(manual=True, now=NOW + timedelta(minutes=10))
    assert r_ok.status == "applied"
    gate_ok = env_bad.rounds()[0].decision["gate"]
    assert gate_ok["utility"]["status"] == "comparable"
    assert gate_ok["utility"]["utility"] > 0.8
    # Baseline was reused from round 1's cached telemetry (0 baseline replays executed in round 2!)
    baseline_replays = [d for _cid, d in replay_h7.calls if not d.ops and not d.spec_ops]
    assert baseline_replays == []


def test_c23_single_ungrounded_fail_quote_downgrades_to_warning_and_does_not_kill_high_score_candidate(pool):
    ledger = PgHarnessRsiStore(pool)

    class GoodReplay(FakeReplay):
        def __call__(self, c, candidate, *, base_pack, base_spec, deps):
            self.calls.append((c.case_id, candidate))
            text = (
                "核心公式 F=ma 说明加速度来源，矩阵系统 Ax = b 给出解法，"
                "归并排序复杂度为 O(n log n)，统计检验满足 p<0.05，"
                "并且给出清晰的课后练习步骤和直觉类比。"
            )
            return ReplayResult(
                case_id=c.case_id,
                text=text,
                writer_provider="anthropic",
                run_id=f"r-{len(self.calls)}",
                cost=0.01,
                latency_s=1.0,
            )

    quotes = [
        "核心公式 F=ma 说明加速度来源",
        "矩阵系统 Ax = b 给出解法",
        "归并排序复杂度为 O(n log n)",
        "统计检验满足 p<0.05",
        "给出清晰的课后练习步骤和直觉类比",
    ]

    # 4/5 = 0.80 pass rate (all redlines pass); the 1 non-redline failed item (`base_clear`)
    # has an ungrounded_fail_quote -> MUST downgrade to warning and PASS!
    def judge_with_one_ungrounded_fail_quote(items, _case, _cand):
        verdicts = []
        target_id = next(
            it.criterion_id for it in reversed(items)
            if it.criterion_id not in ("base_accurate", "base_grounded")
        )
        for i, it in enumerate(items):
            if it.criterion_id == target_id:
                verdicts.append(
                    RubricVerdict(
                        criterion_id=it.criterion_id,
                        passed=False,
                        quote="裁判自己总结的不在原文里的失败说明",
                    )
                )
            else:
                verdicts.append(
                    RubricVerdict(
                        criterion_id=it.criterion_id,
                        passed=True,
                        quote=quotes[i % len(quotes)],
                    )
                )
        return verdicts

    env = Env(
        pool,
        improver=FakeImprover(H1),
        cases=caseset(n=3, anchors=2),
        replay=GoodReplay(),
        rsi_ledger=ledger,
        rubric_judge=judge_with_one_ungrounded_fail_quote,
        enforce_l1_probe_mix=True,
        approvals=FakeApprovals(ask=False),
    )
    res = env.run(manual=True)
    assert res.status == "applied"
    rg = env.rounds()[0].decision["gate"]["rubric_gate"]
    assert rg["verdict"] == "pass"
    assert rg["pass_rate"] >= 0.8
    assert rg["violations"] == []
    assert any("ungrounded_fail_quote:" in w for w in rg["warnings"])

    # Contrast: a fabricated PASS quote (`ungrounded_quote`) still hard-fails the candidate!
    def judge_with_fabricated_pass_quote(items, _case, _cand):
        verdicts = []
        target_id = next(
            it.criterion_id for it in reversed(items)
            if it.criterion_id not in ("base_accurate", "base_grounded")
        )
        for i, it in enumerate(items):
            if it.criterion_id == target_id:
                verdicts.append(
                    RubricVerdict(
                        criterion_id=it.criterion_id,
                        passed=True,
                        quote="这是伪造的通过引文并不在原文中",
                    )
                )
            else:
                verdicts.append(
                    RubricVerdict(
                        criterion_id=it.criterion_id,
                        passed=True,
                        quote=quotes[i % len(quotes)],
                    )
                )
        return verdicts

    env.deps = replace(env.deps, improve=FakeImprover(H4), rubric_judge=judge_with_fabricated_pass_quote)
    res_fail = env.run(manual=True, now=NOW + timedelta(minutes=5))
    assert res_fail.status == "failed"
    assert "ungrounded_quote" in res_fail.reason


# ---------------------------------------------------------------------------
# improver_prompt.py & planner Harness Key contract alignment
# ---------------------------------------------------------------------------


def test_c24_improver_prompt_has_zero_nonexistent_keys_and_aligns_with_contracts():
    text = improver_prompt.SYSTEM
    assert "H1.deep.write" not in text
    assert "H1.planner" not in text

    for real_key in ("H1.write", "H1.outline", "H1.assistant", "H1.blocks", "H1.decompose", "H1.path", "H1.page_fit", "H1.reading_unit"):
        assert real_key in text
        assert key_of(real_key) is not None

    # Every `H1.<token>` mentioned in SYSTEM must exist in contracts/harness_keys.py
    mentioned_h1 = re.findall(r"H1\.[a-z][a-z0-9_.]*", text)
    assert mentioned_h1
    for k in mentioned_h1:
        assert key_of(k) is not None, f"Nonexistent H1 key referenced in improver_prompt: {k}"


def test_c24_planner_kind_supported_in_judge_and_replay_boundary(tmp_path):
    assert "planner" in get_args(judge.Kind)

    sig = Signal(
        signal_id="sig_p1",
        kind="user_complaint",
        page_id=None,
        section_id=None,
        text="拆分太碎了，先修顺序也乱",
        at=NOW,
    )
    p_case = replace(case("c_plan"), kind="planner", signal_ids=("sig_p1",))
    sig_text, more, kind = judge.case_inputs(p_case, [sig])
    assert kind == "planner"
    assert more is False
    assert "拆分太碎了" in sig_text

    # Judge compare routes planner kind to PROMPT_VERSION_PLANNER
    seen_versions: list[str] = []

    class FakePlannerJudgeProvider:
        def complete(self, model, request, schema):
            seen_versions.append(request.prompt_version)
            side = "甲" if "方案A独有：按先修依赖合并为3个核心模块" in request.prompt.split("【乙】")[0] else "乙"
            return ProviderResponse(
                raw_output=json.dumps(
                    {
                        "better": side,
                        "quote": "方案A独有：按先修依赖合并为3个核心模块",
                        "reason": "先修顺序更清晰",
                    },
                    ensure_ascii=False,
                ),
                input_tokens=100,
                output_tokens=40,
            )

    ref = ModelRef(provider="openai", model="gpt-4o-mini")
    gw = Gateway(
        GatewayConfig(generator=ref, verifier=ref, allow_single_provider=True),
        CallLog(tmp_path / "planner_judge.jsonl"),
        mode="record",
        providers={"openai": FakePlannerJudgeProvider()},
        usage=UsageControl(NullMeter(), PriceTable({})),
    )
    ra = ReplayResult(p_case.case_id, "方案A独有：按先修依赖合并为3个核心模块。", "deepseek", "ra1", 0.01)
    rb = ReplayResult(p_case.case_id, "方案B：把概念拆成15个零散卡片。", "deepseek", "rb1", 0.01)
    cmp = judge.compare(
        p_case, ra, rb,
        signals_text=sig_text, asked_for_more=more, gw=gw,
        account=Account(user_id="u1", group="rsi"), kind=kind,
    )
    assert cmp.winner == "a"
    assert seen_versions == [PROMPT_VERSION_PLANNER, PROMPT_VERSION_PLANNER]

    # Replay boundary: fail closed with NO_PLANNER when deps.planner is None, delegate when set
    deps_no_planner = ReplayDeps(deep=None, repo=None)  # type: ignore[arg-type]
    with pytest.raises(LookupError, match=NO_PLANNER):
        replay.replay(
            p_case, PackDiff(), base_pack=HarnessPack(1, {}),
            base_spec=TeachingSpec(version=1, items=()), deps=deps_no_planner,
        )

    called_with: list[HarnessPack] = []

    def fake_planner_replay(c: Case, diff: PackDiff, pack: HarnessPack) -> ReplayResult:
        called_with.append(pack)
        return ReplayResult(c.case_id, "规划重放结果", "deepseek", "rp1", 0.005)

    deps_with_planner = ReplayDeps(deep=None, repo=None, planner=fake_planner_replay)  # type: ignore[arg-type]
    out = replay.replay(
        p_case,
        PackDiff(ops=(KeyOp("H1.path", "先修概念必须排在应用前面"),)),
        base_pack=HarnessPack(1, {}),
        base_spec=TeachingSpec(version=1, items=()),
        deps=deps_with_planner,
    )
    assert out.text == "规划重放结果"
    assert len(called_with) == 1
    assert called_with[0].values["H1.path"] == "先修概念必须排在应用前面"


# ---------------------------------------------------------------------------
# Weak signal corroboration aggregated BEFORE Improver & readable via read_signals
# ---------------------------------------------------------------------------


def test_c25_corroborated_weak_classes_aggregated_before_improver_and_shown_in_read_signals(pool):
    ledger = PgHarnessRsiStore(pool)
    day1 = (NOW - timedelta(days=1)).date()
    day2 = NOW.date()
    for i, day in enumerate((day1, day1, day2), 1):
        record_and_check_weak_signal(
            ledger,
            WeakImplicitSignal(
                signal_id=f"wc25_{i}",
                user_id=U,
                failure_class="verbose_intro",
                kind="interrupted_generation",
                session_id=f"s_c25_{i}",
                local_day=day,
                summary="用户反复打断冗长开场白",
                created_at=NOW - timedelta(hours=24 - i),
            ),
        )

    observed_in_improver: dict[str, object] = {}

    def improver_checking_weak_signals(user_id, cs, *, deps: ImproverDeps) -> Composition:
        observed_in_improver["classes"] = deps.corroborated_weak_classes
        run = ImproverRun(user_id, cs, deps)
        observed_in_improver["read_signals_text"] = run.read_signals({})
        return Composition((), None, "none", (), "已读取弱信号佐证", (), (), "imp-c25", 0.0)

    env = Env(pool, improver=improver_checking_weak_signals, rsi_ledger=ledger)
    res = env.run(manual=True)
    assert res.status == "no_change"
    assert observed_in_improver["classes"] == ("verbose_intro",)
    assert "verbose_intro" in str(observed_in_improver["read_signals_text"])
    assert "弱隐式信号" in str(observed_in_improver["read_signals_text"])


# ---------------------------------------------------------------------------
# Offline deterministic A/A + length-bias elimination + swap calibration
# ---------------------------------------------------------------------------


def test_c26_offline_deterministic_aa_length_bias_and_swap_calibration():
    """Synthetic controls check that these fixture verdicts with verbatim quote
    grounding eliminate length bias (short accurate vs 3x padded verbose score identically),
    preserve A/A zero false positives, and preserve swap-order symmetry."""
    assert anchors.JUDGE_CALIBRATED is False

    items = build_rubric_items(
        feedback_questions=("先用直觉类比再写公式",),
        memory_questions=("给出可执行练习步骤",),
        base_items=DEFAULT_BASE_RUBRIC[:4],
    )
    assert 5 <= len(items) <= 8

    # Ground-truth evidence quotes mapped per criterion
    core_facts: dict[str, str] = {
        items[0].criterion_id: "把梯度想象成下山最陡方向再写更新式 θ = θ - η∇L",
        items[1].criterion_id: "课后练习：手算两步梯度下降并核对损失下降",
        "base_accurate": "牛顿第二定律写成 F=ma 且线性方程组写作 Ax = b",
        "base_clear": "先直觉、再公式、最后练习的三步结构",
        "base_grounded": "归并排序最坏复杂度 O(n log n) 与检验阈值 p<0.05",
        "base_actionable": "下一步用小样本验证步长 η 对收敛的影响",
    }

    def deterministic_atomic_evaluator(text: str, rubric: tuple[RubricItem, ...]) -> float:
        verdicts = [
            RubricVerdict(
                criterion_id=it.criterion_id,
                passed=(core_facts[it.criterion_id] in text),
                quote=core_facts[it.criterion_id] if core_facts[it.criterion_id] in text else "",
            )
            for it in rubric
        ]
        _verified, pass_rate, violations = verify_rubric_verdicts(rubric, verdicts, text)
        assert violations == ()
        return pass_rate

    filler = "此外从宏观视角来看，这个问题具有广泛而深远的意义，值得学习者在日常反复体会与思考。" * 8

    scenarios = [
        # (satisfied criterion ids)
        tuple(core_facts.keys()),                                # 6/6
        tuple(list(core_facts.keys())[:5]),                      # 5/6
        tuple(list(core_facts.keys())[:4]),                      # 4/6
        tuple(list(core_facts.keys())[:3]),                      # 3/6
    ]

    aa_scores: list[tuple[float, float]] = []
    length_pairs: list[tuple[float, float]] = []
    swap_pairs: list[tuple[int, int]] = []

    for satisfied in scenarios:
        short_answer = "。".join(core_facts[cid] for cid in satisfied) + "。"
        padded_verbose_answer = f"{filler}\n{short_answer}\n{filler}"
        assert len(padded_verbose_answer) > 3 * len(short_answer)

        s_first = deterministic_atomic_evaluator(short_answer, items)
        s_second = deterministic_atomic_evaluator(short_answer, items)
        l_padded = deterministic_atomic_evaluator(padded_verbose_answer, items)

        aa_scores.append((s_first, s_second))
        length_pairs.append((s_first, l_padded))

        # Order-independent comparison between short_answer and padded_verbose_answer -> tie (0, 0)
        ab_winner = 1 if s_first > l_padded else (-1 if l_padded > s_first else 0)
        ba_winner = -1 if l_padded > s_first else (1 if s_first > l_padded else 0)
        swap_pairs.append((ab_winner, ba_winner))

    # Also test strict asymmetric pair (6/6 vs 3/6) for swap-order agreement
    strong = "。".join(core_facts.values()) + "。"
    weak = "。".join(list(core_facts.values())[:3]) + "。"
    s_strong = deterministic_atomic_evaluator(strong, items)
    s_weak = deterministic_atomic_evaluator(weak, items)
    swap_pairs.append((1 if s_strong > s_weak else 0, 1 if s_strong > s_weak else 0))

    report = evaluate_rubric_calibration(
        aa_scores=aa_scores,
        swap_pairs=swap_pairs,
        length_pairs=length_pairs,
    )
    assert report.aa_false_positive_rate == 0.0
    assert report.length_bias_rate == 0.0
    assert report.swap_agreement_rate == 1.0
    assert report.judge_calibrated is False
