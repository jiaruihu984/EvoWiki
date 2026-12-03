"""remember_preference's scope (page / goal / global) is the model's typed argument; code checks
structure only: the quotes are his words, the page is the one this message is on, `replaces`
names an item in force there. Real Postgres + ledger, an in-memory memory store, a scripted chat
model: nothing here calls a paid API."""

from dataclasses import replace

import pytest

from evowiki.assistant.contracts import MessageIn
from evowiki.assistant.loop import run_turn
from evowiki.assistant.tools.actions import (
    SCOPED_NO_PAGE,
    SCOPED_NO_TARGET,
    SCOPED_NOT_HIS,
    build_action_tools,
)
from evowiki.conversation.session import MemorySessionStore
from evowiki.llm.chat import ChatTurn, ToolCall
from evowiki.memory.ports import MemoryPorts
from evowiki.memory.store import InMemoryMemoryStore
from evowiki.wikiapp.refine_apply import refine_input
from evowiki.wikiapp.refine_spec import WikiSpecSource
from tests.assistant.fakes import ungrounded
from tests.assistant.test_action_tools import INFO, chat_turns, turn_deps
from tests.assistant.test_stated_preferences import ctx, own_items, prefs_env
from tests.wikiapp.test_review_flow import LATER

pytestmark = pytest.mark.usefixtures("every_skill")

TABLES = "这一页都用表格来对比"
STEPS = "这一页改成一步一步推导"


@pytest.fixture
def env(pool):
    e = prefs_env(pool)
    e.memory, e.sessions = InMemoryMemoryStore(), MemorySessionStore()
    e.sessions.create(INFO)
    e.deps = replace(e.deps, memory_store=e.memory, memory_sessions=e.sessions)
    e.tools = {t.spec.name: t for t in ungrounded(build_action_tools(e.deps))}
    return e


def remember(e, c, **args):
    return e.tools["remember_preference"].run({"applies": "lasting", **args}, c)


def decisions(e):
    return e.memory.items("u1", kinds=["decision"])


def writer_rules(e, page_id):
    """The teaching items the page writer gets for `page_id`."""
    inp = refine_input(e.repo.load("u1"), page_id, LATER, WikiSpecSource(e.repo, e.memory))
    return [i.text for i in inp.teaching.items if i.origin == "user_chat"]


def test_a_page_agreement_is_kept_for_that_page_only_and_reaches_its_writer(env):
    res = remember(env, ctx(TABLES, page_id=env.pid), scope="page", quote=TABLES, text=TABLES)
    assert res.error is None, res.content
    [d] = decisions(env)
    assert (d.scope_type, d.scope_id, d.status, d.content) == ("page", env.pid, "active", TABLES)
    assert own_items(env) == []                    # no rule for every page
    assert writer_rules(env, env.pid) == [TABLES]
    assert WikiSpecSource(env.repo, env.memory).page_items(env.repo.load("u1"), "another") == ()


def test_a_plain_preference_is_a_global_rule(env):
    words = "我喜欢组件多一点的页面"
    res = remember(env, ctx(words, page_id=env.pid), scope="global", quote=words, text=words)
    assert res.error is None, res.content
    [rule] = own_items(env)
    assert (rule.text, rule.authority) == (words, "user")
    assert decisions(env) == []


def test_the_latest_page_agreement_wins(env):
    remember(env, ctx(TABLES, page_id=env.pid), scope="page", quote=TABLES, text=TABLES)
    [old] = decisions(env)
    res = remember(env, ctx(STEPS, page_id=env.pid, mid="m2"), scope="page", quote=STEPS, text=STEPS,
                   replaces=f"item:{old.item_id}")
    assert res.error is None, res.content
    new = next(d for d in decisions(env) if d.item_id != old.item_id)
    assert env.memory.get_item("u1", old.item_id).superseded_by == new.item_id
    assert new.status == "active" and writer_rules(env, env.pid) == [STEPS]
    # the reply he reads is built from this text: the old one named by what it said, ids only as tool arguments
    assert f"「{TABLES}」" in res.content and old.item_id not in res.content
    assert f"item_id={new.item_id}" in res.content


