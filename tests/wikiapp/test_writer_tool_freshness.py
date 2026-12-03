"""A real scripted writer's tool reads, including text outside its mapped material."""

from dataclasses import replace

import pytest

from evowiki.agent.tool_helpers import SECTION_CHARS
from evowiki.sources.excerpts import MemorySourceExcerpts
from evowiki.sources.models import LinkRow
from evowiki.sources.reader import MemorySourceReader
from evowiki.wikiapp.events import PageSaved
from evowiki.wikiapp.repo import MemoryRepo
from evowiki.wikiapp.source_freshness import changed_titles, mark_changed
from tests.deep.fakes import DeepScript, call, simple_round, turn
from tests.deep.test_service import record, refine, service
from tests.sources.test_store import _sec, _src
from tests.wikiapp.script import Script
from tests.wikiapp.test_goal import Ids
from tests.wikiapp.test_page import commit_wiki, organized

EXTRA = "附录原文"


@pytest.fixture
def page():
    env = MemoryRepo(["u1"]), Script(), Ids()
    return env, organized(env)


def write(page, sections, tool, *, image_reads=None, **args):
    env, pid = page
    main = _src("main", title="主资料", status="ready")
    intro = _sec("intro", 0, "main", text="主资料的正文。")
    extra = _src("extra", title=EXTRA, status="ready")
    excerpts = MemorySourceExcerpts({"u1": [
        (main, [intro], [LinkRow("c1", "intro", "main", "teaches", "intake")]),
        (extra, sections, []),
    ]})
    reader = MemorySourceReader({"u1": [(main, [intro]), (extra, sections)]}, pages=image_reads)
    ds = DeepScript().plan().write(turn(call(tool, source_id="extra", **args)), *simple_round())
    result = refine(replace(service(env, ds), sources=excerpts, reader=reader), pid)
    assert result.job.stage == "done", result.job.failure
    request = [r for r in ds.requests if r.purpose == "deep.write"][2]
    reply = next(m for m in request.messages if m.role == "tool" and EXTRA in m.text)
    assert not reply.is_error
    return record(env, pid), reply.text


def test_section_read_uses_the_returned_window_and_a_new_read_clears_the_mark(page):
    prefix, selected, tail = "未读开头", "甲" * SECTION_CHARS, "未读结尾"
    sec = _sec("extra-section", 0, "extra", text=prefix + selected + tail)
    args = {"section_id": sec.section_id, "offset": len(prefix)}
    rec, reply = write(page, [sec], "read_source", **args)
    assert selected in reply and prefix not in reply and tail not in reply
    assert {s.source_id for s in rec.sources} == {"main", "extra"}
    assert not changed_titles(rec)
    outside = replace(sec, text="在所读片段之前新增一段。" + selected + "修改结尾")
    assert not changed_titles(mark_changed(rec, "extra", [outside]))
    inside = replace(sec, text=prefix + "乙" + selected[1:] + tail)
    marked = mark_changed(rec, "extra", [inside])
    assert changed_titles(marked) == [EXTRA]
    commit_wiki(page[0], PageSaved(record=marked, action="source_changed"))
    rewritten, _ = write(page, [inside], "read_source", **args)
    assert not changed_titles(rewritten)
    assert not changed_titles(mark_changed(rewritten, "extra", [inside]))
    assert changed_titles(mark_changed(rewritten, "extra", [sec])) == [EXTRA]


def test_an_identical_unread_copy_cannot_clear_a_change_to_the_read_occurrence(page):
    first = "这条定义。未读的补充。"
    sec = _sec("repeated", 0, "extra", text=first + "这条定义。")
    rec, reply = write(page, [sec], "read_source", section_id=sec.section_id, offset=len(first))
    assert "这条定义。" in reply and "未读的补充" not in reply
    assert changed_titles(mark_changed(rec, "extra", [replace(sec, text=first + "修正的定义。")])) == [EXTRA]


def test_multiple_pages_read_across_sections_track_only_the_returned_pages(page):
    a = replace(_sec("a", 0, "extra", text="〔p.1〕第一面。\n〔p.2〕第二面。"), page_from=1, page_to=2)
    b = replace(_sec("b", 1, "extra", text="〔p.2〕第二面的续文。\n〔p.3〕第三面。\n〔p.4〕第四面。"),
                page_from=2, page_to=4)
    rec, reply = write(page, [a, b], "read_source", page_from=2, page_to=3)
    assert all(text in reply for text in ("第二面。", "第二面的续文。", "第三面。"))
    assert "第一面。" not in reply and "第四面。" not in reply
    assert not changed_titles(mark_changed(rec, "extra", [
        replace(a, text=a.text.replace("第一面", "第一页的勘误")), replace(b, text=b.text.replace("第四面", "第四页的勘误")),
    ]))
    for rows in ([replace(a, text=a.text.replace("第二面", "第二页的勘误")), b],
                 [a, replace(b, text=b.text.replace("续文", "下半页的勘误"))],
                 [a, replace(b, text=b.text.replace("第三面", "第三页的勘误"))]):
        assert changed_titles(mark_changed(rec, "extra", rows)) == [EXTRA]


def test_search_records_only_displayed_snippets(page):
    # Each hit has a distinct character. Count exactly how many made it into the writer's
    # tool message to exercise the per-snippet limit and the overall tool-result limit (whole hits).
    tokens = list("甲乙丙丁戊己庚辛壬癸子丑寅卯辰巳午未申酉")
    secs = [replace(_sec(f"hit-{i:02}", i, "extra", text="检索词" + c * 360), title=f"例{i:02}")
            for i, c in enumerate(tokens)]
    rec, reply = write(page, secs, "search_source", query="检索词", k=20)
    counts = [reply.count(c) for c in tokens]
    last = max(i for i, n in enumerate(counts) if n)
    assert 0 < last < len(secs) - 1 and counts[last] == counts[0] < 360
    assert not changed_titles(rec)
    # Preserve every displayed character, replace the rest (including fully omitted hits).
    outside = [replace(sec, text="检索词" + c * n + "原文的其余部分已校对。")
               for sec, c, n in zip(secs, tokens, counts, strict=True)]
    assert not changed_titles(mark_changed(rec, "extra", outside))
    outside[last] = replace(outside[last], text=outside[last].text.replace(tokens[last], "改", 1))
    assert changed_titles(mark_changed(rec, "extra", outside)) == [EXTRA]


def test_precise_image_read_is_compared_with_changes_on_its_own_physical_page(page):
    sec = _sec("formula", 0, "extra", text="〔p.1〕x2\n〔p.2〕后一页。")
    rec, reply = write(page, [sec], "read_source", page_from=1, precise=True, image_reads={1: "x²"})
    assert "x²" in reply and "x2" not in reply
    assert not changed_titles(rec)
    assert not changed_titles(mark_changed(rec, "extra", [sec], ["formula"]))
    later = replace(sec, text=sec.text.replace("后一页。", "后一页有更正。"))
    assert not changed_titles(mark_changed(rec, "extra", [later], ["formula"]))
    current = replace(sec, text=sec.text.replace("x2", "x³"))
    assert changed_titles(mark_changed(rec, "extra", [current], ["formula"])) == [EXTRA]
