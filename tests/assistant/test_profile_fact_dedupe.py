import logging
from unittest.mock import Mock

import pytest

from evowiki.actions.ledger import ActionLedger, ActionRefused
from evowiki.agent.tools import ToolContext
from evowiki.assistant.tools.actions import REPLACED, ActionDeps, RememberAboutMeTool
from evowiki.bot.executors_profile import KIND, ProfileFactExecutor
from evowiki.contracts.memory import EvidenceRef, MemoryScope
from evowiki.goals.profile_note import WANT, WHO, add_fact
from evowiki.profile.store import PgProfileStore
from evowiki.teach.fact_judge import FactVerdict
from evowiki.wikiapp.preferences import CurrentMessage, land_preference
from evowiki.wikiapp.repo import PgRepo
from tests.runtime.helpers import make_user
from tests.wikiapp.test_goal import NOW, Ids


@pytest.fixture
def chat(pool):
    make_user(pool, "u1")
    store = PgProfileStore(pool, lambda: NOW)
    ids = Ids()
    ledger = ActionLedger(pool, lambda: NOW, ids, {KIND: ProfileFactExecutor(store, pool)})
    judge = Mock()
    tool = RememberAboutMeTool(ActionDeps(
        repo=PgRepo(pool), ledger=ledger, clock=lambda: NOW, new_id=ids,
        profile_lines=lambda uid: store.get(uid).owned, fact_judge=lambda uid: judge))
    return tool, ledger, store, judge


def _waiting(ledger, text, *, old_line="", section=WHO):
    content = {"section": section, "text": text, "old_line": old_line, "confirm": True}
    return ledger.propose("u1", level="ask", kind=KIND, scope="suggestion", source="assistant",
                          summary=text, why="", key="older-card", content=content)


def _say(tool, text):
    ctx = ToolContext(user_id="u1", session_id="s2", message_id="m2",
                      current_words=(text,), user_words=(text,))
    return tool.run({"applies": "lasting", "section": WHO, "text": text, "quote": text}, ctx)


def _matches(verdict, line):
    def compare(candidate, against):
        [ref] = [key for key, text in against.items() if text == line]
        return FactVerdict(verdict=verdict, ref=ref)
    return compare


@pytest.mark.parametrize("waiting", [False, True], ids=["owned", "waiting"])
@pytest.mark.parametrize("text,semantic", [("学过微积分", False), ("修过高数", True)],
                         ids=["substring", "reworded"])
def test_known_fact_names_the_existing_line_and_writes_nothing(chat, waiting, text, semantic):
    tool, ledger, store, judge = chat
    line = "学过微积分和线性代数"
    if waiting:
        _waiting(ledger, line)
    else:
        store.update("u1", lambda p: add_fact(p, WHO, line))
    before = ledger.list("u1")
    judge.compare.side_effect = _matches("known", line)

    result = _say(tool, text)

    assert result.error is None and result.action is None
    assert line in result.content and ("确认" if waiting else "档案") in result.content
    assert ledger.list("u1") == before
    assert judge.compare.call_count == int(semantic)


@pytest.mark.parametrize("verdict,old_line,waiting,text", [
    ("extends", "", "学过微积分", "大一学过微积分"),
    ("updates", "我读大一", "我读大二", "我现在读大三"),
])
def test_current_words_replace_a_waiting_fact_immediately(chat, verdict, old_line, waiting, text):
    tool, ledger, store, judge = chat
    if old_line:
        store.update("u1", lambda p: add_fact(p, WHO, old_line))
    old = _waiting(ledger, waiting, old_line=old_line)
    judge.compare.side_effect = _matches(verdict, waiting)

    result = _say(tool, text)

    assert result.error is None, result.content
    assert "已记进档案" in result.content
    assert result.action.can_undo and not result.action.confirm
    [row] = ledger.list("u1", status="executed")
    assert row.action_id == result.action.action_id and row.content["old_line"] == old_line
    assert row.level == "auto" and result.action.replaces == old.action_id
    replaced = ledger.get("u1", old.action_id)
    assert (replaced.status, replaced.detail) == ("rejected", REPLACED)
    assert store.get("u1").owned[WHO] == (text,)
    ledger.undo("u1", row.action_id)
    assert store.get("u1").owned.get(WHO, ()) == ((old_line,) if old_line else ())
    assert ledger.list("u1", status="proposed") == []


