"""Scoped visual drafts use the page writer, preview assets and revision approval/undo."""

from types import SimpleNamespace

import pytest

from evowiki.actions.ledger import ActionRefused
from evowiki.agent.text_visuals import has_character_diagram
from evowiki.agent.tools import ToolContext, ToolResult
from evowiki.assistant.tools.actions.common import ActionDeps
from evowiki.assistant.tools.actions.registry import build_action_tools
from evowiki.bot.diffs import Names
from evowiki.bot.revise_schemas import revise_out
from evowiki.bot.section_visual import VisualJob, compose_body
from evowiki.deep.contracts import InteractiveDraft, Probe, RenderCheck
from evowiki.deep.store import MemoryAssetStore
from evowiki.wikiapp.organize import Writing
from evowiki.wikiapp.refine_spec import WikiSpecSource
from evowiki.wikiapp.revise import RevisionDraft
from tests.bot.test_executors_revise import NOW, Env, new_id
from tests.bot.test_practice_flow import dbos_env  # noqa: F401 — shared durable writer fixture
from tests.service.conftest import services as service_fixture  # noqa: F401 — shared HTTP services
from tests.wikiapp.test_revise import refine, sec


class Writer:
    def __init__(self, extra_section=False, mutate=None):
        self.inputs = []
        self.extra_section = extra_section
        self.mutate = mutate

    def write(self, inp, *, budget):
        self.inputs.append((inp, budget))
        if self.mutate:
            self.mutate()
        visual = InteractiveDraft(interactive_id="mean-picture", section_id="s2", title="均值示意图",
                                  learning_question="均值怎样平衡？", html="<p>看三个数的平衡</p>",
                                  height=400, probes=(Probe(target="#b", action="click", expect_change="#out"),))
        sections = [sec("s2", "旧的一句。\n旧的两句。\n\n{{interactive:mean-picture}}")]
        if self.extra_section:
            sections.append(sec("s3", "不该改"))
        draft = refine("pg1", *sections).model_copy(update={"interactives": (visual,)})
        check = RenderCheck(interactive_id="mean-picture", ok=True)
        return SimpleNamespace(model="selected-model", outcome=SimpleNamespace(
            draft=draft, checks={"mean-picture": check}))


@pytest.fixture
def env(pool):
    return Env(pool, MemoryAssetStore())


def compose(env, writer=None, sid="s2"):
    writer = writer or Writer()
    kit = Writing(writer=writer, specs=WikiSpecSource(env.repo), assets=env.ex._assets)
    job = VisualJob(user_id="u1", page_id="pg1", section_id=sid, request="这一节配图", now=NOW, key="test")
    return compose_body(job, env.repo, kit, new_id), writer


def test_the_visual_is_previewable_then_only_its_section_changes_and_undo_restores_everything(env):
    before = env.rec()
    data, writer = compose(env)
    draft = RevisionDraft.model_validate(data)
    assert env.rec() == before
    assert draft.scope == ("s2",) and "```evoui\nasset:" in draft.preview["s2"]
    inp, budget = writer.inputs[0]
    assert inp.scope == inp.required == ("s2",)
    assert budget.limit_usd == env.repo.load("u1").state.refine.per_page_limit_usd
    row = env.propose(draft=draft)
    names = Names(env.repo.load("u1").state)
    preview = revise_out(row, names, {})
    assert [s.section_id for s in preview.sections] == ["s2"]
    assert "```evoui\nasset:" in preview.sections[0].new_body and preview.unchanged == 2
    applied = env.ledger.approve("u1", row.action_id)
    assert applied.status == "executed"
    after = env.rec()
    for sid in ("s1", "s3"):
        assert after.page.texts[sid] == before.page.texts[sid]
    assert after.page.outline.sections == before.page.outline.sections
    assert "```evoui\nasset:" in after.page.texts["s2"].body
    assert env.ledger.undo("u1", row.action_id).status == "undone"
    assert env.rec().page == before.page


def test_unknown_or_check_section_is_rejected_before_the_writer_runs(env):
    writer = Writer()
    for sid in ("missing", "q1"):
        with pytest.raises(ActionRefused):
            compose(env, writer, sid)
    assert writer.inputs == []