def test_a_withdrawal_takes_the_agreement_out_and_records_no_new_one(env):
    remember(env, ctx(TABLES, page_id=env.pid), scope="page", quote=TABLES, text=TABLES)
    [old] = decisions(env)
    words = "这一页不用再按表格来了"
    res = remember(env, ctx(words, page_id=env.pid, mid="m2"), applies="withdraw", scope="page",
                   quote=words, text=words, replaces=old.item_id)
    assert res.error is None, res.content
    [gone] = decisions(env)                        # nothing like 「不限定」 was added
    assert (gone.status, gone.superseded_by) == ("superseded", None)
    assert TABLES in res.content and old.item_id not in res.content
    assert writer_rules(env, env.pid) == [] and own_items(env) == []


def test_a_confirmation_stores_his_earlier_words_as_the_rule(env):
    earlier = "先举一个生活里的例子再讲定义"
    res = remember(env, ctx("对，以后都这样", earlier, page_id=env.pid), scope="global",
                   quote=earlier, confirmed_by="对，以后都这样", text=earlier)
    assert res.error is None, res.content
    [rule] = own_items(env)
    assert (rule.text, rule.authority) == (earlier, "user")
    assert not res.action.confirm


@pytest.mark.parametrize(("page", "args", "why"), [
    (None, {"quote": TABLES, "text": TABLES}, SCOPED_NO_PAGE),
    ("p", {"quote": TABLES, "text": "所有页面都用表格"}, SCOPED_NOT_HIS),
    ("p", {"quote": TABLES, "text": TABLES, "replaces": "mem_nothing"}, SCOPED_NO_TARGET),
])
def test_a_page_agreement_that_fails_a_structural_check_writes_nothing(env, page, args, why):
    res = remember(env, ctx(TABLES, page_id=env.pid if page else None), scope="page", **args)
    assert res.error is not None and why in res.content
    assert decisions(env) == [] and own_items(env) == []


def test_another_pages_agreement_cannot_be_replaced_from_here(env):
    remember(env, ctx(TABLES, page_id="other"), scope="page", quote=TABLES, text=TABLES)
    [old] = decisions(env)
    res = remember(env, ctx(STEPS, page_id=env.pid, mid="m2"), scope="page", quote=STEPS, text=STEPS,
                   replaces=old.item_id)
    assert res.error is not None and SCOPED_NO_TARGET in res.content
    assert env.memory.get_item("u1", old.item_id).status == "active"


def test_a_turn_passes_the_open_page_to_the_scoped_call(tmp_path, env):
    call = ToolCall(id="c1", name="remember_preference",
                    args={"applies": "lasting", "scope": "page", "quote": TABLES, "text": TABLES})
    prov = chat_turns(ChatTurn(tool_calls=(call,)), ChatTurn(text="好，这一页用表格。"))
    deps = turn_deps(tmp_path, env, prov, list(env.tools.values()))
    deps = replace(deps, store=env.sessions,
                   memory=MemoryPorts(env.memory, None, env.sessions, clock=deps.clock, new_id=deps.new_id))
    events = list(run_turn(deps, INFO.model_copy(update={"page_id": env.pid}), MessageIn(text=TABLES)))
    assert events[-1].type == "done"
    [d] = decisions(env)
    assert (d.scope_type, d.scope_id) == ("page", env.pid)


def test_a_failed_memory_read_fails_the_turn_visibly(tmp_path, env, monkeypatch):
    prov = chat_turns(ChatTurn(text="四。"))
    deps = turn_deps(tmp_path, env, prov, list(env.tools.values()))
    deps = replace(deps, store=env.sessions,
                   memory=MemoryPorts(env.memory, None, env.sessions, clock=deps.clock, new_id=deps.new_id))

    def down(*a, **k):
        raise OSError("memory down")

    monkeypatch.setattr(env.memory, "items", down)
    events = list(run_turn(deps, INFO, MessageIn(text="二加二是多少？")))
    assert events[-1].type == "error" and not prov.chat_calls
