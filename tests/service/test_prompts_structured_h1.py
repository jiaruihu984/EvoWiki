"""Regression tests for Card A7 / F-04: structured H1 RuleItem coexistence with Prompt Settings
(`/wiki/prompts/{step}` no-op save, edited save, delete, and undo via `PromptOverrideExecutor`)
in real PostgreSQL."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from evowiki.actions.ledger import ActionLedger
from evowiki.bot import prompts
from evowiki.bot.change_source import LedgerChangeSource
from evowiki.bot.executors import PromptOverrideExecutor
from evowiki.contracts.h1_rules import RuleItem, render_h1
from evowiki.service.app import create_app
from evowiki.store import harness as hstore
from evowiki.store.db import fetch_all
from evowiki.wikiapp.wiki_schemas import PromptStepOut
from tests.service.conftest import H, signup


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


@pytest.fixture
def client(services) -> TestClient:
    ledger = ActionLedger(services.pool, services.clock, services.new_id, {})
    ledger.register(prompts.KIND, PromptOverrideExecutor(services.clock))
    services.actions = ledger
    services.change_sources = (LedgerChangeSource(ledger),)
    c = TestClient(create_app(services), base_url="http://127.0.0.1")
    signup(c, "u1")
    return c


def _prompt_rows(services) -> list[dict]:
    with services.pool.connection() as conn:
        return fetch_all(
            conn,
            "select * from agent_action where kind = 'prompt_override' order by created_at, action_id",
        )


def test_f04_noop_save_preserves_structured_h1_rules_and_writes_no_ledger_row(client, services):
    structured = [
        _item("r_u1", "回答先给结论", source="user"),
        _item("r_rsi_02", "复杂推导分步编号", source="rsi", evidence_ids=("sig:1",)),
    ]
    with services.pool.connection() as conn:
        hstore.set_value(conn, "u1", "H1.assistant", structured, source="improver", why="rsi",
                         now=services.clock())

    rendered = render_h1([RuleItem.model_validate(it) for it in structured])
    listed = {p["step"]: PromptStepOut.model_validate(p)
              for p in client.get("/wiki/prompts", headers=H("u1")).json()}
    assert listed["assistant"].edited and listed["assistant"].text == rendered

    # No-op save (exact rendered text and with surrounding whitespace)
    for payload in (rendered, f"  {rendered}\n"):
        r = client.put("/wiki/prompts/assistant", headers=H("u1"), json={"text": payload})
        assert r.status_code == 200, r.text
        out = PromptStepOut.model_validate(r.json())
        assert out.edited and out.text == rendered

    assert _prompt_rows(services) == []
    with services.pool.connection() as conn:
        assert hstore.load_pack(conn, "u1").values["H1.assistant"] == structured
        assert hstore.source_of(conn, "u1")["H1.assistant"] == "improver"


def test_f04_edit_and_undo_restores_exact_structured_h1_rules_and_source(client, services):
    t0 = services.clock()
    structured = [
        _item("r_u1", "回答先给结论", source="user"),
        _item("r_rsi_02", "复杂推导分步编号", source="rsi", evidence_ids=("sig:42",)),
    ]
    with services.pool.connection() as conn:
        hstore.set_value(conn, "u1", "H1.assistant", structured, source="improver", why="rsi", now=t0)

    services.clock.advance(minutes=5)
    edited_text = "先给一个能算出结果的小例子，再讲定义。"
    r = client.put("/wiki/prompts/assistant", headers=H("u1"), json={"text": edited_text})
    assert r.status_code == 200, r.text
    assert PromptStepOut.model_validate(r.json()).text == edited_text

    rows = _prompt_rows(services)
    assert len(rows) == 1
    action_id = rows[0]["action_id"]
    with services.pool.connection() as conn:
        assert hstore.load_pack(conn, "u1").values["H1.assistant"] == edited_text
        assert hstore.source_of(conn, "u1")["H1.assistant"] == "user"

    services.clock.advance(minutes=5)
    undo = client.post(f"/wiki/rsi/patches/{action_id}/undo", headers=H("u1"))
    assert undo.status_code == 200, undo.text
    assert undo.json()["status"] == "rolled_back"

    with services.pool.connection() as conn:
        restored = hstore.load_pack(conn, "u1").values["H1.assistant"]
        assert restored == structured
        assert [it["rule_id"] for it in restored] == ["r_u1", "r_rsi_02"]
        assert [it["source"] for it in restored] == ["user", "rsi"]
        assert [it["text"] for it in restored] == ["回答先给结论", "复杂推导分步编号"]
        assert hstore.source_of(conn, "u1")["H1.assistant"] == "improver"


def test_f04_delete_and_undo_restores_structured_h1_rules_and_source(client, services):
    structured = [_item("r_rsi_01", "先举一个小例子", source="rsi", evidence_ids=("sig:9",))]
    with services.pool.connection() as conn:
        hstore.set_value(conn, "u1", "H1.assistant", structured, source="improver", why="rsi",
                         now=services.clock())

    services.clock.advance(minutes=2)
    deleted = client.delete("/wiki/prompts/assistant", headers=H("u1"))
    assert deleted.status_code == 200, deleted.text
    assert not PromptStepOut.model_validate(deleted.json()).edited

    action_id = _prompt_rows(services)[-1]["action_id"]
    services.clock.advance(minutes=2)
    undo = client.post(f"/wiki/rsi/patches/{action_id}/undo", headers=H("u1"))
    assert undo.status_code == 200, undo.text

    with services.pool.connection() as conn:
        assert hstore.load_pack(conn, "u1").values["H1.assistant"] == structured
        assert hstore.source_of(conn, "u1")["H1.assistant"] == "improver"


def test_f04_legacy_plain_string_read_noop_edit_and_undo_still_work(client, services):
    legacy = "改进器写的旧版字符串规则。"
    with services.pool.connection() as conn:
        hstore.set_value(conn, "u1", "H1.assistant", legacy, source="improver", why="rsi",
                         now=services.clock())

    # No-op save keeps legacy string intact without writing a ledger row
    noop = client.put("/wiki/prompts/assistant", headers=H("u1"), json={"text": legacy})
    assert noop.status_code == 200 and noop.json()["text"] == legacy
    assert _prompt_rows(services) == []

    # Edit and undo restores exact legacy string and improver source
    services.clock.advance(minutes=2)
    edit = client.put("/wiki/prompts/assistant", headers=H("u1"), json={"text": "用户改过的版本。"})
    assert edit.status_code == 200
    action_id = _prompt_rows(services)[-1]["action_id"]

    services.clock.advance(minutes=2)
    undo = client.post(f"/wiki/rsi/patches/{action_id}/undo", headers=H("u1"))
    assert undo.status_code == 200, undo.text
    with services.pool.connection() as conn:
        assert hstore.load_pack(conn, "u1").values["H1.assistant"] == legacy
        assert hstore.source_of(conn, "u1")["H1.assistant"] == "improver"


def test_f04_malformed_structured_list_in_ledger_refuses_with_409(client, services):
    with services.pool.connection() as conn, conn.transaction():
        services.actions.record_in(
            conn, "u1", kind=prompts.KIND, scope=prompts.SCOPE, source=prompts.SOURCE,
            summary="broken", content={"step": "assistant", "before": [{"bad": 1}], "after": "x"},
            key="prompt:bad_list",
        )
    action_id = _prompt_rows(services)[-1]["action_id"]
    r = client.post(f"/wiki/rsi/patches/{action_id}/undo", headers=H("u1"))
    assert r.status_code == 409
    assert r.json()["detail"] == "该修改记录不完整，无法撤销"


def test_a7_end_to_end_user_prompt_and_two_rsi_deltas_coexist_and_undo_cleanly(client, services):
    """Full A7 lifecycle in real Postgres: user saves legacy prompt via HTTP PUT -> F-13 allows
    two sequential RSI DeltaOp additions -> user edits & undoes via Prompt Settings ->
    user undoes RSI #1 then RSI #2 out-of-order -> user rule preserved intact."""
    from evowiki.contracts.h1_rules import DeltaOp, parse_h1_value
    from evowiki.harness.change_source import HarnessChanges
    from evowiki.harness.diff import KeyOp, PackDiff, diff_to_json, refuse, resolve_diff
    from evowiki.store import harness_rsi as hr

    # 1. User saves plain-text prompt via PUT /wiki/prompts/assistant
    r = client.put("/wiki/prompts/assistant", headers=H("u1"), json={"text": "回答先给结论"})
    assert r.status_code == 200, r.text

    with services.pool.connection() as conn:
        rid = hr.start_round(conn, "u1", finding=None, now=services.clock())

    def apply_rsi(rule_id: str, text: str) -> str:
        services.clock.advance(minutes=1)
        now = services.clock()
        with services.pool.connection() as conn:
            pack = hstore.load_pack(conn, "u1")
            sources = hstore.source_of(conn, "u1")
            raw = PackDiff((KeyOp("H1.assistant", [
                DeltaOp(op="add", scope="H1.assistant", rule_id=rule_id, text=text,
                        reason="rsi").model_dump(mode="json"),
            ]),))
            assert refuse(raw, pack, sources=sources, defaults={}) is None
            resolved = resolve_diff(pack, raw, sources=sources)
            assert refuse(resolved, pack, sources=sources, defaults={}) is None
            before = {"H1.assistant": pack.values.get("H1.assistant")}
            ver = hstore.set_value(conn, "u1", "H1.assistant", resolved.ops[0].value,
                                   source="improver", why="rsi", now=now)
            return hr.record_change(conn, "u1", rid, diff_to_json(resolved, before), "applied",
                                    version=ver, reason="rsi", now=now)

    # 2. Two sequential RSI additions on top of user-edited H1.assistant
    c1 = apply_rsi("r_rsi_1", "复杂推导分步编号")
    c2 = apply_rsi("r_rsi_2", "举例紧扣当前页")

    with services.pool.connection() as conn:
        expected_after_rsi = hstore.load_pack(conn, "u1").values["H1.assistant"]

    # 3. User edits via PUT /wiki/prompts/assistant, then undoes that prompt_override
    services.clock.advance(minutes=2)
    edit = client.put("/wiki/prompts/assistant", headers=H("u1"), json={"text": "临时改一下"})
    assert edit.status_code == 200
    edit_action_id = _prompt_rows(services)[-1]["action_id"]

    services.clock.advance(minutes=2)
    undo_edit = client.post(f"/wiki/rsi/patches/{edit_action_id}/undo", headers=H("u1"))
    assert undo_edit.status_code == 200, undo_edit.text
    with services.pool.connection() as conn:
        assert hstore.load_pack(conn, "u1").values["H1.assistant"] == expected_after_rsi
        assert hstore.source_of(conn, "u1")["H1.assistant"] == "improver"

    # 4. Out-of-order undo of RSI #1 then RSI #2 preserves the user's migrated rule intact
    hc = HarnessChanges(services.pool)
    services.clock.advance(minutes=2)
    hc.undo("u1", "h_" + c1, now=services.clock())
    services.clock.advance(minutes=2)
    hc.undo("u1", "h_" + c2, now=services.clock())

    with services.pool.connection() as conn:
        final_items = parse_h1_value("H1.assistant", hstore.load_pack(conn, "u1").values["H1.assistant"])
    assert [(it.rule_id, it.source, it.text) for it in final_items] == [
        ("r_legacy_01", "user", "回答先给结论"),
    ]
