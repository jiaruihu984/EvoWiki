"""Regression tests for P0-07 (H1 user rule protection against reset/omitted value/tampering/
deletion) and P1-16 (H1 DeltaOp incremental validation, application, replay, persistence, approval,
and selective rollback preserving user edits)."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime

import pytest
from pydantic import ValidationError

from evowiki.contracts.h1_rules import DeltaOp, RuleItem, parse_h1_value
from evowiki.contracts.harness_pack import EMPTY, HarnessInvalid, HarnessPack
from evowiki.harness.change_source import undo_change
from evowiki.harness.diff import (
    KeyOp,
    PackDiff,
    apply_diff,
    complexity,
    diff_from_json,
    diff_to_json,
    refuse,
    resolve_diff,
    rollback_diff,
)
from evowiki.harness.improver import ImproverRun, _ComposeArgs, _KeyOpIn, _ProposeArgs
from evowiki.harness.leak import CaseWords
from evowiki.harness.round import approve_change
from evowiki.store import harness as pack_store
from tests.harness.test_improver import CASES, Improver, deps
from tests.harness.test_round import Env, FakeImprover, U
from tests.runtime.helpers import make_user
from tests.teach.fake_approvals import FakeApprovals

NOW = datetime(2026, 12, 21, 15, 0, tzinfo=UTC)


def _item(
    rule_id: str,
    text: str,
    *,
    scope: str = "H1.assistant",
    source: str = "user",
    status: str = "active",
    evidence_ids: tuple[str, ...] = (),
) -> dict:
    return RuleItem(
        rule_id=rule_id,
        scope=scope,
        text=text,
        source=source,  # type: ignore[arg-type]
        status=status,  # type: ignore[arg-type]
        evidence_ids=evidence_ids,
    ).model_dump(mode="json")


# --- H1 user rule protection ------------------------------------------------------------


def test_h1_reset_none_refused_and_blocked_at_apply_diff():
    pack = HarnessPack(1, {"H1.assistant": [_item("r_u1", "回答先给结论", source="user")]})
    diff = PackDiff((KeyOp("H1.assistant", None),))

    for sources in ({}, {"H1.assistant": "improver"}):
        reason = refuse(diff, pack, sources=sources, defaults={})
        assert reason is not None and "source=user" in reason

    with pytest.raises(HarnessInvalid, match="source=user"):
        apply_diff(pack, diff)


def test_h1_omitted_value_rejected_by_propose_and_compose_schemas():
    with pytest.raises(ValidationError):
        _KeyOpIn.model_validate({"name": "H1.assistant"})
    with pytest.raises(ValidationError):
        _ProposeArgs.model_validate({
            "kind": "specific",
            "ops": [{"name": "H1.assistant"}],
            "rationale": "省略 value",
        })
    with pytest.raises(ValidationError):
        _ComposeArgs.model_validate({
            "decision": "merge",
            "ops": [{"name": "H1.assistant"}],
            "citations": ["signal:sig1"],
            "rationale": "省略 value",
        })
    # Explicit null still parses (so non-protected keys can reset to default)
    parsed = _ProposeArgs.model_validate({
        "kind": "specific",
        "ops": [{"name": "H1.assistant", "value": None}],
        "rationale": "恢复默认",
    })
    assert parsed.ops[0].value is None


def test_h1_list_replacement_cannot_drop_or_mutate_user_rule_or_forge_source():
    u1 = _item("r_u1", "回答先给结论", source="user")
    s1 = _item("r_s1", "先举例子", source="system")
    r1 = _item("r_rsi1", "分步编号", source="rsi")
    pack = HarnessPack(1, {"H1.assistant": [u1, s1, r1]})

    bad_payloads = [
        [],  # empty list drops user rule
        [s1, r1],  # omits user rule
        [_item("r_u1", "回答先给结论", source="rsi"), s1],  # mutates source user -> rsi
        [_item("r_u1", "回答先给结论", source="system"), s1],  # mutates source user -> system
        [_item("r_u1", "改写用户规则", source="user"), s1],  # mutates text
        [_item("r_u1", "回答先给结论", source="user", status="deprecated"), s1],  # deprecates user rule
        [_item("r_u1", "回答先给结论", source="user", evidence_ids=("sig:9",)), s1],  # mutates evidence
        [u1, _item("r_u1", "影分身篡改", source="rsi")],  # duplicate rule_id shadowing attack
        [u1, _item("r_fake_u", "伪造用户规则", source="user")],  # forges source=user on new rule
        [u1, _item("r_s1", "先举例子", source="user")],  # forges source=user on existing system rule
        [u1, _item("r_other", "作用域错", scope="H1.write", source="rsi")],  # wrong scope
        "整段文本覆写",  # raw string overwrite
    ]
    for bad in bad_payloads:
        diff = PackDiff((KeyOp("H1.assistant", bad),))
        assert refuse(diff, pack, sources={}, defaults={}) is not None, bad
        with pytest.raises(HarnessInvalid):
            apply_diff(pack, diff)

    # Sequential ops in a single diff cannot bypass protection either
    seq_bypass = PackDiff((
        KeyOp("H1.assistant", [u1, _item("r_rsi2", "保留用户规则", source="rsi")]),
        KeyOp("H1.assistant", None),
    ))
    assert refuse(seq_bypass, pack, sources={}, defaults={}) is not None
    with pytest.raises(HarnessInvalid):
        apply_diff(pack, seq_bypass)


def test_h1_reset_allowed_when_no_user_rules_exist():
    pack = HarnessPack(1, {"H1.assistant": [_item("r_rsi1", "分步说明", source="rsi")]})
    diff = PackDiff((KeyOp("H1.assistant", None),))
    assert refuse(diff, pack, sources={"H1.assistant": "improver"}, defaults={}) is None
    out = apply_diff(pack, diff)
    assert "H1.assistant" not in out.values


# --- H1 DeltaOp validation, application, legacy migration, and rollback -------------------


def test_h1_delta_add_update_deprecate_and_aliases_refuse_and_apply():
    u1 = _item("r_u1", "回答先给结论", source="user")
    s1 = _item("r_s1", "举例紧扣主题", source="system")
    r1 = _item("r_rsi1", "旧的补充规则", source="rsi")
    pack = HarnessPack(2, {"H1.assistant": [u1, s1, r1]})

    deltas = [
        DeltaOp(op="add", scope="H1.assistant", text="复杂推导分步编号", reason="clear",
                evidence_ids=("signal:sig1",)).model_dump(mode="json"),
        {"op": "edit", "scope": "H1.assistant", "rule_id": "r_s1", "text": "举例优先结合当前页面",
         "reason": "better"},
        {"op": "delete", "scope": "H1.assistant", "rule_id": "r_rsi1", "reason": "obsolete"},
    ]
    diff = PackDiff((KeyOp("H1.assistant", deltas),))
    assert refuse(diff, pack, sources={}, defaults={}) is None

    applied = apply_diff(pack, diff)
    assert applied.version == 2
    items = parse_h1_value("H1.assistant", applied.values["H1.assistant"])
    by_id = {it.rule_id: it for it in items}
    assert by_id["r_u1"].source == "user" and by_id["r_u1"].text == "回答先给结论"
    assert by_id["r_s1"].text == "举例优先结合当前页面" and by_id["r_s1"].status == "active"
    assert by_id["r_rsi1"].status == "deprecated"
    added = [it for it in items if it.rule_id not in {"r_u1", "r_s1", "r_rsi1"}]
    assert len(added) == 1
    assert added[0].source == "rsi" and added[0].text == "复杂推导分步编号"
    assert added[0].evidence_ids == ("signal:sig1",)

    rendered = applied.guidance()["assistant"]
    assert "回答先给结论" in rendered
    assert "举例优先结合当前页面" in rendered
    assert "复杂推导分步编号" in rendered
    assert "旧的补充规则" not in rendered

    # Complexity accounts for added rule text
    assert complexity(pack, diff, {}) > 1.0


def test_h1_delta_rejects_user_rule_touch_and_malformed_or_mixed_payloads():
    u1 = _item("r_u1", "回答先给结论", source="user")
    r1 = _item("r_rsi1", "旧的补充规则", source="rsi")
    pack = HarnessPack(1, {"H1.assistant": [u1, r1]})

    bad_deltas = [
        [{"op": "update", "scope": "H1.assistant", "rule_id": "r_u1", "text": "篡改", "reason": "x"}],
        [{"op": "deprecate", "scope": "H1.assistant", "rule_id": "r_u1", "reason": "x"}],
        [{"op": "edit", "scope": "H1.assistant", "rule_id": "r_u1", "text": "篡改", "reason": "x"}],
        [{"op": "delete", "scope": "H1.assistant", "rule_id": "r_u1", "reason": "x"}],
        [{"op": "add", "scope": "H1.assistant", "text": "伪造", "reason": "x", "source": "user"}],
        [{"op": "add", "scope": "H1.write", "text": "错作用域", "reason": "x"}],
        [{"op": "add", "scope": "H1.assistant", "text": "   ", "reason": "x"}],
        [{"op": "add", "scope": "H1.assistant", "text": "回答先给结论", "reason": "duplicate active"}],
        [{"op": "update", "scope": "H1.assistant", "rule_id": "r_missing", "text": "x", "reason": "x"}],
        [{"op": "deprecate", "scope": "H1.assistant", "reason": "missing id"}],
        [{"op": "purge", "scope": "H1.assistant", "rule_id": "r_rsi1", "reason": "unknown op"}],
        [DeltaOp(op="add", scope="H1.assistant", text="混装", reason="x").model_dump(mode="json"), u1],
        [DeltaOp(op="add", scope="H1.assistant", text="混装", reason="x").model_dump(mode="json"), "bad"],
    ]
    for bad in bad_deltas:
        diff = PackDiff((KeyOp("H1.assistant", bad),))
        assert refuse(diff, pack, sources={}, defaults={}) is not None, bad
        with pytest.raises(HarnessInvalid):
            apply_diff(pack, diff)


def test_h1_delta_on_legacy_string_migrates_conservatively_and_protects_user_lines():
    legacy_pack = HarnessPack(1, {"H1.assistant": "- 回答先给结论\n- 少用术语"})

    # Unattributed legacy string: reset and bulk string overwrite are refused
    assert refuse(PackDiff((KeyOp("H1.assistant", None),)), legacy_pack, sources={}, defaults={}) is not None
    assert refuse(PackDiff((KeyOp("H1.assistant", "覆写"),)), legacy_pack, sources={}, defaults={}) is not None

    # Adding via DeltaOp preserves legacy lines as source="user" and appends RSI item
    add_delta = DeltaOp(op="add", scope="H1.assistant", text="分步说明", reason="clear")
    diff = PackDiff((KeyOp("H1.assistant", [add_delta.model_dump(mode="json")]),))
    assert refuse(diff, legacy_pack, sources={}, defaults={}) is None

    applied = apply_diff(legacy_pack, diff)
    items = parse_h1_value("H1.assistant", applied.values["H1.assistant"])
    assert len(items) == 3
    assert items[0].source == "user" and items[0].text == "回答先给结论"
    assert items[1].source == "user" and items[1].text == "少用术语"
    assert items[2].source == "rsi" and items[2].text == "分步说明"
    assert "回答先给结论" in applied.guidance()["assistant"]
    assert "分步说明" in applied.guidance()["assistant"]

    # Touching a migrated legacy line via DeltaOp is refused (conservative user ownership)
    edit_legacy = PackDiff((KeyOp("H1.assistant", [
        {"op": "update", "scope": "H1.assistant", "rule_id": "r_legacy_01", "text": "改掉", "reason": "x"}
    ]),))
    assert refuse(edit_legacy, legacy_pack, sources={}, defaults={}) is not None
    with pytest.raises(HarnessInvalid, match="source=user"):
        apply_diff(legacy_pack, edit_legacy)

    # When legacy text was explicitly attributed to improver, RSI may update or reset it
    assert refuse(edit_legacy, legacy_pack, sources={"H1.assistant": "improver"}, defaults={}) is None
    assert refuse(PackDiff((KeyOp("H1.assistant", None),)), legacy_pack,
                  sources={"H1.assistant": "improver"}, defaults={}) is None


def test_h1_delta_on_empty_pack_and_json_round_trip():
    delta = DeltaOp(op="add", scope="H1.assistant", text="先举一个小例子", reason="clear")
    diff = PackDiff((KeyOp("H1.assistant", [delta]),))
    assert refuse(diff, EMPTY, sources={}, defaults={}) is None

    # diff_to_json / diff_from_json handles Pydantic DeltaOp cleanly
    stored = diff_to_json(diff, {"H1.assistant": None})
    restored, before, spec_v = diff_from_json(stored)
    assert before == {"H1.assistant": None} and spec_v is None
    assert refuse(restored, EMPTY, sources={}, defaults={}) is None

    applied = apply_diff(EMPTY, restored)
    items = parse_h1_value("H1.assistant", applied.values["H1.assistant"])
    assert len(items) == 1 and items[0].source == "rsi" and items[0].text == "先举一个小例子"
    assert applied.guidance()["assistant"] == "- 先举一个小例子"


def test_rollback_diff_reverts_rsi_delta_while_preserving_later_user_edits():
    u1 = _item("r_u1", "回答先给结论", source="user")
    s1 = _item("r_s1", "旧系统规则", source="system")
    base = HarnessPack(1, {"H1.assistant": [u1, s1]})
    before = {"H1.assistant": base.values["H1.assistant"]}

    delta_diff = PackDiff((KeyOp("H1.assistant", [
        DeltaOp(op="update", scope="H1.assistant", rule_id="r_s1", text="RSI改过的系统规则",
                reason="improve").model_dump(mode="json"),
        DeltaOp(op="add", scope="H1.assistant", rule_id="r_rsi_add", text="RSI新增规则",
                reason="improve").model_dump(mode="json"),
    ]),))
    after_rsi = apply_diff(base, delta_diff)

    # User later adds r_u2 directly onto the structured list
    u2 = _item("r_u2", "用户后续新增的规则", source="user")
    after_user = HarnessPack(2, {"H1.assistant": [*after_rsi.values["H1.assistant"], u2]})

    # Selective rollback works with BOTH DeltaOp diff and materialized RuleItem diff
    for d in (delta_diff, resolve_diff(base, delta_diff)):
        rolled = rollback_diff(after_user, d, before)
        items = parse_h1_value("H1.assistant", rolled.values["H1.assistant"])
        by_id = {it.rule_id: it for it in items}
        assert set(by_id) == {"r_u1", "r_s1", "r_u2"}
        assert by_id["r_u1"].text == "回答先给结论" and by_id["r_u1"].source == "user"
        assert by_id["r_s1"].text == "旧系统规则" and by_id["r_s1"].source == "system"
        assert by_id["r_u2"].text == "用户后续新增的规则" and by_id["r_u2"].source == "user"

    # Rollback on legacy string: untouched restores string; with later user edit keeps both
    legacy_base = HarnessPack(1, {"H1.assistant": "- 回答先给结论"})
    legacy_delta = PackDiff((KeyOp("H1.assistant", [
        DeltaOp(op="add", scope="H1.assistant", text="分步说明", reason="clear").model_dump(mode="json")
    ]),))
    legacy_after = apply_diff(legacy_base, legacy_delta)
    rolled_clean = rollback_diff(legacy_after, legacy_delta, {"H1.assistant": "- 回答先给结论"})
    assert rolled_clean.values["H1.assistant"] == "- 回答先给结论"

    legacy_after_user = HarnessPack(2, {"H1.assistant": [*legacy_after.values["H1.assistant"], u2]})
    rolled_with_user = rollback_diff(legacy_after_user, legacy_delta, {"H1.assistant": "- 回答先给结论"})
    kept = parse_h1_value("H1.assistant", rolled_with_user.values["H1.assistant"])
    assert [it.text for it in kept] == ["回答先给结论", "用户后续新增的规则"]
    assert all(it.source == "user" for it in kept)


# --- End-to-end Improver + Round + Approval + Persistence + Undo (PostgreSQL) ------------------


def test_improver_propose_delta_and_reject_reset_and_omitted_value(pool):
    make_user(pool, "u1")
    u1 = _item("r_u1", "先讲公式再给例子", source="user")
    pack = HarnessPack(1, {"H1.assistant": [u1]})
    d = replace(
        deps(pool, Improver()),
        base_pack=pack,
        sources={},
        # User's existing rule text also appears in CaseWords.items; adding an unrelated
        # RSI DeltaOp must NOT trigger a false-positive leak on the untouched user rule.
        words=CaseWords(items=("先讲公式再给例子",)),
    )
    run = ImproverRun("u1", CASES, d)
    propose_tool = next(t for t in run.tools if t.spec.name == "propose")
    compose_tool = next(t for t in run.tools if t.spec.name == "compose")

    # Omitted value -> validation error via tool guard
    res_omitted = propose_tool.run(
        {"kind": "specific", "ops": [{"name": "H1.assistant"}], "rationale": "x",
         "citations": ["signal:sig1"]},
        None,  # type: ignore[arg-type]
    )
    assert res_omitted.error is not None

    # Explicit null -> refused because H1.assistant has source="user"
    res_null = propose_tool.run(
        {"kind": "specific", "ops": [{"name": "H1.assistant", "value": None}], "rationale": "恢复默认",
         "citations": ["signal:sig1"]},
        None,  # type: ignore[arg-type]
    )
    assert res_null.error is not None and "source=user" in res_null.content

    # DeltaOp touching user rule -> refused
    res_touch = propose_tool.run(
        {"kind": "specific",
         "ops": [{"name": "H1.assistant", "value": [
             {"op": "deprecate", "scope": "H1.assistant", "rule_id": "r_u1", "reason": "no"}
         ]}],
         "rationale": "删用户规则", "citations": ["signal:sig1"]},
        None,  # type: ignore[arg-type]
    )
    assert res_touch.error is not None and "source=user" in res_touch.content

    # Valid DeltaOp add -> accepted and materialized into validated RuleItem list
    res_ok = propose_tool.run(
        {"kind": "specific",
         "ops": [{"name": "H1.assistant", "value": [
             {"op": "add", "scope": "H1.assistant", "text": "复杂推导分步编号", "reason": "clear"}
         ]}],
         "rationale": "改善推导清晰度", "citations": ["signal:sig1"]},
        None,  # type: ignore[arg-type]
    )
    assert res_ok.error is None, res_ok.content
    cand = run.candidates["specific"]
    items = parse_h1_value("H1.assistant", cand.diff.ops[0].value)
    assert [it.text for it in items] == ["先讲公式再给例子", "复杂推导分步编号"]
    assert items[0].source == "user" and items[1].source == "rsi"

    # Compose picking "b" returns the materialized diff
    res_comp = compose_tool.run(
        {"decision": "b", "citations": ["signal:sig1"], "rationale": "步骤更清楚"},
        None,  # type: ignore[arg-type]
    )
    assert res_comp.error is None
    assert run.composition is not None and run.composition[1] == cand.diff


def test_h1_delta_end_to_end_propose_approve_persist_and_undo_in_postgres(pool):
    ap = FakeApprovals(ask=True)

    def scripted_improver(user_id, cases, *, deps):
        run = ImproverRun(user_id, cases, deps)
        propose_tool = next(t for t in run.tools if t.spec.name == "propose")
        compose_tool = next(t for t in run.tools if t.spec.name == "compose")
        r1 = propose_tool.run(
            {
                "kind": "specific",
                "ops": [{
                    "name": "H1.write",
                    "value": [{"op": "add", "scope": "H1.write", "text": "复杂推导分步编号",
                               "reason": "clear"}],
                }],
                "rationale": "复杂推导分步编号更易懂",
                "citations": ["signal:sig0"],
            },
            None,  # type: ignore[arg-type]
        )
        assert r1.error is None, r1.content
        r2 = compose_tool.run(
            {"decision": "b", "citations": ["signal:sig0"], "rationale": "复杂推导分步编号更易懂"},
            None,  # type: ignore[arg-type]
        )
        assert r2.error is None, r2.content
        return run.result(f"harness:{deps.round_id}:improver", "finished", ())

    env = Env(pool, improver=scripted_improver, approvals=ap)
    # Seed H1.write with a user-authored structured item (key source="improver" simulates mixed history)
    u_write = _item("r_u1", "回答先给结论", scope="H1.write", source="user")
    with pool.connection() as conn:
        pack_store.set_value(conn, U, "H1.write", [u_write], source="improver", why="seed", now=NOW)

    # 1. Round proposes and asks approval
    rnd = env.run()
    assert rnd.status == "asked" and rnd.change_id is not None
    # Not yet persisted before approval
    assert len(env.pack().values["H1.write"]) == 1

    # 2. User approves -> persisted to Postgres with both user rule and new RSI rule
    approve_change(U, rnd.change_id, env.deps, now=NOW, on_accept=lambda: None)
    persisted = parse_h1_value("H1.write", env.pack().values["H1.write"])
    assert [it.text for it in persisted] == ["回答先给结论", "复杂推导分步编号"]
    assert persisted[0].source == "user" and persisted[1].source == "rsi"

    # 3. Clean undo restores original user rule without deleting it
    with pool.connection() as conn:
        undo_change(conn, U, rnd.change_id, registry=env.registry, now=NOW)
    after_undo = parse_h1_value("H1.write", env.pack().values["H1.write"])
    assert [it.text for it in after_undo] == ["回答先给结论"]
    assert after_undo[0].source == "user"


def test_h1_undo_refuses_to_wipe_later_user_edit_in_postgres(pool):
    ap = FakeApprovals(ask=False)
    u_write = _item("r_u1", "回答先给结论", scope="H1.write", source="user")
    base = HarnessPack(1, {"H1.write": [u_write]})
    delta = PackDiff((KeyOp("H1.write", [
        DeltaOp(op="add", scope="H1.write", text="分步编号", reason="clear").model_dump(mode="json")
    ]),))
    resolved = resolve_diff(base, delta)

    env = Env(pool, improver=FakeImprover(resolved), approvals=ap)
    with pool.connection() as conn:
        pack_store.set_value(conn, U, "H1.write", [u_write], source="improver", why="seed", now=NOW)

    rnd = env.run()
    assert rnd.status == "applied" and rnd.change_id is not None

    # User later appends r_u2 directly to H1.write
    u2 = _item("r_u2", "保留关键公式推导", scope="H1.write", source="user")
    cur_list = list(env.pack().values["H1.write"])
    with pool.connection() as conn:
        pack_store.set_value(conn, U, "H1.write", [*cur_list, u2], source="user", why="edit", now=NOW)

    # Selective undo_change reverts ONLY RSI's rule in Postgres while preserving both r_u1 and r_u2
    with pool.connection() as conn:
        undo_change(conn, U, rnd.change_id, registry=env.registry, now=NOW)
    kept = parse_h1_value("H1.write", env.pack().values["H1.write"])
    assert [it.text for it in kept] == ["回答先给结论", "保留关键公式推导"]
    assert all(it.source == "user" for it in kept)

    # Pure helper rollback_diff matches the same selective rollback semantics
    after_user_edit = HarnessPack(1, {"H1.write": [*cur_list, u2]})
    rolled = rollback_diff(after_user_edit, resolved, {"H1.write": [u_write]})
    kept_pure = parse_h1_value("H1.write", rolled.values["H1.write"])
    assert [it.text for it in kept_pure] == ["回答先给结论", "保留关键公式推导"]
    assert all(it.source == "user" for it in kept_pure)


def test_a_whole_list_without_sources_keeps_who_wrote_each_rule():
    """The model says what changes; whose rule it is comes from the record (a list without `source` was
    refused as forging the learner's)."""
    u1, r1 = _item("r_u1", "回答先给结论", source="user"), _item("r_rsi1", "分步编号", source="rsi")
    pack = HarnessPack(1, {"H1.assistant": [u1, r1]})
    diff = PackDiff((KeyOp("H1.assistant", [
        {"rule_id": "r_u1", "text": "回答先给结论"},
        {"rule_id": "r_rsi1", "text": "分步编号", "status": "deprecate"},
        {"rule_id": "r_new", "text": "少用英文"}]),))
    assert refuse(diff, pack, sources={}, defaults={}) is None
    got = {i["rule_id"]: (i["source"], i["status"]) for i in apply_diff(pack, diff).values["H1.assistant"]}
    assert got == {"r_u1": ("user", "active"), "r_rsi1": ("rsi", "deprecated"), "r_new": ("rsi", "active")}
    # his own rule still cannot be changed this way
    bad = PackDiff((KeyOp("H1.assistant", [{"rule_id": "r_u1", "text": "先举例"}]),))
    assert refuse(bad, pack, sources={}, defaults={}) is not None


def test_a_rule_change_missing_a_field_says_which():
    pack = HarnessPack(1, {"H1.assistant": [_item("r_rsi1", "分步编号", source="rsi")]})
    with pytest.raises(HarnessInvalid, match="缺少 reason") as e:
        apply_diff(pack, PackDiff((KeyOp("H1.assistant", [{"op": "update", "rule_id": "r_rsi1", "text": "先总后分"}]),)))
    assert "pydantic" not in str(e.value)
