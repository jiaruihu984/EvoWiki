import pytest

from evowiki.deep.tools import Workspace
from evowiki.goals.reading_annotations import KeyQuote
from evowiki.wikiapp.events import PageRecord, WritingMark
from evowiki.wikiapp.hand_edit import hand_edit_flow
from evowiki.wikiapp.organize import _Progress
from evowiki.wikiapp.page import open_page_flow
from evowiki.wikiapp.refine_apply import content
from evowiki.wikiapp.repo import MemoryRepo
from evowiki.wikiapp.views import section_out
from evowiki.wikiapp.wiki_schemas import HandEditIn
from tests.deep.fakes import DeepScript, finish, section, turn
from tests.deep.test_service import refine, service
from tests.wikiapp.script import Script
from tests.wikiapp.test_goal import NOW, Ids
from tests.wikiapp.test_page import organized


@pytest.fixture
def env():
    return MemoryRepo(["u1"]), Script(), Ids()


def write(env, pid, *, keys):
    ds = DeepScript().plan().write(
        turn(section("s2", body="正文背景。\n\n关键句含 $x$ 和 **重点**。\n\n补充。", keys=keys)),
        turn(finish()))
    result = refine(service(env, ds), pid)
    assert result.job.stage == "done"
    return env[0].load("u1").state.pages[pid]


def output(env, pid):
    return open_page_flow(env[0], None, "u1", pid, now=NOW, new_id=env[2])


def test_scripted_writer_persists_keys_and_exposes_only_current_version(env):
    pid = organized(env)
    record = write(env, pid, keys=[{"quote": "关键句含 $x$ 和 **重点**。"}, {"quote": "不存在的句子。"}])
    # The JSON is the existing persisted page payload; no additional table is involved.
    restored = PageRecord.model_validate_json(record.model_dump_json())
    text = restored.page.texts["s2"]
    shown = next(s for s in output(env, pid).sections if s.id == "s2")
    assert len(shown.keys) == 1
    assert shown.keys == list(text.reading_annotations.keys)
    assert text.reading_annotations.body_fingerprint == shown.fingerprint
    assert shown.keys[0].quote == "关键句含 $x$ 和 **重点**。"
    assert not next(s for s in output(env, pid).sections if s.id == "s3").keys


def test_rewrite_replaces_annotations_instead_of_carrying_them_forward(env):
    pid = organized(env)
    write(env, pid, keys=[{"quote": "关键句含 $x$ 和 **重点**。"}])
    assert next(s for s in output(env, pid).sections if s.id == "s2").keys
    write(env, pid, keys=[])
    assert not next(s for s in output(env, pid).sections if s.id == "s2").keys


def test_hand_edit_drops_annotations_even_when_a_key_sentence_survives(env):
    pid = organized(env)
    record = write(env, pid, keys=[{"quote": "关键句含 $x$ 和 **重点**。"}])
    body = record.page.texts["s2"].body + "\n\n我的补充。"
    result = hand_edit_flow(env[0], "u1", pid, HandEditIn(sections=[{
        "section_id": "s2", "body": body, "note_body": body,
    }], summary="添加补充"), now=NOW, new_id=env[2])
    shown = next(s for s in result.page.sections if s.id == "s2")
    assert shown.pinned and not shown.keys
    assert env[0].load("u1").state.pages[pid].page.texts["s2"].reading_annotations is None


def test_section_output_refuses_annotations_carried_over_by_a_body_mutation(env):
    pid = organized(env)
    record = write(env, pid, keys=[{"quote": "关键句含 $x$ 和 **重点**。"}])
    page = record.page
    text = page.texts["s2"].model_copy(update={"body": page.texts["s2"].body + "更改。"})
    section = next(s for s in page.outline.sections if s.id == "s2")
    snap = env[0].load("u1")
    shown = section_out(snap.state, snap.kview(NOW), section, page.state("s2"), text)
    assert shown.keys == []


def test_partial_first_write_annotates_the_body_that_is_actually_committed(env):
    from evowiki.deep.contracts import RefinedSection

    pid = organized(env)
    record = env[0].load("u1").state.pages[pid]
    progress = _Progress(env[0], "u1", pid, base=content(record), now=NOW, new_id=env[2],
                         mark=WritingMark(job_id="writing-keys"), domain=None)
    progress.outline(record.page.model_copy(update={"texts": {}}))
    ws = Workspace(progress.planned)
    ws.sections["s2"] = RefinedSection(section_id="s2", heading="配对", role="explain", depth="quick",
                                       cue="怎么配对？", body="关键句。\n\n{{block:pending}}",
                                       keys=(KeyQuote(quote="关键句。"),))
    progress.section(ws)
    progress.check()
    stored = env[0].load("u1").state.pages[pid].page.texts["s2"]
    assert "{{block:" not in stored.body
    assert [key.quote for key in stored.reading_annotations.keys] == ["关键句。"]
    shown = next(s for s in output(env, pid).sections if s.id == "s2")
    assert shown.fingerprint == stored.reading_annotations.body_fingerprint
    # A second writer call may correct only the targets, keeping the same Markdown body.
    ws.sections["s2"] = ws.sections["s2"].model_copy(update={"keys": ()})
    progress.section(ws)
    progress.check()
    stored = env[0].load("u1").state.pages[pid].page.texts["s2"]
    assert stored.reading_annotations.keys == ()