def test_failed_profile_write_leaves_the_original_card_waiting(chat, monkeypatch):
    tool, ledger, store, judge = chat
    old = _waiting(ledger, "我读大二")
    judge.compare.side_effect = _matches("updates", old.content["text"])
    with monkeypatch.context() as patch:
        patch.setattr(store, "update_in", Mock(side_effect=ActionRefused("档案写入失败")))
        result = _say(tool, "我现在读大三")

    assert result.error and "档案写入失败" in result.content
    assert ledger.get("u1", old.action_id).status == "proposed"
    assert not ledger.list("u1", status="executed")
    assert not store.get("u1").owned
    retry = _say(tool, "我现在读大三")
    assert retry.error is None and store.get("u1").owned[WHO] == ("我现在读大三",)


def test_waiting_card_confirmed_during_comparison_can_be_updated_on_retry(chat):
    tool, ledger, store, judge = chat
    waiting, current = "我读大二", "我现在读大三"
    old = _waiting(ledger, waiting)

    def confirm_while_comparing(candidate, against):
        assert against[old.action_id] == waiting
        ledger.approve("u1", old.action_id)
        return FactVerdict(verdict="updates", ref=old.action_id)

    judge.compare.side_effect = confirm_while_comparing
    result = _say(tool, current)
    assert result.error and "请重试" in result.content
    assert ledger.get("u1", old.action_id).status == "executed"
    assert store.get("u1").owned[WHO] == (waiting,)

    judge.compare.side_effect = _matches("updates", waiting)
    retry = _say(tool, current)
    assert retry.error is None and store.get("u1").owned[WHO] == (current,)
    ledger.undo("u1", retry.action.action_id)
    assert store.get("u1").owned[WHO] == (waiting,)


def test_direct_explicit_current_landing_also_closes_the_waiting_card(chat, pool):
    _, ledger, store, judge = chat
    old = _waiting(ledger, "我读大二")
    text = "我现在读大三"
    judge.compare.side_effect = _matches("updates", old.content["text"])
    repo = PgRepo(pool)
    got = land_preference(repo, repo.load("u1"), kind="about_me", text=text, section=WHO,
                          provenance="explicit_current", current=CurrentMessage("m2", (text,)),
                          evidence=(EvidenceRef(role="user", session_id="s2", message_id="m2", quote=text),),
                          scope=MemoryScope(scope_type="global"), profile=store, fact_judge=judge,
                          now=NOW, new_id=lambda prefix: f"{prefix}_current")

    assert got.status == "active" and store.get("u1").owned[WHO] == (text,)
    replaced = ledger.get("u1", old.action_id)
    assert (replaced.status, replaced.detail) == ("rejected", REPLACED)
    assert ledger.undo("u1", got.action_id).status == "undone"
    assert not store.get("u1").owned


def test_changed_fact_updates_the_owned_line_and_undo_restores_it(chat):
    tool, ledger, store, judge = chat
    store.update("u1", lambda p: add_fact(p, WHO, "我是大二学生"))
    judge.compare.side_effect = _matches("updates", "我是大二学生")

    result = _say(tool, "现在读大三了")

    assert result.error is None, result.content
    [row] = ledger.list("u1")
    assert row.content["old_line"] == "我是大二学生"
    assert store.get("u1").owned[WHO] == ("现在读大三了",)
    ledger.undo("u1", row.action_id)
    assert store.get("u1").owned[WHO] == ("我是大二学生",)


@pytest.mark.parametrize("failed", [False, True], ids=["new", "judge-failed"])
def test_an_unrelated_fact_is_added_and_a_failed_check_is_logged(chat, caplog, failed):
    tool, ledger, store, judge = chat
    line, text = "学过微积分", "会一点 Python"
    store.update("u1", lambda p: add_fact(p, WHO, line))
    _waiting(ledger, text, section=WANT)
    judge.compare.return_value = FactVerdict(verdict="new")
    if failed:
        judge.compare.side_effect = RuntimeError("judge unavailable")

    result = _say(tool, text)

    assert result.error is None, result.content
    candidate, against = judge.compare.call_args.args
    assert candidate == text and list(against.values()) == [line]
    if failed:
        assert any(record.levelno == logging.WARNING for record in caplog.records)
    assert set(store.get("u1").owned[WHO]) == {line, text}