def test_the_revision_asset_is_readable_over_http_before_approval(service_fixture, env):  # noqa: F811
    import re

    from fastapi.testclient import TestClient

    from evowiki.service.app import create_app
    data, _ = compose(env)
    draft = RevisionDraft.model_validate(data)
    row = env.propose(draft=draft)
    service_fixture.deep = SimpleNamespace(assets=env.ex._assets)
    client = TestClient(create_app(service_fixture), base_url="http://127.0.0.1")
    asset_match = re.search(r"```evoui\nasset:\s*(\S+)", draft.preview["s2"])
    assert asset_match is not None, draft.preview["s2"]
    asset_id = asset_match.group(1)
    headers = {"X-EvoWiki-User": "u1"}
    meta = client.get(f"/wiki/assets/{asset_id}/meta", headers=headers)
    picture = client.get(f"/wiki/assets/{asset_id}", headers=headers)
    assert meta.status_code == picture.status_code == 200
    assert "看三个数的平衡" in picture.text
    assert env.ledger.get("u1", row.action_id).status == "proposed"
    assert "```evoui\nasset:" not in env.rec().page.texts["s2"].body


def test_the_real_page_writer_searches_places_and_previews_a_picture_without_changing_the_page(env):
    from evowiki.deep.writer import PageWriter
    from tests.deep.fakes import DeepScript, FakeChecker, call, finish, library_empty, section, turn
    from tests.deep.test_images import FakeImages
    images = FakeImages()
    script = DeepScript().plan().write(
        turn(call("find_image", query="number line balance", purpose="看清均值")),
        turn(section("s2", body="旧的一句。\n旧的两句。\n\n{{image:mean-image}}"),
             call("place_image", candidate="img1", image_id="mean-image", section_id="s2", alt="均值示意图")),
        turn(finish()))
    kit = Writing(writer=PageWriter(llm=script.llm(), checker=FakeChecker(),
                                    library=library_empty(), images=images),
                  specs=WikiSpecSource(env.repo), assets=env.ex._assets)
    job = VisualJob(user_id="u1", page_id="pg1", section_id="s2", request="这一节配图", now=NOW, key="real-writer")
    before = env.rec()
    draft = compose_body(job, env.repo, kit, new_id)
    assert images.searched == ["number line balance"]
    assert len(images.fetched) == 1 and "evowiki-image" in draft["preview"]["s2"]
    assert env.rec() == before


def test_a_spent_budget_refuses_before_any_model_call_and_writes_no_draft(env):
    from evowiki.deep.writer import PageWriter
    from evowiki.llm.usage import BudgetExceededError
    from tests.deep.fakes import DeepScript, FakeChecker, library_empty
    class Spent:
        def check(self, account):
            raise BudgetExceededError(account, "day", 1.0)
        def record(self, *args, **kwargs):
            raise AssertionError("nothing may be charged")
    script = DeepScript()
    kit = Writing(writer=PageWriter(llm=script.llm(Spent()), checker=FakeChecker(), library=library_empty()),
                  specs=WikiSpecSource(env.repo), assets=env.ex._assets)
    job = VisualJob(user_id="u1", page_id="pg1", section_id="s2", request="这一节配图", now=NOW, key="no-budget")
    before = env.repo.load("u1")
    with pytest.raises(ActionRefused):
        compose_body(job, env.repo, kit, new_id)
    assert script.served == [] and env.repo.load("u1").wiki_seq == before.wiki_seq


def test_the_writer_cannot_change_other_sections(env):
    before = env.rec()
    with pytest.raises(ActionRefused, match="其他段落"):
        compose(env, Writer(extra_section=True))
    assert env.rec() == before


def test_replaying_the_durable_visual_job_does_not_repeat_model_or_image_calls(dbos_env):  # noqa: F811
    from evowiki.bot.section_visual import compose
    from tests.deep.fakes import call, finish, section, turn
    from tests.deep.test_images import FakeImages
    repo, ids, script, _, kit, pid = dbos_env
    images = FakeImages()
    kit.writer.images = images
    script.plan().write(
        turn(call("find_image", query="number line balance", purpose="看清均值")),
        turn(section("s2", body="看这张图。\n\n{{image:mean-image}}"),
             call("place_image", candidate="img1", image_id="mean-image", section_id="s2", alt="均值示意图")),
        turn(finish()))
    job = VisualJob(user_id="u1", page_id=pid, section_id="s2", request="这一节配图", now=NOW, key="durable-visual")
    first = compose(job, repo=repo, writing=kit, new_id=ids, on_dbos=True)
    calls = len(script.served)
    again = compose(job, repo=repo, writing=kit, new_id=ids, on_dbos=True)
    assert again == first and len(script.served) == calls
    assert images.searched == ["number line balance"] and len(images.fetched) == 1
    bad = job.model_copy(update={"section_id": "missing", "key": "missing-visual"})
    with pytest.raises(ActionRefused, match="该节不存在"):
        compose(bad, repo=repo, writing=kit, new_id=ids, on_dbos=True)
    assert len(script.served) == calls


