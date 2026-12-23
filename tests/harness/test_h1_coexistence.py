"""Regression tests for Card A7:
- F-13: `harness.diff.refuse` delegates `H1.*` keys to `_resolve_h1_op(..., strict_legacy=True)`
  before the coarse `sources.get(op.name) == "user"` refusal, allowing atomic RSI `DeltaOp`
  additions while still blocking full overwrite/reset/user-rule mutation and keeping coarse
  user refusal for non-H1 keys.
- F-14: Out-of-order undo of two independent sequential RSI structured H1 changes in real
  PostgreSQL while preserving user rules and still catching same-rule conflicts."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from evowiki.contracts.h1_rules import DeltaOp, RuleItem, parse_h1_value
from evowiki.contracts.harness_pack import EMPTY, HarnessPack
from evowiki.harness.change_source import HarnessChanges
from evowiki.harness.diff import (
    KeyOp,
    PackDiff,
    apply_diff,
    diff_to_json,
    refuse,
    resolve_diff,
)
from evowiki.schema import Lang
from evowiki.store import harness as hstore
from evowiki.store import harness_rsi as hr
from evowiki.store.users import UserRow, create_user

T0 = datetime(2026, 12, 21, 10, 0, tzinfo=UTC)


def _item(
    rule_id: str,
    text: str,
    *,
    scope: str = "H1.assistant",
    source: str = "rsi",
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


# ---- H1 DeltaOp allowed on user-edited H1 keys, coarse refusal kept for non-H1 ----


def test_f13_refuse_allows_h1_delta_add_on_user_edited_legacy_string_and_blocks_unsafe_ops():
    pack = HarnessPack(1, {"H1.assistant": "- 回答先给结论\n- 少用术语"})
    sources = {"H1.assistant": "user"}

    add_delta = PackDiff((KeyOp("H1.assistant", [
        DeltaOp(op="add", scope="H1.assistant", text="复杂推导分步编号", reason="clarity").model_dump(mode="json"),
    ]),))
    assert refuse(add_delta, pack, sources=sources, defaults={}) is None

    # Materialized form produced by resolve_diff must also pass refuse at apply/approval time
    resolved = resolve_diff(pack, add_delta, sources=sources)
    assert refuse(resolved, pack, sources=sources, defaults={}) is None

    applied = apply_diff(pack, add_delta, sources=sources)
    items = parse_h1_value("H1.assistant", applied.values["H1.assistant"])
    assert [(it.rule_id, it.source, it.text) for it in items] == [
        ("r_legacy_01", "user", "回答先给结论"),
        ("r_legacy_02", "user", "少用术语"),
        ("r_h1_assistant_03", "rsi", "复杂推导分步编号"),
    ]

    # Full overwrite, reset, and mutating/deprecating migrated user lines remain refused
    assert refuse(PackDiff((KeyOp("H1.assistant", "整段文本覆写"),)), pack, sources=sources, defaults={}) is not None
    assert refuse(PackDiff((KeyOp("H1.assistant", None),)), pack, sources=sources, defaults={}) is not None
    for bad_op in (
        {"op": "update", "scope": "H1.assistant", "rule_id": "r_legacy_01", "text": "篡改", "reason": "x"},
        {"op": "deprecate", "scope": "H1.assistant", "rule_id": "r_legacy_02", "reason": "x"},
    ):
        assert refuse(PackDiff((KeyOp("H1.assistant", [bad_op]),)), pack, sources=sources, defaults={}) is not None


def test_f13_refuse_allows_h1_delta_add_on_user_source_structured_list_and_keeps_non_h1_refusal():
    u1 = _item("r_u1", "回答先给结论", source="user")
    pack = HarnessPack(2, {"H1.assistant": [u1], "H4.deep.max_tool_calls": 60})
    sources = {"H1.assistant": "user", "H4.deep.max_tool_calls": "user"}

    add_delta = PackDiff((KeyOp("H1.assistant", [
        DeltaOp(op="add", scope="H1.assistant", text="给出反例", reason="clarity").model_dump(mode="json"),
    ]),))
    assert refuse(add_delta, pack, sources=sources, defaults={}) is None

    # Mutating/deprecating user rule, string overwrite, or reset remain refused
    assert refuse(PackDiff((KeyOp("H1.assistant", None),)), pack, sources=sources, defaults={}) is not None
    assert refuse(PackDiff((KeyOp("H1.assistant", "整段覆写"),)), pack, sources=sources, defaults={}) is not None
    assert refuse(PackDiff((KeyOp("H1.assistant", [
        {"op": "update", "scope": "H1.assistant", "rule_id": "r_u1", "text": "改掉", "reason": "x"},
    ]),)), pack, sources=sources, defaults={}) is not None

    # Non-H1 key still hits the coarse user refusal
    non_h1 = refuse(PackDiff((KeyOp("H4.deep.max_tool_calls", 80),)), pack, sources=sources, defaults={})
    assert non_h1 is not None and "由你设置" in non_h1

    # Empty pack with user source still refuses whole-string overwrite / reset
    assert refuse(PackDiff((KeyOp("H1.write", "x"),)), EMPTY, {"H1.write": "user"}, defaults={}) is not None
    assert refuse(PackDiff((KeyOp("H1.write", None),)), EMPTY, {"H1.write": "user"}, defaults={}) is not None


# ---- Out-of-order undo of sequential RSI structured H1 changes in real Postgres ----


@pytest.fixture
def pg_env(pool):
    with pool.connection() as conn:
        create_user(conn, UserRow(user_id="u1", background="none", condition="S2", lang=Lang.ZH,
                                  created_at=T0))
        rid = hr.start_round(conn, "u1", finding=None, now=T0)
    return pool, rid


def _apply_h1_delta(conn, rid: str, scope: str, deltas: list[dict], minutes: int, *, why: str = "improve") -> str:
    now = T0 + timedelta(minutes=minutes)
    pack = hstore.load_pack(conn, "u1")
    sources = hstore.source_of(conn, "u1")
    before = {scope: pack.values.get(scope)}
    raw = PackDiff((KeyOp(scope, deltas),))
    resolved = resolve_diff(pack, raw, sources=sources)
    op = resolved.ops[0]
    ver = hstore.set_value(conn, "u1", op.name, op.value, source="improver", why=why, now=now)
    return hr.record_change(conn, "u1", rid, diff_to_json(resolved, before), "applied",
                            version=ver, reason=why, now=now)


def test_f14_out_of_order_undo_of_two_sequential_rsi_h1_changes_with_user_rule(pg_env):
    pool, rid = pg_env
    u1 = _item("r_u1", "回答先给结论", source="user")
    with pool.connection() as conn:
        hstore.set_value(conn, "u1", "H1.assistant", [u1], source="user", why="seed", now=T0)
        c1 = _apply_h1_delta(conn, rid, "H1.assistant", [
            DeltaOp(op="add", scope="H1.assistant", rule_id="r_rsi_1", text="规则一：先举例子",
                    reason="r1").model_dump(mode="json"),
        ], minutes=1, why="add r1")
        c2 = _apply_h1_delta(conn, rid, "H1.assistant", [
            DeltaOp(op="add", scope="H1.assistant", rule_id="r_rsi_2", text="规则二：分步编号",
                    reason="r2").model_dump(mode="json"),
        ], minutes=2, why="add r2")

    src = HarnessChanges(pool)
    listed = {r.patch_id: r for r in src.list("u1")}
    assert listed["h_" + c1].can_undo is True
    assert listed["h_" + c2].can_undo is True

    # Undo #1 (earlier) FIRST
    out1 = src.undo("u1", "h_" + c1, now=T0 + timedelta(minutes=5))
    assert out1.status == "rolled_back"
    with pool.connection() as conn:
        after_1 = parse_h1_value("H1.assistant", hstore.load_pack(conn, "u1").values["H1.assistant"])
    assert [(it.rule_id, it.source, it.text) for it in after_1] == [
        ("r_u1", "user", "回答先给结论"),
        ("r_rsi_2", "rsi", "规则二：分步编号"),
    ]

    # #2 must STILL be undoable (not blocked by missing r_rsi_1!)
    listed2 = {r.patch_id: r for r in src.list("u1")}
    assert listed2["h_" + c2].can_undo is True

    out2 = src.undo("u1", "h_" + c2, now=T0 + timedelta(minutes=6))
    assert out2.status == "rolled_back"
    with pool.connection() as conn:
        after_2 = parse_h1_value("H1.assistant", hstore.load_pack(conn, "u1").values["H1.assistant"])
    assert [(it.rule_id, it.source, it.text) for it in after_2] == [
        ("r_u1", "user", "回答先给结论"),
    ]


def test_f14_out_of_order_undo_from_empty_pack_restores_unset_default(pg_env):
    pool, rid = pg_env
    with pool.connection() as conn:
        c1 = _apply_h1_delta(conn, rid, "H1.assistant", [
            DeltaOp(op="add", scope="H1.assistant", rule_id="r_rsi_1", text="规则一",
                    reason="r1").model_dump(mode="json"),
        ], minutes=1)
        c2 = _apply_h1_delta(conn, rid, "H1.assistant", [
            DeltaOp(op="add", scope="H1.assistant", rule_id="r_rsi_2", text="规则二",
                    reason="r2").model_dump(mode="json"),
        ], minutes=2)

    src = HarnessChanges(pool)
    src.undo("u1", "h_" + c1, now=T0 + timedelta(minutes=5))
    with pool.connection() as conn:
        after_1 = parse_h1_value("H1.assistant", hstore.load_pack(conn, "u1").values["H1.assistant"])
    assert [(it.rule_id, it.source, it.text) for it in after_1] == [("r_rsi_2", "rsi", "规则二")]

    src.undo("u1", "h_" + c2, now=T0 + timedelta(minutes=6))
    with pool.connection() as conn:
        pack = hstore.load_pack(conn, "u1")
    assert "H1.assistant" not in pack.values


def test_f14_conflict_when_same_rule_edited_by_user_or_newer_rsi_blocks_undo(pg_env):
    pool, rid = pg_env
    with pool.connection() as conn:
        c1 = _apply_h1_delta(conn, rid, "H1.assistant", [
            DeltaOp(op="add", scope="H1.assistant", rule_id="r_rsi_1", text="RSI初版规则",
                    reason="r1").model_dump(mode="json"),
        ], minutes=1)
        c2 = _apply_h1_delta(conn, rid, "H1.assistant", [
            DeltaOp(op="update", scope="H1.assistant", rule_id="r_rsi_1", text="RSI二版规则",
                    reason="r2").model_dump(mode="json"),
        ], minutes=2)

    src = HarnessChanges(pool)
    # #2 modified the SAME rule_id as #1 -> #1 cannot be undone before #2
    listed = {r.patch_id: r for r in src.list("u1")}
    assert listed["h_" + c1].can_undo is False
    assert listed["h_" + c2].can_undo is True
    with pytest.raises(ValueError, match="又被改过"):
        src.undo("u1", "h_" + c1, now=T0 + timedelta(minutes=4))

    # Undoing #2 first restores r_rsi_1 to v1, then #1 can be undone
    src.undo("u1", "h_" + c2, now=T0 + timedelta(minutes=5))
    assert {r.patch_id: r for r in src.list("u1")}["h_" + c1].can_undo is True

    # Now simulate user editing r_rsi_1 directly -> #1 undo MUST be blocked
    edited = [_item("r_rsi_1", "用户手改了这条规则", source="user")]
    with pool.connection() as conn:
        hstore.set_value(conn, "u1", "H1.assistant", edited, source="user", why="manual",
                         now=T0 + timedelta(minutes=6))
    assert {r.patch_id: r for r in src.list("u1")}["h_" + c1].can_undo is False
    with pytest.raises(ValueError, match="又被改过"):
        src.undo("u1", "h_" + c1, now=T0 + timedelta(minutes=7))
