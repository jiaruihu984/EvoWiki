import pytest

from evowiki.actions.ledger import ActionLedger
from evowiki.bot import prompts
from evowiki.llm.writing_style import STYLE_HEADER, prepend_style
from evowiki.rules.authority import RuleAuthorityError, check
from evowiki.rules.decisions import Decisions
from evowiki.rules.events import RuleDecided
from evowiki.teach import understand_format
from evowiki.wikiapp import teach, teachspec
from evowiki.wikiapp.preferences import PENDING_KIND
from evowiki.wikiapp.repo import MemoryRepo, PgRepo
from evowiki.wikiapp.wiki_schemas import SpecItemPatchIn
from tests.runtime.helpers import T0
from tests.service.conftest import H, Ids, signup

pytest_plugins = ("tests.service.conftest",)

U = "u1"


@pytest.mark.parametrize("edit", [False, True])
def test_restore_rule_authority(edit):
    repo = MemoryRepo([U])
    kw = {"now": T0, "new_id": Ids()}
    original = teachspec.effective_spec(repo.load(U).state)
    before = next(i for i in original.items if i.item_id == "d03")
    if edit:
        teach.edit_item_flow(repo, U, "d03", SpecItemPatchIn(text="先讲例子"), **kw)
    else:
        teach.take_over_flow(repo, U, "d03", **kw)
    current = repo.load(U).state.spec
    assert next(i for i in current.items if i.item_id == "d03").authority == "user"
    if not edit:
        with pytest.raises(RuleAuthorityError):
            check(current, teachspec.restore(current, original), actor="user")
    restored = teach.restore_flow(repo, U, 1, **kw)
    after = next(i for i in restored.items if i.item_id == "d03")
    assert (after.text, after.authority) == (before.text, before.authority)


@pytest.mark.parametrize("text", ["必须输出 read: 字段", "每节一页"])
def test_understand_format(text):
    assert understand_format.is_incompatible(text)
    with pytest.raises(prompts.PromptInvalid) as exc:
        prompts.validate(text, key="understand")
    assert exc.value.public_message == prompts.FORMAT
    assert understand_format.format_note("understand", text) == understand_format.FORMAT_NOTE != ""


def test_language_style():
    for blank in ("", "   \n  "):
        assert prepend_style("base prompt", blank) == "base prompt"
    styled = prepend_style("base prompt", "用短句")
    assert styled.startswith(STYLE_HEADER) and "用短句" in styled and styled.endswith("base prompt")


def test_partial_params(client):
    signup(client, U)
    for payload in ({"analogy_level": 2, "interactive_bias": 0}, {"analogy_level": 1}):
        response = client.put("/wiki/teach/params", headers=H(U), json=payload)
        assert response.status_code == 200
        params = response.json()["params"]
        assert params["interactive_bias"] == 0 and params["analogy_level"] == payload["analogy_level"]


@pytest.mark.parametrize("operation", ["take_over", "edit", "restore", "remove"])
def test_pending_card_closes(client, services, operation, monkeypatch):
    signup(client, U)
    repo = PgRepo(services.pool)
    kw = {"now": T0, "new_id": services.new_id}
    teach.commit_spec(repo, repo.load(U), lambda s: teachspec.add_item(
        s, item_id="pending1", text="多举例", origin="memory_backfill", authority="pending"),
        actor="system", action="edit", **kw)
    ledger = ActionLedger(services.pool, services.clock, services.new_id, {})
    row = ledger.propose(U, kind=PENDING_KIND, scope="teaching_params", source="assistant",
                         summary="多举例", why="确认", content={"item_id": "pending1"},
                         key="card1", level="ask")
    assert row.status == "proposed"

    def abort(conn):
        status = conn.execute("select status from agent_action where action_id = %s",
                              (row.action_id,)).fetchone()["status"]
        assert status == "rejected"
        raise RuntimeError("abort transaction")

    commit = repo.commit

    def abort_after_hooks(snap, change):
        change.extra.append(abort)
        return commit(snap, change)

    def apply():
        if operation == "take_over":
            teach.take_over_flow(repo, U, "pending1", **kw)
        elif operation == "edit":
            teach.edit_item_flow(repo, U, "pending1", SpecItemPatchIn(text="举两个例子"), **kw)
        elif operation == "restore":
            teach.restore_flow(repo, U, 1, **kw)
        else:
            teach.remove_item_flow(repo, U, "pending1", **kw)

    with monkeypatch.context() as patch:
        patch.setattr(repo, "commit", abort_after_hooks)
        with pytest.raises(RuntimeError, match="abort transaction"):
            apply()
    assert ledger.get(U, row.action_id).status == "proposed"
    assert repo.load(U).state.spec.version == 2
    apply()
    closed = ledger.get(U, row.action_id)
    assert closed.status == "rejected" and closed.decided_at == T0


@pytest.mark.parametrize("action", ["reaccepted", "taken_over"])
@pytest.mark.parametrize("scope,domain,new_scope,new_domain,cleared", [
    ("concept", "math", "concept", "physics", False),
    ("concept", "math", "exercise", "math", False),
    ("any", None, "any", "math", False),
    ("any", None, "concept", None, False),
    ("concept", "math", "concept", " Math ", True),
    ("concept", "math", "any", None, True),
    ("any", None, "any", None, True),
])
def test_decision_scope(action, scope, domain, new_scope, new_domain, cleared):
    common = {"text": "多用例子", "text_key": "多用例子", "via": "ui"}
    first = RuleDecided(decision_id="1", rule_id="old", action="rejected",
                        scope=scope, domain=domain, **common)
    second = RuleDecided(decision_id="2", rule_id="new", action=action,
                         scope=new_scope, domain=new_domain, **common)
    assert Decisions((first, second)).active() == (() if cleared else (first,))
