import pytest

from evowiki.deep.tools import (
    DraftPageStore,
    SetLectureArgs,
    SetLectureTool,
    Workspace,
    WriteSectionArgs,
    WriteSectionTool,
)
from evowiki.goals.reading_annotations import KeyQuote, LectureBeat, annotate
from evowiki.wikiapp.repo import MemoryRepo
from evowiki.wikiapp.views import section_out
from tests.deep.fakes import DeepScript, finish, section, turn
from tests.deep.test_service import refine, service
from tests.wikiapp.script import Script
from tests.wikiapp.test_goal import NOW, Ids
from tests.wikiapp.test_page import organized


@pytest.fixture
def env():
    return MemoryRepo(["u1"]), Script(), Ids()


def test_writer_returns_target_ids_and_rejects_guesses_or_changed_body(env):
    from evowiki.deep.contracts import RefinePlan
    from tests.deep.fakes import PLAN

    pid = organized(env)
    page = env[0].load("u1").state.pages[pid].page
    ws = Workspace(page, page_cells=[c for s in page.outline.sections for c in s.cells])
    ws.plan = RefinePlan(known="已知", **PLAN)
    tool = WriteSectionTool(ws)
    args = WriteSectionArgs.model_validate(section(body="主线。", keys=[{"quote": "主线。"}])["args"])
    first = tool._run(args)
    key = annotate("s2", args.heading, args.body, args.keys).keys[0]
    assert key.id in first.content
    beat = LectureBeat(id="n", kind="narration", target_ids=[key.id], narration="主线说明了结论。", ink="hl")
    assert "已写入" in tool._run(args.model_copy(update={"lecture": [beat]})).content
    stored = DraftPageStore(ws, "u1", pid, "标题").get("u1", pid).page.texts["s2"]
    assert stored.reading_annotations.lecture == (beat,)
    changed = tool._run(args.model_copy(update={"body": "新主线。", "lecture": [beat]}))
    assert "保持相同" in changed.content
    guessed = beat.model_copy(update={"target_ids": ["guess"]})
    assert "只能引用" in tool._run(args.model_copy(update={"lecture": [guessed]})).content
    untargeted = beat.model_copy(update={"target_ids": []})
    assert "只能引用" in tool._run(args.model_copy(update={"lecture": [untargeted]})).content


def test_scripted_writer_stores_narration_and_exposes_section_output(env):
    pid = organized(env)
    body = "关键句。"
    heading = "配对规则怎么来"
    keys = [KeyQuote(quote=body)]
    key = annotate("s2", heading, body, keys).keys[0]
    beat = LectureBeat(id="n", kind="narration", target_ids=[key.id], narration="配对规则决定了对应关系。", ink="box", keep=True)
    ds = DeepScript().plan().write(
        turn(section(body=body, keys=[k.model_dump() for k in keys])),
        turn(section(body=body, keys=[k.model_dump() for k in keys], lecture=[beat.model_dump()])),
        turn(finish()))
    result = refine(service(env, ds), pid)
    assert result.job.stage == "done"
    snap = env[0].load("u1")
    page = snap.state.pages[pid].page
    outline = next(s for s in page.outline.sections if s.id == "s2")
    stored = page.texts["s2"]
    shown = section_out(snap.state, snap.kview(NOW), outline, page.state("s2"), stored)
    assert shown.lecture_beats[-1] == beat
    assert stored.reading_annotations.lecture == (beat,)


def test_set_lecture_attaches_narration_without_resending_body(env):
    from evowiki.deep.contracts import RefinePlan
    from tests.deep.fakes import PLAN

    pid = organized(env)
    page = env[0].load("u1").state.pages[pid].page
    ws = Workspace(page, page_cells=[c for s in page.outline.sections for c in s.cells])
    ws.plan = RefinePlan(known="已知", **PLAN)
    write = WriteSectionTool(ws)
    lec = SetLectureTool(ws)
    args = WriteSectionArgs.model_validate(section(body="主线。", keys=[{"quote": "主线。"}])["args"])
    write._run(args)
    key = annotate("s2", args.heading, args.body, args.keys).keys[0]
    beat = LectureBeat(id="n1", kind="narration", target_ids=[key.id], narration="这是主线旁白。", ink="box", keep=True)
    ok = lec._run(SetLectureArgs(section_id="s2", lecture=[beat]))
    assert "已写入讲课旁白" in ok.content
    stored = DraftPageStore(ws, "u1", pid, "标题").get("u1", pid).page.texts["s2"]
    assert stored.reading_annotations.lecture == (beat,)
    bad = lec._run(SetLectureArgs(section_id="s2", lecture=[beat.model_copy(update={"target_ids": ["nope"]})]))
    assert "只能引用" in bad.content
    untargeted = lec._run(SetLectureArgs(section_id="s2", lecture=[beat.model_copy(update={"target_ids": []})]))
    assert "只能引用" in untargeted.content
    missing = lec._run(SetLectureArgs(section_id="s99", lecture=[beat]))
    assert "没有段" in missing.content
