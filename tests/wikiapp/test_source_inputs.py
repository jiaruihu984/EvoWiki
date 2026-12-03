"""Only the material text actually placed in a writer prompt contributes to that input's baseline."""

from dataclasses import replace

from evowiki.agent import durable
from evowiki.deep.writer import PageWriter
from evowiki.goals.reading import UnitSpan
from evowiki.sources.excerpts import excerpts_for_spans
from evowiki.sources.reader import MemorySourceReader
from evowiki.wikiapp.organize import write_from_sources
from evowiki.wikiapp.refine_apply import page_sources, with_sources
from evowiki.wikiapp.repo import MemoryRepo
from evowiki.wikiapp.source_freshness import compare
from tests.deep.fakes import DeepScript, FakeChecker, call, finish, library, section, turn
from tests.deep.test_sources_prompt import excerpt
from tests.deep.test_writer import outline_input
from tests.sources.test_store import _sec, _src
from tests.wikiapp.script import Script
from tests.wikiapp.test_goal import Ids
from tests.wikiapp.test_page import organized
from tests.wikiapp.test_page_sources import materials


def writer_input():
    env = MemoryRepo(["u1"]), Script(), Ids()
    return outline_input(env, organized(env))


def test_a_reading_page_tracks_only_its_paragraphs_within_a_section():
    section = _sec("part", 0, text="第一段。\n\n第二段。\n\n第三段。")
    span = UnitSpan(section_id="part", para_from=1, para_to=1, anchor="第二段。")
    given = excerpts_for_spans(_src("s1"), [section], [span], budget=1000)
    inp = replace(writer_input(), page_kind="reading", unit_spans=(span,), sources=tuple(given))
    source, = page_sources(inp)
    # A change elsewhere in the very same material section does not affect this reading page.
    elsewhere = replace(section, text=section.text.replace("第一", "开头一"))
    assert not compare(source, {"part": elsewhere}, title=source.title).changed_title
    shifted = replace(section, text="新增的前言。\n\n" + section.text)
    rebound = compare(source, {"part": shifted}, title=source.title)
    assert not rebound.changed_title and rebound.fingerprints[0].para_from == 2
    used = replace(elsewhere, text=elsewhere.text.replace("第二", "修正过的第二"))
    assert compare(source, {"part": used}, title=source.title).changed_title == source.title


def test_summary_and_opening_follow_what_each_material_supplied_to_the_writer():
    a = excerpt(text=None, summary="摘要 A", lead="开头 A")
    b = replace(a, source_id="book-b", source_title="书 B", text="B 的全文")
    section = replace(_sec(a.section_id, 0, text="新开头。"), summary=a.summary)
    inp = replace(writer_input(), sources=(a, b), sources_readable=True)
    summary, full = page_sources(inp)
    assert not compare(summary, {section.section_id: section}, title=summary.title).changed_title
    assert compare(full, {section.section_id: section}, title=full.title).changed_title == "书 B"
    # With no read tool, the prompt includes both the opening and the summary.
    opening, _ = page_sources(replace(inp, sources_readable=False))
    assert compare(opening, {section.section_id: section}, title=opening.title).changed_title


def test_resuming_a_write_keeps_the_input_its_checkpointed_model_result_used(monkeypatch):
    inp = writer_input()
    library = materials()
    checkpoints = {}

    def step(name, read):
        if name not in checkpoints:
            checkpoints[name] = read()
        return checkpoints[name]

    monkeypatch.setattr(durable, "in_workflow", lambda: True)
    monkeypatch.setattr(durable, "step", step)
    original = with_sources(inp, ["c1"], library)
    _, sections, _ = library._data["u1"][0]
    sections[0] = replace(sections[0], text="恢复写作任务之前，资料已经重新识别。")
    resumed = with_sources(inp, ["c1"], library)
    assert resumed.sources == original.sources
    assert resumed.sources[0].text != sections[0].text


def test_tool_only_material_is_recorded_from_the_returned_result_on_recovery(monkeypatch):
    inp = replace(writer_input(), sources=(excerpt(),), sources_readable=True)
    extra = replace(_src("other"), title="补充讲义")
    sections = [_sec("extra", 0, source="other", text="查到的段落。")]
    unused = replace(extra, source_id="unused", title="未收到的资料")
    reader = MemorySourceReader({"u1": [(extra, sections), (unused, sections)]})
    cached = {}
    run_step = durable.step

    def checkpoint(name, run):
        if name != "tool:read_source":
            return run_step(name, run)
        key = next(reads)
        if key not in cached:
            cached[key] = run_step(name, run)
        return cached[key]

    monkeypatch.setattr(durable, "step", checkpoint)

    reads = iter(())

    def write():
        nonlocal reads
        reads = iter(range(2))
        script = DeepScript().plan().write(
            turn(call("read_source", source_id="other", section_id="extra")),
            turn(section("s1", 1, role="organizer", depth="quick", heading="从你会的出发")),
            turn(section("s2", 1)), turn(section("s3", 1, role="recap", depth="quick", heading="标准差提醒")),
            # This last tool result is never sent to the writer.
            turn(finish(1), call("read_source", 2, source_id="unused", section_id="extra")))
        writer = PageWriter(llm=script.llm(), checker=FakeChecker(), library=library())
        with durable.virtual_workflow("source-tool-recovery"):
            _, sources = write_from_sources(writer, inp, reader=reader)
        return sources

    before = write()
    assert [s.source_id for s in before] == ["s1", "other"]
    assert before[1].fingerprints
    sections[0] = replace(sections[0], text="后来重新识别的文字。")
    assert write() == before
    assert compare(before[1], {"extra": sections[0]}, title=extra.title).changed_title == extra.title