def test_a_stale_target_section_draft_is_not_proposed_while_unrelated_section_change_stays_valid(env):
    def change_unrelated():
        rec = env.rec()
        text = rec.page.texts["s1"].model_copy(update={"body": "无关段落刚改过正文"})
        page = rec.page.model_copy(update={"texts": {**rec.page.texts, "s1": text}})
        env.save(rec.model_copy(update={"page": page}))

    data, _ = compose(env, Writer(mutate=change_unrelated))
    assert RevisionDraft.model_validate(data).scope == ("s2",)

    def change_target():
        rec = env.rec()
        text = rec.page.texts["s2"].model_copy(update={"body": "目标段落刚改过正文"})
        page = rec.page.model_copy(update={"texts": {**rec.page.texts, "s2": text}})
        env.save(rec.model_copy(update={"page": page}))

    with pytest.raises(ActionRefused, match="已被修改"):
        compose(env, Writer(mutate=change_target))


def test_scoped_visual_preview_and_execute_agree_across_unrelated_and_target_changes(env):
    """single-section visual on s2 keeps valid draft when s1 changes/locks,
    and rejects consistently in BOTH preview and execute when s2 changes/locks or page is trashed."""
    from evowiki.actions.ledger import STALE_DETAIL
    from evowiki.wikiapp.events import PagesTrashed, WikiEvent
    from evowiki.wikiapp.page import set_pin
    from evowiki.wikiapp.repo import Commit

    # (a) Modifying unrelated s1 keeps draft valid in both preview and execute.
    data_a, _ = compose(env)
    row_a = env.propose(draft=RevisionDraft.model_validate(data_a), key="vis:mod-s1")
    rec = env.rec()
    s1_edited = rec.page.texts["s1"].model_copy(update={"body": "s1 新正文"})
    env.save(rec.model_copy(update={"page": rec.page.model_copy(update={"texts": {**rec.page.texts, "s1": s1_edited}})}))
    preview_a = revise_out(row_a, Names(env.repo.load("u1").state), {})
    assert preview_a is not None and not preview_a.stale
    done_a = env.ledger.approve("u1", row_a.action_id)
    assert done_a.status == "executed"
    assert env.rec().page.texts["s1"].body == "s1 新正文"
    assert "```evoui\nasset:" in env.rec().page.texts["s2"].body
    assert env.ledger.undo("u1", row_a.action_id).status == "undone"

    # (b) Modifying target s2 marks preview stale and refuses execute.
    data_b, _ = compose(env)
    row_b = env.propose(draft=RevisionDraft.model_validate(data_b), key="vis:mod-s2")
    rec = env.rec()
    s2_edited = rec.page.texts["s2"].model_copy(update={"body": "s2 被改过了"})
    env.save(rec.model_copy(update={"page": rec.page.model_copy(update={"texts": {**rec.page.texts, "s2": s2_edited}})}))
    preview_b = revise_out(row_b, Names(env.repo.load("u1").state), {})
    assert preview_b is not None and preview_b.stale
    failed_b = env.ledger.approve("u1", row_b.action_id)
    assert (failed_b.status, failed_b.detail) == ("failed", STALE_DETAIL)
    assert env.rec().page.texts["s2"].body == "s2 被改过了"

    # (c) Locking unrelated s1 keeps draft valid in both preview and execute.
    data_c, _ = compose(env)
    row_c = env.propose(draft=RevisionDraft.model_validate(data_c), key="vis:lock-s1")
    set_pin(env.repo, "u1", "pg1", "s1", True, now=NOW, new_id=new_id)
    preview_c = revise_out(row_c, Names(env.repo.load("u1").state), {})
    assert preview_c is not None and not preview_c.stale
    done_c = env.ledger.approve("u1", row_c.action_id)
    assert done_c.status == "executed"
    assert env.rec().page.state("s1").pinned
    assert "```evoui\nasset:" in env.rec().page.texts["s2"].body
    assert env.ledger.undo("u1", row_c.action_id).status == "undone"

    # (d) Locking target s2 marks preview stale and refuses execute — never packages no-op as executed.
    data_d, _ = compose(env)
    row_d = env.propose(draft=RevisionDraft.model_validate(data_d), key="vis:lock-s2")
    set_pin(env.repo, "u1", "pg1", "s2", True, now=NOW, new_id=new_id)
    body_before_d = env.rec().page.texts["s2"].body
    preview_d = revise_out(row_d, Names(env.repo.load("u1").state), {})
    assert preview_d is not None and preview_d.stale
    failed_d = env.ledger.approve("u1", row_d.action_id)
    assert failed_d.status == "failed"
    assert env.rec().page.texts["s2"].body == body_before_d
    set_pin(env.repo, "u1", "pg1", "s2", False, now=NOW, new_id=new_id)

    # (e) Trashing the whole page marks preview stale and refuses execute, keeping body intact.
    data_e, _ = compose(env)
    row_e = env.propose(draft=RevisionDraft.model_validate(data_e), key="vis:trash-page")
    body_before_e = env.rec().page.texts["s2"].body
    env.repo.commit(env.repo.load("u1"), Commit(wiki=[WikiEvent(
        event_id=new_id("wev"), ts=NOW, body=PagesTrashed(page_ids=("pg1",), trashed=True))]))
    preview_e = revise_out(row_e, Names(env.repo.load("u1").state), {})
    assert preview_e is not None and preview_e.stale
    failed_e = env.ledger.approve("u1", row_e.action_id)
    assert failed_e.status == "failed"
    assert "pg1" in env.repo.load("u1").state.trashed_pages
    assert env.rec().page.texts["s2"].body == body_before_e


