"""P1-18 regression tests:
1. Hardened Rubric quote gate (rejects 1-char / punctuation / stopword / filler / duplicate trivial
   quotes; accepts legitimate short math/code formulas like F=ma, Ax=b, O(n log n), p<0.05).
2. Strongly-typed `/wiki/rsi/inbox/preferences` and `/wiki/rsi/inbox/mute` FastAPI contracts.
3. Production RSI pipeline wiring: L0 static + output gate short-circuit -> L1 probe mix ->
   Atomic Binary Rubric -> Composite Utility U -> Weak-signal aggregation -> Quiet inbox 7-day
   cooldown & permanent mute, keeping `anchors.JUDGE_CALIBRATED = False`.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from evowiki.contracts.h1_rules import RuleItem
from evowiki.harness import anchors
from evowiki.harness.diff import KeyOp, PackDiff
from evowiki.harness.gate import evaluate_l1_rubric_gate
from evowiki.harness.inbox import (
    WeakImplicitSignal,
    aggregate_weak_signals,
    mark_inbox_notified,
    mute_failure_class,
    record_and_check_weak_signal,
)
from evowiki.harness.replay import ReplayResult
from evowiki.harness.rubric import (
    DEFAULT_BASE_RUBRIC,
    RubricItem,
    RubricVerdict,
    verify_rubric_verdicts,
)
from evowiki.service import routes_rsi, rsi_runs
from evowiki.service.deps import current_user, get_services
from evowiki.store import harness as pack_store
from evowiki.store.harness_rsi_ledger import PgHarnessRsiStore
from tests.harness.test_round import (
    H4,
    NOW,
    Env,
    FakeImprover,
    FakeReplay,
    U,
    caseset,
)
from tests.runtime.helpers import make_user
from tests.teach.fake_approvals import FakeApprovals

# ---------------------------------------------------------------------------
# 1. Hardened Rubric Quote Verification
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("bad_quote", "text", "expected_prefix"),
    [
        ("的", "我的答案", "stopword_only_quote"),
        ("了", "完成了任务", "stopword_only_quote"),
        ("。", "答案在这里。", "punctuation_only_quote"),
        ("...", "答案...在这里", "punctuation_only_quote"),
        ("的了是在", "这里的了是在一起的", "stopword_only_quote"),
        ("a", "this is a test answer", "stopword_only_quote"),
        ("the", "the gradient points uphill", "stopword_only_quote"),
        ("the and of", "the and of these terms", "stopword_only_quote"),
        ("1", "step 1 explains momentum", "trivial_quote"),
        ("ok", "ok let us derive it", "stopword_only_quote"),
        ("好的", "好的，下面开始推导", "trivial_quote"),
        ("如下所示", "公式如下所示：F=ma", "trivial_quote"),
        ("梯度", "梯度下降沿着负梯度方向更新", "trivial_quote"),
    ],
)
def test_rubric_rejects_trivial_punctuation_stopword_and_filler_quotes(
    bad_quote: str, text: str, expected_prefix: str
):
    items = DEFAULT_BASE_RUBRIC
    verdicts = [
        RubricVerdict(criterion_id=it.criterion_id, passed=True, quote=bad_quote)
        for it in items
    ]
    verified, rate, violations = verify_rubric_verdicts(items, verdicts, text)
    assert rate == 0.0
    assert all(not v.passed for v in verified)
    assert len(violations) == len(items)
    assert all(v.startswith(f"{expected_prefix}:") for v in violations)


@pytest.mark.parametrize(
    ("formula_quote", "text"),
    [
        ("F=ma", "牛顿第二定律给出 F=ma，表明合外力等于质量乘加速度。"),
        ("E=mc^2", "质能方程写作 E=mc^2，揭示质量与能量等价。"),
        ("Ax = b", "线性方程组可写成矩阵形式 Ax = b 求解。"),
        ("a^2+b^2=c^2", "勾股定理满足 a^2+b^2=c^2。"),
        ("O(n log n)", "归并排序的最坏时间复杂度为 O(n log n)。"),
        ("p<0.05", "当显著性水平 p<0.05 时拒绝零假设。"),
        ("x ∈ R", "对任意实数 x ∈ R 均有平方非负。"),
        ("∑x_i", "样本均值等于 (1/n) ∑x_i。"),
    ],
)
def test_rubric_accepts_legitimate_short_math_and_code_formulas(formula_quote: str, text: str):
    item = RubricItem(
        criterion_id="formula_grounded",
        source="base_quality",
        question="是否给出准确的核心公式或复杂度表达？",
    )
    verified, rate, violations = verify_rubric_verdicts(
        [item],
        [RubricVerdict(criterion_id=item.criterion_id, passed=True, quote=formula_quote)],
        text,
    )
    assert rate == 1.0
    assert verified[0].passed is True
    assert violations == ()


def test_rubric_rejects_mechanical_duplicate_short_quote_reuse_across_criteria():
    items = DEFAULT_BASE_RUBRIC
    text = "牛顿第二定律写作 F=ma，描述力、质量与加速度关系，建议用斜面小车实验验证。"
    verdicts = [
        RubricVerdict(criterion_id=it.criterion_id, passed=True, quote="F=ma")
        for it in items
    ]
    verified, rate, violations = verify_rubric_verdicts(items, verdicts, text)
    # First criterion may cite F=ma, but mechanical copying across 4 more distinct criteria is rejected
    assert rate == round(1 / len(items), 6)
    assert rate < 1.0
    assert sum(v.passed for v in verified) == 1
    assert sum(v.startswith("duplicate_trivial_quote:") for v in violations) == len(items) - 1


# ---------------------------------------------------------------------------
# 2. Strongly-typed /wiki/rsi/inbox/preferences & /wiki/rsi/inbox/mute Routes
# ---------------------------------------------------------------------------


def _inbox_test_client(pool, clock_box: list[datetime], uid: str = "u_inbox_route") -> TestClient:
    make_user(pool, uid)
    app = FastAPI()
    app.include_router(routes_rsi.router)
    svc = SimpleNamespace(pool=pool, clock=lambda: clock_box[0])
    app.dependency_overrides[get_services] = lambda: svc
    app.dependency_overrides[current_user] = lambda: uid
    return TestClient(app)


def test_rsi_inbox_routes_return_typed_model_with_cooldown_and_permanent_mute(pool):
    clock_box = [datetime(2026, 12, 21, 10, 0, tzinfo=UTC)]
    uid = "u_inbox_route"
    client = _inbox_test_client(pool, clock_box, uid=uid)

    # Initial GET returns typed RsiInboxPrefOut with no muted classes and not in cooldown
    r0 = client.get("/wiki/rsi/inbox/preferences")
    assert r0.status_code == 200
    body0 = routes_rsi.RsiInboxPrefOut.model_validate(r0.json())
    assert body0.user_id == uid
    assert body0.muted_classes == []
    assert body0.last_notified_at is None
    assert body0.cooldown_days == 7
    assert body0.in_cooldown is False
    assert body0.next_notify_at is None

    # Blank failure_class is rejected with 422
    bad = client.post("/wiki/rsi/inbox/mute", json={"failure_class": "   "})
    assert bad.status_code == 422

    # Permanent mute persists across requests
    r1 = client.post("/wiki/rsi/inbox/mute", json={"failure_class": " verbose_intro "})
    assert r1.status_code == 200
    body1 = routes_rsi.RsiInboxPrefOut.model_validate(r1.json())
    assert body1.muted_classes == ["verbose_intro"]
    assert body1.in_cooldown is False

    # Recording a badge notification activates 7-day cooldown
    store = PgHarnessRsiStore(pool)
    mark_inbox_notified(store, uid, now=clock_box[0])

    clock_box[0] = clock_box[0] + timedelta(days=3)
    r2 = client.get("/wiki/rsi/inbox/preferences")
    assert r2.status_code == 200
    body2 = routes_rsi.RsiInboxPrefOut.model_validate(r2.json())
    assert body2.muted_classes == ["verbose_intro"]
    assert body2.in_cooldown is True
    assert body2.next_notify_at == datetime(2026, 12, 28, 10, 0, tzinfo=UTC)

    # After 7 days cooldown expires cleanly while mute remains permanent
    clock_box[0] = datetime(2026, 12, 28, 10, 0, tzinfo=UTC)
    r3 = client.get("/wiki/rsi/inbox/preferences")
    assert r3.status_code == 200
    body3 = routes_rsi.RsiInboxPrefOut.model_validate(r3.json())
    assert body3.muted_classes == ["verbose_intro"]
    assert body3.in_cooldown is False
    assert body3.next_notify_at is None


# ---------------------------------------------------------------------------
# 3. Production RSI Pipeline Wiring (L0 -> Rubric -> Utility -> Weak Signals -> Quiet Inbox)
# ---------------------------------------------------------------------------


def test_l0_static_gate_short_circuits_before_smoke_replay_and_logs_failed_mutation(pool):
    ledger = PgHarnessRsiStore(pool)
    user_rule = RuleItem(rule_id="r_u1", scope="H1.write", text="先给直觉例子", source="user")
    bad_diff = PackDiff(ops=(KeyOp("H1.write", "粗暴覆盖全部规则"),))
    env = Env(pool, improver=FakeImprover(bad_diff), rsi_ledger=ledger)
    with pool.connection() as conn:
        pack_store.set_value(
            conn, U, "H1.write", [user_rule.model_dump(mode="json")],
            source="user", why="用户规则", now=NOW,
        )
        conn.commit()

    res = env.run(manual=True)
    assert res.status == "failed"
    assert "L0 静态门控拒绝" in res.reason
    # Zero smoke replays or L1 judge calls spent!
    assert env.replay.calls == []
    logged = ledger.list_failed_mutations(U, now=NOW)
    assert len(logged) == 1
    assert logged[0].failed_stage == "L0_static"
    assert logged[0].scope == "H1.write"


def test_l0_output_sensor_rejects_leaked_guidance_marker_and_logs_failed_mutation(pool):
    ledger = PgHarnessRsiStore(pool)

    class LeakedReplay(FakeReplay):
        def __call__(self, case, candidate, *, base_pack, base_spec, deps):
            out = super().__call__(case, candidate, base_pack=base_pack, base_spec=base_spec, deps=deps)
            if candidate.ops:
                return ReplayResult(
                    case_id=out.case_id,
                    text="正文 ⟦内部提示词泄漏⟧ 结束",
                    writer_provider=out.writer_provider,
                    run_id=out.run_id,
                    cost=out.cost,
                    latency_s=0.4,
                )
            return out

    env = Env(pool, replay=LeakedReplay(), rsi_ledger=ledger)
    res = env.run(manual=True)
    assert res.status == "failed"
    assert "L0 输出门控拒绝" in res.reason
    logged = ledger.list_failed_mutations(U, now=NOW)
    assert len(logged) == 1
    assert logged[0].failed_stage == "L0_static"
    assert "leaked_guidance_marker" in logged[0].why


def test_production_rubric_gate_utility_l1_probes_and_uncalibrated_propose_only(pool):
    ledger = PgHarnessRsiStore(pool)

    class FormulaReplay(FakeReplay):
        def __call__(self, case, candidate, *, base_pack, base_spec, deps):
            self.calls.append((case.case_id, candidate))
            mark = "候选" if candidate.ops or candidate.spec_ops else "现行"
            text = (
                f"{mark}说明：牛顿第二定律写成 F=ma，帮助直观理解加速度来源。"
                f"另外通过矩阵方程 Ax = b 演示求解步骤，并用归并排序 O(n log n) 对照复杂度，"
                f"检验阈值 p<0.05，最后总结练习清单方便课后巩固。"
            )
            return ReplayResult(
                case_id=case.case_id,
                text=text,
                writer_provider="anthropic",
                run_id=f"r-{len(self.calls)}",
                cost=0.02 if mark == "候选" else 0.01,
                latency_s=1.5 if mark == "候选" else 1.0,
            )

    # 1. Insufficient L1 probes (< 2 anchors) fails closed to thin when enforce_l1_probe_mix=True
    approvals = FakeApprovals(ask=False)
    env = Env(
        pool,
        cases=caseset(n=3, anchors=1),
        replay=FormulaReplay(),
        rsi_ledger=ledger,
        enforce_l1_probe_mix=True,
        propose_only=True,
        approvals=approvals,
    )
    r_thin = env.run(manual=True)
    assert r_thin.status == "thin"
    assert env.rounds()[0].decision["gate"]["l1_probes"]["status"] == "insufficient_evidence"

    # 2. One-character rubric judge fails L1_rubric and records FailedMutation
    def bad_rubric_judge(items, _case, _cand):
        return [RubricVerdict(criterion_id=it.criterion_id, passed=True, quote="的") for it in items]

    env.cases = caseset(n=3, anchors=2)
    env.deps = replace(env.deps, rubric_judge=bad_rubric_judge)
    r_bad = env.run(manual=True, now=NOW + timedelta(minutes=5))
    assert r_bad.status == "failed"
    assert any(m.failed_stage == "L1_probe" for m in ledger.list_failed_mutations(U, now=NOW + timedelta(minutes=5)))

    # 3. Grounded rubric judge with legitimate short formulas + distinct quotes passes
    #    but production still requires approval until calibration is available.
    distinct_quotes = [
        "F=ma",
        "Ax = b",
        "O(n log n)",
        "p<0.05",
        "最后总结练习清单方便课后巩固",
        "帮助直观理解加速度来源",
    ]

    def good_rubric_judge(items, _case, _cand):
        return [
            RubricVerdict(criterion_id=it.criterion_id, passed=True, quote=distinct_quotes[i])
            for i, it in enumerate(items)
        ]

    env.deps = replace(env.deps, rubric_judge=good_rubric_judge, propose_only=not anchors.JUDGE_CALIBRATED)
    r_ok = env.run(manual=True, now=NOW + timedelta(minutes=10))
    assert r_ok.status == "asked"
    assert anchors.JUDGE_CALIBRATED is False
    gate_data = env.rounds()[0].decision["gate"]
    assert gate_data["l1_probes"]["ready"] is True
    assert gate_data["rubric_gate"]["verdict"] == "pass"
    assert gate_data["rubric_gate"]["pass_rate"] == 1.0
    assert gate_data["rubric_gate"]["judge_calibrated"] is False
    assert gate_data["utility"]["status"] == "comparable"
    assert gate_data["utility"]["utility"] is not None
    # Verify standalone helper preserves unknown_price for cost=None
    unpriced = evaluate_l1_rubric_gate(
        items=DEFAULT_BASE_RUBRIC[:1],
        verdicts=[RubricVerdict(criterion_id=DEFAULT_BASE_RUBRIC[0].criterion_id, passed=True, quote="F=ma")],
        evaluated_text="牛顿定律 F=ma",
        cost_base=0.01,
        cost_cand=None,
        latency_base=1.0,
        latency_cand=1.0,
        failure_case_ids=["f1", "f2"],
        anchor_case_ids=["a1", "a2"],
    )
    assert unpriced.utility.status == "unknown_price"
    assert unpriced.judge_calibrated is False


def test_weak_signal_aggregation_and_quiet_inbox_cooldown_and_permanent_mute_in_production_round(pool):
    ledger = PgHarnessRsiStore(pool)
    day1 = NOW.date()

    # Record 5 weak signals on day 1 across 5 sessions -> NOT corroborated, never popup
    for i in range(1, 6):
        c1 = record_and_check_weak_signal(
            ledger,
            WeakImplicitSignal(
                signal_id=f"w_{i}",
                user_id=U,
                failure_class="H4.deep.max_tool_calls",
                kind="interrupted_generation",
                session_id=f"sess_{i}",
                local_day=day1,
                summary="中断了生成",
                created_at=NOW + timedelta(minutes=i),
            ),
        )
        assert not c1.corroborated and not c1.popup_allowed

    # Add 6th weak signal on day 2 -> corroborated (still popup_allowed=False)
    c2 = record_and_check_weak_signal(
        ledger,
        WeakImplicitSignal(
            signal_id="w_6",
            user_id=U,
            failure_class="H4.deep.max_tool_calls",
            kind="immediate_rewrite",
            session_id="sess_6",
            local_day=day1 + timedelta(days=1),
            summary="次日再次重写",
            created_at=NOW + timedelta(days=1),
        ),
    )
    assert c2.corroborated and not c2.popup_allowed
    agg = aggregate_weak_signals(ledger, U, today=day1 + timedelta(days=1))
    assert agg[0].failure_class == "H4.deep.max_tool_calls" and agg[0].corroborated is True

    approvals = FakeApprovals(ask=True)
    env = Env(pool, improver=FakeImprover(H4), rsi_ledger=ledger, approvals=approvals)

    # Round 1: enters quiet inbox WITH badge, never popup, records weak_corroboration & notification timestamp
    t1 = NOW + timedelta(days=1, hours=1)
    r1 = env.run(manual=True, now=t1)
    assert r1.status == "asked"
    d1 = env.rounds()[0].decision
    assert d1["inbox_delivery"]["deliver_to_inbox"] is True
    assert d1["inbox_delivery"]["show_badge_notification"] is True
    assert d1["inbox_delivery"]["popup_interrupt"] is False
    assert d1["weak_corroboration"][0]["corroborated"] is True
    assert approvals.proposals[-1]["content"]["inbox"]["show_badge"] is True
    assert approvals.proposals[-1]["content"]["inbox"]["popup_interrupt"] is False

    # Round 2 (2 days later, inside 7-day cooldown): enters quiet inbox SILENTLY (show_badge=False)
    t2 = t1 + timedelta(days=2)
    r2 = env.run(manual=True, now=t2)
    assert r2.status == "asked"
    d2 = env.rounds()[0].decision
    assert d2["inbox_delivery"]["deliver_to_inbox"] is True
    assert d2["inbox_delivery"]["show_badge_notification"] is False
    assert d2["inbox_delivery"]["reason"] == "delivered_silently_in_cooldown"
    assert approvals.proposals[-1]["content"]["inbox"]["show_badge"] is False
    proposals_before_mute = len(approvals.proposals)

    # Permanently mute `H4.deep.max_tool_calls`
    mute_failure_class(ledger, U, "H4.deep.max_tool_calls", now=t2 + timedelta(hours=1))

    # Round 3 (10 days later): muted class NEVER creates a proposal or notifies
    t3 = t1 + timedelta(days=10)
    r3 = env.run(manual=True, now=t3)
    assert r3.status == "no_change"
    assert "永久静音" in r3.reason
    d3 = env.rounds()[0].decision
    assert d3["inbox_delivery"]["deliver_to_inbox"] is False
    assert d3["inbox_delivery"]["reason"] == "muted_failure_class"
    assert len(approvals.proposals) == proposals_before_mute


def test_service_rsi_runs_wires_pg_harness_rsi_store_and_weak_signal_recording(pool):
    uid = "u_service_wiring"
    make_user(pool, uid)
    ids = iter(["wsig_1", "wsig_2", "wsig_3"])
    svc = SimpleNamespace(
        pool=pool,
        deep=None,
        gateway=None,
        actions=None,
        clock=lambda: NOW,
        new_id=lambda _p: next(ids),
    )
    rounds = rsi_runs._harness(svc)
    assert isinstance(rounds.deps.rsi_ledger, PgHarnessRsiStore)
    assert rounds.deps.propose_only is (not anchors.JUDGE_CALIBRATED)

    cor = rsi_runs.record_weak_signal(
        svc, uid, failure_class="verbose_intro", kind="skipped_section",
        session_id="sess_svc_1", summary="跳过开场白",
    )
    assert cor.total_events == 1
    assert cor.corroborated is False
    assert cor.popup_allowed is False
