"""Decision mutations require current user evidence and preserve scope and atomicity."""

from datetime import timedelta

import pytest
from pydantic import ValidationError

from evowiki.conversation.session import SessionInfo, fold
from evowiki.memory.consolidate import Candidates, consolidate
from evowiki.memory.lander import NullPreferenceLander, NullRuleGuard
from evowiki.memory.store import Item, StatusChange, Suppression
from tests.memory.test_consolidate import T, World, _gateway, _old_decision, cand, ev


def session(w, sid, words, *, page="p1", message_page="legacy"):
    w.sessions.create(SessionInfo(session_id=sid, user_id="u1", page_id=page,
                                  note_concept_id=None, created_at=T))
    payload = {"message_id": "user", "text": words, "selection": None}
    if message_page != "legacy":
        payload["page_id"] = message_page
    w.sessions.append(sid, f"{sid}-u", "user", payload, T)
    w.sessions.append(sid, f"{sid}-a", "assistant", {"message_id": "answer", "text": "好。", "sources": []}, T)


def run(w, sid, reply):
    state = fold(w.sessions.info(sid), w.sessions.entries(sid))
    return consolidate(state, sessions=w.sessions, store=w.mem, gateway=_gateway(w.tmp_path, reply),
                       account=None, lander=NullPreferenceLander(), guard=NullRuleGuard(),
                       first=0, through=1, now=T + timedelta(hours=1),
                       new_id=lambda prefix: f"{prefix}{next(w.ids)}")


def test_withdraw_requires_evidence_not_bare_model_selected_ids():
    with pytest.raises(ValidationError):
        Candidates.model_validate({"withdrawn": ["old"]})


def test_forgotten_episode_cannot_trigger_a_withdrawal_or_a_paid_consolidation(tmp_path, monkeypatch):
    w = World(tmp_path)
    _old_decision(w, "old", scope_type="page", scope_id="p1")
    session(w, "forgotten", "撤回上一条。")
    monkeypatch.setattr(w.mem, "suppressions", lambda uid: [Suppression("gone", "episode", frozenset({"user"}))])
    result = run(w, "forgotten", {"items": []})
    assert w.mem.get_item("u1", "old").status == "active"
    assert result.committed and result.call is None
    assert not run(w, "forgotten", {"items": []}).committed


def test_withdraw_drops_a_negative_replacement_but_keeps_unrelated_decision(tmp_path):
    w = World(tmp_path)
    _old_decision(w, "scope", scope_type="page", scope_id="p1")
    _old_decision(w, "unrelated", scope_type="page", scope_id="p1")
    for item_id, content in (("scope", "只学直觉，不学证明"), ("unrelated", "术语用蓝色标注")):
        item = w.mem.get_item("u1", item_id)
        w.mem.delete_item("u1", item_id)
        w.mem.put_item(item.model_copy(update={"content": content}))
    words = "取消只学直觉、不学证明的范围约定，现在不限定范围。"
    session(w, "withdraw", words)
    result = run(w, "withdraw", {"items": [cand("decision", "这一页没有范围限定", ev("user", quote=words),
                                                scope_type="page", supersedes="scope")],
                                "withdrawn": [{"item_id": "scope", "evidence": [ev("user", quote=words)]}]})
    assert result.committed and not result.items_written
    assert [why for _, why in result.dropped] == ["withdrawn_without_replacement"]
    assert w.mem.get_item("u1", "scope").status == "superseded"
    assert w.mem.get_item("u1", "scope").superseded_by is None
    assert w.mem.get_item("u1", "unrelated").status == "active"


@pytest.mark.parametrize("evidence", [[ev("answer", "assistant")], [ev("user", quote="捏造的话")]])
def test_withdraw_refuses_assistant_or_fabricated_evidence(tmp_path, evidence):
    w = World(tmp_path)
    _old_decision(w, "old", scope_type="page", scope_id="p1")
    session(w, "withdraw", "我们继续看例子。")
    result = run(w, "withdraw", {"withdrawn": [{"item_id": "old", "evidence": evidence}]})
    assert result.committed and w.mem.get_item("u1", "old").status == "active"


def test_withdrawal_receipt_keeps_only_verified_evidence_once(tmp_path):
    w = World(tmp_path)
    _old_decision(w, "old", scope_type="page", scope_id="p1")
    words = "撤回上一条。"
    session(w, "withdraw", words)
    valid = {"item_id": "old", "evidence": [ev("user", quote=words)]}
    invented = {"item_id": "old", "evidence": [ev("user", quote="这不是用户原话")]}
    result = run(w, "withdraw", {"withdrawn": [valid, invented, valid]})
    assert result.committed
    rows = w.sessions.entries("withdraw")[-1].payload["withdrawn"]
    assert [[e["quote"] for e in row["evidence"]] for row in rows] == [[words]]


@pytest.mark.parametrize("message_page", [None, "p2"])
def test_message_page_overrides_session_page_for_set_and_withdraw(tmp_path, message_page):
    w = World(tmp_path)
    _old_decision(w, "old", scope_type="page", scope_id="p1")
    words = "取消之前的范围约定。"
    session(w, "moved", words, message_page=message_page)
    result = run(w, "moved", {"withdrawn": [{"item_id": "old", "evidence": [ev("user", quote=words)]}],
                             "items": [cand("decision", "本页只讲例子", ev("user", quote=words), scope_type="page", scope_id="p1")]})
    assert result.committed and not result.items_written
    assert w.mem.get_item("u1", "old").status == "active"


