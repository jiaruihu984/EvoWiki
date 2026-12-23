"""G7.4 verification: anti-Clippy signal classification, multi-day & >=3-session corroboration,
quiet inbox 7-day cooldown, permanent per-failure_class mute (PG persistence), and L2 proposal card."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta

from evowiki.harness.inbox import (
    L2ProposalCard,
    StrongSignal,
    WeakImplicitSignal,
    evaluate_inbox_delivery,
    mark_inbox_notified,
    mute_failure_class,
    record_and_check_weak_signal,
)
from evowiki.store.harness_rsi_ledger import InMemoryHarnessRsiStore, PgHarnessRsiStore

DAY1 = date(2026, 12, 21)
NOW = datetime(2026, 12, 21, 10, 0, tzinfo=UTC)


def test_five_weak_signals_same_day_never_corroborate_or_popup():
    """Anti-Clippy rule: 5 implicit signals on the SAME day (even across 5 sessions) must NOT
    corroborate or trigger any popup/proposal."""
    store = InMemoryHarnessRsiStore()
    for i in range(1, 6):
        res = record_and_check_weak_signal(
            store,
            WeakImplicitSignal(
                signal_id=f"w{i}",
                user_id="u1",
                failure_class="verbose_intro",
                kind="interrupted_generation",
                session_id=f"sess-{i}",
                local_day=DAY1,
                summary="打断了冗长开场白",
                created_at=NOW + timedelta(minutes=i),
            ),
        )
        assert res.popup_allowed is False
        assert res.corroborated is False
        assert res.distinct_days == 1

    # Adding a 6th event on DAY2 (now 2 distinct days & 6 distinct sessions >= 3) corroborates
    # as low-weight evidence (still popup_allowed=False!)
    res_day2 = record_and_check_weak_signal(
        store,
        WeakImplicitSignal(
            signal_id="w6",
            user_id="u1",
            failure_class="verbose_intro",
            kind="skipped_section",
            session_id="sess-6",
            local_day=DAY1 + timedelta(days=1),
            summary="第二天再次跳过冗长开场白",
            created_at=NOW + timedelta(days=1),
        ),
    )
    assert res_day2.corroborated is True
    assert res_day2.distinct_days == 2
    assert res_day2.distinct_sessions == 6
    assert res_day2.popup_allowed is False


def test_quiet_inbox_7_day_cooldown_permanent_mute_and_l2_card_contract(pool):
    """Real PG persistence of permanent mute + 7-day badge cooldown + L2 proposal card."""
    store = PgHarnessRsiStore(pool)
    uid = "u_g7_inbox"

    # Strong signal is well-typed and distinct from weak signals
    strong = StrongSignal(
        signal_id="s1", user_id=uid, failure_class="missing_code_example",
        kind="explicit_correction", reason="每次讲算法都请附 Python 最小示例", created_at=NOW,
    )
    assert strong.kind == "explicit_correction"

    # 1. First delivery: enters quiet inbox WITH badge, NEVER popup interrupt
    d1 = evaluate_inbox_delivery(store, uid, "missing_code_example", now=NOW)
    assert d1.deliver_to_inbox is True
    assert d1.show_badge_notification is True
    assert d1.popup_interrupt is False
    mark_inbox_notified(store, uid, now=NOW)

    # 2. Second delivery 3 days later: enters inbox SILENTLY (in 7-day cooldown)
    d2 = evaluate_inbox_delivery(store, uid, "verbose_intro", now=NOW + timedelta(days=3))
    assert d2.deliver_to_inbox is True
    assert d2.show_badge_notification is False
    assert d2.popup_interrupt is False
    assert d2.reason == "delivered_silently_in_cooldown"

    # 3. After 7 days: badge allowed again
    d3 = evaluate_inbox_delivery(store, uid, "verbose_intro", now=NOW + timedelta(days=7))
    assert d3.deliver_to_inbox is True
    assert d3.show_badge_notification is True

    # 4. Permanent mute of `verbose_intro` survives fresh store instantiation (restart)
    mute_failure_class(store, uid, "verbose_intro", now=NOW + timedelta(days=7))
    restarted_store = PgHarnessRsiStore(pool)
    d_muted = evaluate_inbox_delivery(restarted_store, uid, "verbose_intro", now=NOW + timedelta(days=30))
    assert d_muted.deliver_to_inbox is False
    assert d_muted.show_badge_notification is False
    assert d_muted.reason == "muted_failure_class"

    # Unmuted class still delivers cleanly
    d_other = evaluate_inbox_delivery(restarted_store, uid, "missing_code_example", now=NOW + timedelta(days=30))
    assert d_other.deliver_to_inbox is True

    # 5. L2 proposal card carries all 3 required user actions + optional trial_scope
    card = L2ProposalCard(
        proposal_id="prop-1",
        failure_class="missing_code_example",
        scope="H1.deep.write",
        title="算法小节默认附带可运行的最小代码示例",
        summary="新增 1 条 H1.deep.write 原子规则",
        trigger_cases=("case-1", "case-2"),
        l1_summary="4/4 探针通过，U 提升 +0.22",
        estimated_cost_delta="每次写页预计 +3%",
        trial_scope="仅算法类页面试运行 7 天",
    )
    assert card.actions == ("approve", "reject", "mute_class")
    assert card.trial_scope is not None