def test_scoped_visual_preserves_reorder_mark_and_undo_only_undoes_visual(env):
    """confirming a single-section visual must NOT clear whole-page reorder_marks."""
    from evowiki.wikiapp.events import PageMarkedStale, WikiEvent, WriteMark
    from evowiki.wikiapp.repo import Commit

    rec = env.rec().model_copy(update={
        "written": WriteMark(job_id="org:1", at=NOW, model="m", sections=("s1", "s2", "s3"), kind="page"),
    })
    env.save(rec)
    env.repo.commit(env.repo.load("u1"), Commit(wiki=[WikiEvent(
        event_id=new_id("wev"), ts=NOW, body=PageMarkedStale(page_id="pg1", job_id="org:1"))]))
    assert "pg1" in env.repo.load("u1").state.reorder_marks

    before = env.rec()
    data, _ = compose(env)
    row = env.propose(draft=RevisionDraft.model_validate(data), key="vis:reorder-mark")
    applied = env.ledger.approve("u1", row.action_id)
    assert applied.status == "executed"
    assert env.rec().written.kind == "revise"
    assert "pg1" in env.repo.load("u1").state.reorder_marks
    assert env.repo.load("u1").state.reorder_marks["pg1"].job_id == "org:1"

    undone = env.ledger.undo("u1", row.action_id)
    assert undone.status == "undone"
    assert env.rec().page == before.page
    assert "pg1" in env.repo.load("u1").state.reorder_marks


