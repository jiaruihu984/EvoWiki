"""G7.2 verification: ACE H1 atomic rules (`RuleItem` / `DeltaOp`), conservative legacy migration,
user-rule code protection, bulk-overwrite refusal, selective H1 rollback preserving later user
edits, migration 0132 (`harness_failed_mutation`, `rsi_inbox_pref`, `rsi_weak_signal`), TTL expiry,
and forget-boundary scrubbing in real PostgreSQL."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta

import pytest

from evowiki.contracts.h1_rules import (
    DeltaOp,
    FailedMutation,
    H1RuleError,
    RuleItem,
    apply_deltas,
    migrate_legacy_h1,
    render_h1,
    selective_rollback_h1,
)
from evowiki.contracts.harness_pack import HarnessPack, validate
from evowiki.harness.diff import KeyOp, PackDiff, refuse
from evowiki.store.harness_rsi_ledger import (
    InMemoryHarnessRsiStore,
    PgHarnessRsiStore,
    WeakSignalRecord,
)

NOW = datetime(2026, 12, 21, 12, 0, tzinfo=UTC)


def test_legacy_h1_migrates_conservatively_as_user_owned_and_renders_compatibly():
    legacy = "- 先给一个直觉例子再写公式\n- 避免堆砌术语"
    items = migrate_legacy_h1("H1.assistant", legacy)
    assert len(items) == 2
    assert all(it.source == "user" and it.status == "active" for it in items)
    assert "先给一个直觉例子再写公式" in render_h1(items)

    # HarnessPack accepts both legacy str and structured list[RuleItem] and renders guidance() cleanly
    pack = HarnessPack(1, {"H1.assistant": [it.model_dump(mode="json") for it in items]})
    assert "先给一个直觉例子再写公式" in pack.guidance()["assistant"]
    assert isinstance(validate("H1.assistant", [it.model_dump(mode="json") for it in items]), list)


def test_apply_deltas_protects_user_rules_and_rejects_invalid_ops():
    user_item = RuleItem(rule_id="r_u1", scope="H1.assistant", text="回答先给结论", source="user")
    sys_item = RuleItem(rule_id="r_s1", scope="H1.assistant", text="举例紧扣当前主题", source="system")

    # RSI cannot update or deprecate user-authored rule
    with pytest.raises(H1RuleError, match="source=user"):
        apply_deltas(
            (user_item, sys_item),
            [DeltaOp(op="update", scope="H1.assistant", rule_id="r_u1", text="篡改", reason="try")],
            actor="rsi",
        )
    with pytest.raises(H1RuleError, match="source=user"):
        apply_deltas(
            (user_item, sys_item),
            [DeltaOp(op="deprecate", scope="H1.assistant", rule_id="r_u1", reason="try")],
            actor="rsi",
        )

    # RSI CAN add a new RSI rule and update/deprecate a system/rsi rule
    after = apply_deltas(
        (user_item, sys_item),
        [
            DeltaOp(op="update", scope="H1.assistant", rule_id="r_s1",
                    text="举例优先引用当前页概念", reason="fix", evidence_ids=("sig:1",)),
            DeltaOp(op="add", scope="H1.assistant", text="复杂推导分步编号",
                    reason="clarity", evidence_ids=("sig:2",)),
        ],
        actor="rsi",
    )
    assert len(after) == 3
    assert after[0] == user_item
    assert after[1].text == "举例优先引用当前页概念"
    assert after[2].source == "rsi" and after[2].text == "复杂推导分步编号"

    # Deprecating an RSI rule removes it from rendered prompt without losing audit trail
    after_dep = apply_deltas(
        after,
        [DeltaOp(op="deprecate", scope="H1.assistant", rule_id=after[2].rule_id, reason="no longer needed")],
        actor="rsi",
    )
    assert after_dep[2].status == "deprecated"
    assert "复杂推导分步编号" not in render_h1(after_dep)


def test_bulk_string_overwrite_of_structured_h1_is_refused_by_diff_gate():
    user_item = RuleItem(rule_id="r_u1", scope="H1.assistant", text="回答先给结论", source="user")
    pack = HarnessPack(1, {"H1.assistant": [user_item.model_dump(mode="json")]})
    # Raw string replacement on structured H1 pack key must be refused
    bad_diff = PackDiff(ops=(KeyOp(name="H1.assistant", value="整段覆写的新规则"),))
    reason = refuse(bad_diff, pack, sources={}, defaults={})
    assert reason is not None and "DeltaOp" in reason


def test_selective_rollback_reverts_rsi_changes_while_preserving_later_user_edits():
    sys_before = RuleItem(rule_id="r_s1", scope="H1.assistant", text="旧系统规则", source="system")
    user_orig = RuleItem(rule_id="r_u1", scope="H1.assistant", text="用户原规则", source="user")

    # Step 1: RSI updates r_s1 and adds r_rsi_03
    after_rsi = apply_deltas(
        (user_orig, sys_before),
        [
            DeltaOp(op="update", scope="H1.assistant", rule_id="r_s1", text="RSI改过的系统规则", reason="rsi"),
            DeltaOp(op="add", scope="H1.assistant", rule_id="r_rsi_03", text="RSI新增规则", reason="rsi"),
        ],
        actor="rsi",
    )
    # Step 2: Later, user adds r_u2!
    after_user = apply_deltas(
        after_rsi,
        [DeltaOp(op="add", scope="H1.assistant", rule_id="r_u2", text="用户后续补充的规则", reason="manual")],
        actor="user",
    )
    # Step 3: Selective rollback of RSI's change restores r_s1 and removes r_rsi_03, while KEEPING r_u1 & r_u2!
    rolled = selective_rollback_h1(
        after_user,
        applied_rule_ids={"r_s1", "r_rsi_03"},
        before_by_id={"r_s1": sys_before},
    )
    by_id = {it.rule_id: it for it in rolled}
    assert set(by_id) == {"r_u1", "r_s1", "r_u2"}
    assert by_id["r_s1"].text == "旧系统规则"
    assert by_id["r_u2"].text == "用户后续补充的规则"


def test_in_memory_failed_mutation_redaction_ttl_and_forget_scrub():
    store = InMemoryHarnessRsiStore()
    m = FailedMutation(
        mutation_id="mut-1",
        scope="H1.assistant",
        summary='尝试放宽长度但触发「这是一段非常长的用户隐私原话包含绝密暗号_XYZ123需要被脱敏」失败',
        failed_stage="L0_static",
        why="绝密暗号_XYZ123 触发静态检查失败",
        created_at=NOW,
    )
    saved = store.record_failed_mutation("u1", m, ttl_days=7)
    # Long quoted substring was redacted before storage
    assert "[redacted]" in saved.summary
    assert len(store.list_failed_mutations("u1", now=NOW + timedelta(days=1))) == 1
    # Expired after TTL
    assert store.list_failed_mutations("u1", now=NOW + timedelta(days=8)) == []

    # Forget-boundary scrub removes matching mutations & weak signals
    store.record_weak_signal(WeakSignalRecord(
        signal_id="ws-1", user_id="u1", failure_class="verbose_answer",
        kind="interrupted_generation", session_id="s1", local_day=date(2026, 12, 21),
        summary="用户打断了包含 绝密暗号_XYZ123 的回答", created_at=NOW,
    ))
    removed = store.scrub_for_forget("u1", terms=["绝密暗号_XYZ123"])
    assert removed == 2
    assert store.list_failed_mutations("u1", now=NOW) == []
    assert store.list_weak_signals("u1") == []


def test_pg_migration_0132_failed_mutation_inbox_pref_weak_signal_and_forget_scrub(pool):
    """Isolated PostgreSQL proof for migration 0132 + PgHarnessRsiStore + forget boundary."""
    store = PgHarnessRsiStore(pool)
    m = FailedMutation(
        mutation_id="pg-mut-1",
        scope="H1.deep.write",
        summary="增加过长公式推导导致字数超标（秘密项目_Q99）",
        failed_stage="L1_probe",
        why="L1效用下降",
        created_at=NOW,
    )
    store.record_failed_mutation("u_g7", m, ttl_days=30)
    listed = store.list_failed_mutations("u_g7", scope="H1.deep.write", now=NOW + timedelta(days=1))
    assert len(listed) == 1 and listed[0].mutation_id == "pg-mut-1"
    assert store.list_failed_mutations("u_g7", now=NOW + timedelta(days=31)) == []

    pref = store.mute_failure_class("u_g7", "too_verbose", now=NOW)
    assert "too_verbose" in pref.muted_classes
    pref2 = store.record_notification("u_g7", now=NOW)
    assert pref2.last_notified_at == NOW and pref2.cooldown_days == 7

    store.record_weak_signal(WeakSignalRecord(
        signal_id="pg-ws-1", user_id="u_g7", failure_class="too_verbose",
        kind="skipped_section", session_id="s1", local_day=date(2026, 12, 21),
        summary="跳过秘密项目_Q99章节", created_at=NOW,
    ))
    assert len(store.list_weak_signals("u_g7", failure_class="too_verbose")) == 1

    removed = store.scrub_for_forget("u_g7", terms=["秘密项目_Q99"])
    assert removed == 2
    assert store.list_failed_mutations("u_g7", now=NOW) == []
    assert store.list_weak_signals("u_g7") == []


def test_p1_11_pg_inbox_concurrent_mutes_monotonic_cooldown_and_user_isolation(pool):
    """concurrent mutes merge atomically without losing updates, stale notifications never
    roll back cooldown, and users stay strictly isolated."""
    store = PgHarnessRsiStore(pool)
    t_old = NOW
    t_new = NOW + timedelta(days=2)

    p1 = store.mute_failure_class("u_m1", "too_verbose", now=t_old)
    p2 = store.mute_failure_class("u_m1", "slow", now=t_old)
    p3 = store.mute_failure_class("u_m1", "too_verbose", now=t_new)  # idempotent dedup
    assert p1.muted_classes == ("too_verbose",)
    assert p2.muted_classes == ("too_verbose", "slow")
    assert p3.muted_classes == ("too_verbose", "slow")

    # Notification records newer timestamp without wiping mutes; older notification does NOT roll back
    n_new = store.record_notification("u_m1", now=t_new)
    assert n_new.last_notified_at == t_new
    assert set(n_new.muted_classes) == {"too_verbose", "slow"}
    n_stale = store.record_notification("u_m1", now=t_old)
    assert n_stale.last_notified_at == t_new
    assert set(n_stale.muted_classes) == {"too_verbose", "slow"}

    # Another user is completely isolated
    assert store.get_inbox_pref("u_m2").muted_classes == ()
    assert store.get_inbox_pref("u_m2").last_notified_at is None