def test_new_page_scope_and_origin_follow_the_authorizing_user_message(tmp_path):
    w = World(tmp_path)
    words = "我们定下来：这一页讲方差只学直觉，不学证明。这是本页之后的学习取舍。"
    session(w, "moved", words, message_page="p2")
    candidate = cand("decision", words, ev("user", quote=words), scope_type="page")
    result = run(w, "moved", [candidate])
    [item] = result.items_written
    assert (item.scope_type, item.scope_id, item.page_id) == ("page", "p2", "p2")


def test_old_page_user_quote_and_current_assistant_cannot_authorize_a_new_decision(tmp_path):
    w = World(tmp_path)
    session(w, "old", "本页只讲例子。", page="p2")
    session(w, "current", "知道了。")
    result = run(w, "current", [cand("decision", "本页只讲例子", ev("user", quote="本页只讲例子。", sid="old"),
                                    ev("answer", "assistant"), scope_type="page", scope_id="p2")])
    assert not result.items_written
    assert [why for _, why in result.dropped] == ["no_current_user_evidence"]


def test_explicit_all_page_preference_still_uses_preference_flow(tmp_path):
    w = World(tmp_path)
    words = "今后每一页都先给例子"
    session(w, "global", words + "，例如这一页先画图。")
    result = run(w, "global", [cand("preference", words, ev("user", quote=words))])
    assert not result.items_written
    assert result.pending and result.pending[0]["candidate"]["kind"] == "preference"


def test_cancel_then_replace_is_a_real_new_decision(tmp_path):
    w = World(tmp_path)
    _old_decision(w, "old", scope_type="page", scope_id="p1")
    words = "取消之前的范围约定，改为先学数字例子，再学证明。"
    session(w, "replace", words)
    result = run(w, "replace", [cand("decision", "先学数字例子，再学证明", ev("user", quote=words),
                                      scope_type="page", supersedes="old")])
    assert result.committed and len(result.items_written) == 1
    assert w.mem.get_item("u1", "old").superseded_by == result.items_written[0].item_id


def test_cross_session_replace_losing_a_status_race_writes_nothing(tmp_path):
    w = World(tmp_path)
    _old_decision(w, "old", scope_type="page", scope_id="p1")
    words = "改成只学数字例子。"
    session(w, "replace", words)

    def response(request):
        w.mem.set_item_status("old", "superseded", at=T, by="other-session", superseded_by="winner")
        return [cand("decision", words, ev("user", quote=words), scope_type="page", supersedes="old")]

    result = run(w, "replace", response)
    assert not result.committed and not result.items_written
    assert len(w.mem.items("u1")) == 1
    assert not any(e.type == "consolidation" for e in w.sessions.entries("replace"))


def test_unrelated_status_change_does_not_abort_a_valid_replacement(tmp_path):
    w = World(tmp_path)
    _old_decision(w, "old", scope_type="page", scope_id="p1")
    _old_decision(w, "unrelated", scope_type="page", scope_id="p2")
    words = "改成只学数字例子。"
    session(w, "replace", words)

    def response(request):
        w.mem.set_item_status("unrelated", "superseded", at=T, by="other-session")
        return [cand("decision", words, ev("user", quote=words), scope_type="page", supersedes="old")]

    result = run(w, "replace", response)
    assert result.committed and len(result.items_written) == 1
    assert w.mem.get_item("u1", "old").superseded_by == result.items_written[0].item_id


def test_other_page_message_in_same_segment_cannot_supply_withdrawal_authority(tmp_path):
    w = World(tmp_path)
    _old_decision(w, "old", scope_type="page", scope_id="p1")
    session(w, "mixed", "本页继续看例子。", message_page="p1")
    words = "取消本页原来的约定。"
    w.sessions.append("mixed", "second-user", "user", {"message_id": "u2", "text": words,
                                                        "selection": None, "page_id": "p2"}, T)
    w.sessions.append("mixed", "second-answer", "assistant", {"message_id": "a2", "text": "好。", "sources": []}, T)
    state = fold(w.sessions.info("mixed"), w.sessions.entries("mixed"))
    result = consolidate(state, sessions=w.sessions, store=w.mem,
                         gateway=_gateway(tmp_path, {"withdrawn": [{"item_id": "old", "evidence": [ev("u2", quote=words)]}]}),
                         account=None, lander=NullPreferenceLander(), guard=NullRuleGuard(), first=0, through=2,
                         now=T, new_id=lambda prefix: f"{prefix}{next(w.ids)}")
    assert result.committed and w.mem.get_item("u1", "old").status == "active"


def test_pg_status_snapshot_is_checked_under_commit_lock(pool, tmp_path):
    from evowiki.assistant.pg_store import PgSessionStore
    from evowiki.memory.store import PgMemoryStore
    from tests.runtime.helpers import make_user

    make_user(pool, "u1")
    w = World(tmp_path)
    w.sessions, w.mem = PgSessionStore(pool), PgMemoryStore(pool)
    session(w, "replace", "改成只学数字例子。")
    old = Item(item_id="old", user_id="u1", kind="decision", content="本页旧范围", provenance="explicit_history",
               evidence=(), scope_type="page", scope_id="p1", page_id="p1", session_id="replace",
               valid_from=T, created_at=T, status="active")
    w.mem.put_item(old)
    snapshot = w.mem.get_item("u1", "old")
    w.mem.put_item(old.model_copy(update={"item_id": "winner", "content": "另一个会话的新取舍"}))
    w.mem.set_item_status("old", "superseded", at=T, by="other-session", superseded_by="winner")
    assert not w.mem.commit_consolidation(
        w.sessions, session_id="replace", entry_id="commit", payload={"through_message_id": "user"},
        items=(), status_changes=(StatusChange("old", "superseded", "consolidation"),), at=T,
        read_watermark=0, expected_items=[snapshot])
    assert w.mem.get_item("u1", "old").superseded_by == "winner"