def test_scoped_visual_preserves_citation_fingerprints_and_freshness_prompt(env):
    """adding a visual to s2 must preserve citation fingerprints so later OCR edits
    still trigger source freshness marks."""
    from evowiki.sources import store as source_store
    from evowiki.sources.fingerprints import PageSource, SourceTextFingerprint, digest
    from evowiki.wikiapp.source_freshness import changed_titles, mark_changed
    from tests.sources.test_store import _sec, _src

    old_s1 = "第一段引用的原始文字。"
    old_s2 = "均值引用的原始文字。"
    with env.pool.connection() as conn:
        source_store.insert_source(conn, _src("s1", title="线性代数讲义", status="ready"),
                                   b"pdf", "application/pdf")
        source_store.replace_sections(conn, "u1", "s1", [
            _sec("sec_1", 0, text=old_s1),
            _sec("sec_2", 1, text=old_s2),
        ])
    fp1 = SourceTextFingerprint(section_id="sec_1", kind="text", digest=digest(old_s1), sections=("s1",))
    fp2 = SourceTextFingerprint(section_id="sec_2", kind="text", digest=digest(old_s2), sections=("s2",))
    rec = env.rec().model_copy(update={
        "sources": (PageSource(source_id="s1", title="线性代数讲义", page_offset=0,
                               fingerprints=(fp1, fp2)),),
    })
    env.save(rec)

    data, _ = compose(env)
    draft = RevisionDraft.model_validate(data)
    assert any(fp.section_id == "sec_2" for s in draft.sources for fp in s.fingerprints)
    row = env.propose(draft=draft, key="vis:fingerprints")
    assert env.ledger.approve("u1", row.action_id).status == "executed"

    after = env.rec()
    fps = {fp.section_id: fp for s in after.sources for fp in s.fingerprints}
    assert "sec_1" in fps and "s1" in fps["sec_1"].sections
    assert "sec_2" in fps and "s2" in fps["sec_2"].sections

    # Modify the cited OCR text for sec_2 and verify freshness prompt still triggers.
    updated_sections = [
        _sec("sec_1", 0, text=old_s1),
        _sec("sec_2", 1, text="均值引用的更正后文字。"),
    ]
    marked = mark_changed(after, "s1", updated_sections, changed=["sec_2"], title="线性代数讲义")
    assert changed_titles(marked) == ["线性代数讲义"]


def test_retrying_a_visual_draft_keeps_the_illustration_request_instead_of_revising_from_materials(env, monkeypatch):
    from evowiki.service import deps
    from evowiki.wikiapp.page_version import page_fingerprint
    data, _ = compose(env)
    draft = RevisionDraft.model_validate(data)
    request = {"section_id": "s2", "request": "这一节配图"}
    old = env.propose(draft=draft, illustration=request)
    calls = []
    def redraw(svc, user_id, page_id, sid, asked, key):
        calls.append((user_id, page_id, sid, asked))
        return draft.model_copy(update={"base_version": page_fingerprint(env.rec())})
    monkeypatch.setattr(deps, "assistant_illustrate", redraw)
    svc = SimpleNamespace(actions=env.ledger, pool=env.pool, new_id=new_id, clock=lambda: NOW)
    new = deps.restart_revise(svc, "u1", old)
    assert new.status == "proposed" and new.level == "ask"
    assert new.content["illustration"] == request
    assert calls == [("u1", "pg1", "s2", "这一节配图")]
    assert env.ledger.get("u1", old.action_id).status == "rejected"


def test_the_assistant_tool_always_proposes_a_confirmable_revision_and_replay_does_not_write_again(env):
    data, writer = compose(env)
    calls = []
    def illustrate(*args):
        calls.append(args)
        return RevisionDraft.model_validate(data)
    deps = ActionDeps(repo=env.repo, ledger=env.ledger, clock=lambda: NOW, new_id=new_id,
                      illustrate=illustrate)
    tool = next(t for t in build_action_tools(deps) if t.spec.name == "illustrate_section")
    context = ToolContext(user_id="u1", session_id="s1", page_id="pg1")
    args = {"section_id": "s2", "request": "这一节配图"}
    from evowiki.agent import durable
    with durable.virtual_workflow("visual-tool-test"):
        result = ToolResult.model_validate(durable.step(
            "tool", lambda: tool.run(args, context).model_dump(mode="json")))
    assert result.error is None, result.content
    assert result.action.confirm and result.action.kind == "page_revise"
    row = env.ledger.get("u1", result.action.action_id)
    assert env.ledger.level("u1", "page_body") == "auto_undo"
    assert row.level == "ask" and row.status == "proposed"
    assert len(calls) == 1
    # An outstanding draft blocks a second paid composition.
    refused = tool.run(args, context)
    assert refused.error and len(calls) == 1
    unknown = tool.run({**args, "section_id": "missing"}, context)
    assert unknown.error and len(calls) == 1
    assert len(writer.inputs) == 1


@pytest.mark.parametrize("text", ["┌────┐\n│ 数 │\n└────┘", "+-----+\n| box |\n+-----+"])
def test_obvious_character_boxes_are_diagrams(text):
    assert has_character_diagram(text)


@pytest.mark.parametrize("text", ["| x | y |\n| --- | --- |\n| 1 | 2 |", "$a+b=c$",
                                  "```python\ns = '┌──┐'\nprint(s)\n```", "x → y 是一个映射"])
def test_tables_math_code_and_prose_are_not_character_diagrams(text):
    assert not has_character_diagram(text)
