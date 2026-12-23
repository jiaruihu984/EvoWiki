from datetime import UTC, datetime
from io import BytesIO
from types import SimpleNamespace as NS
from unittest.mock import MagicMock, Mock

import pytest
from fastapi import HTTPException

from evowiki.assistant.tools.actions import goal_tools as actions
from evowiki.bot import reading as bot
from evowiki.deep.contracts import RefineDraft, RefinedSection
from evowiki.goals import blocks
from evowiki.goals.intake import SourceToc, TocSection
from evowiki.goals.reading_annotations import KeyQuote, annotate
from evowiki.service import routes_exam, routes_revise, routes_sources
from evowiki.sources import add_source, search, summary
from evowiki.sources.fingerprints import PageSource
from evowiki.sources.headers import strip_running_lines
from evowiki.sources.labels import section_labels, uncovered
from evowiki.sources.parsed import PageText
from evowiki.sources.printed import find_page_offset
from evowiki.sources.titles import TITLE_MAX
from evowiki.sources.toc import _checked_depths
from evowiki.sources.unreadable import judge
from evowiki.wikiapp import exam_view, reading, reading_view, refine_apply
from evowiki.wikiapp.repo import WikiConflict, WikiInvalid
from tests.sources.test_importer import add_source as insert_source
from tests.sources.test_importer_ask import TEXT, _chunks
from tests.sources.test_importer_vision import go, make_env
from tests.sources.test_summary import sec

NOW = datetime.now(UTC)


def test_paper_and_goal(monkeypatch):
    names = ["Introduction", "Model Architecture", "Scaled Dot-Product Attention"]
    rows = [NS(section_id=str(i), ord=i, title=t) for i, t in enumerate(names)]
    labels = section_labels(rows)
    assert list(labels.values()) == ["§S1", "§S2", "§S3"]
    toc = SourceToc(
        source_id="paper",
        title="Paper",
        sections=tuple(
            TocSection(
                id=r.section_id, label=labels[r.section_id], title=r.title, depth=int(r.ord == 2)
            )
            for r in rows
        ),
    )
    lookup = blocks._Sections(toc)
    assert [lookup.find(x).id for x in ("S1", "§S2", "§2.1")] == ["0", "1", "2"]
    calls = []

    def llm(role, purpose, prompt, schema):
        calls.append(prompt)
        label = "§99" if len(calls) == 1 else "scaled dot product attenton"
        return schema(
            title="Attention Is All You Need 论文解析",
            blocks=[{"name": "模型", "sections": [label]}],
        )

    words = "按这个学，给我整理一下"
    res = blocks.plan_blocks(llm, words, [], [], sources=[toc])
    assert len(calls) == 2 and '["§S1", "§S2"]' in calls[0]
    assert all(f"{s.label} {s.title}" in calls[1] for s in toc.sections)
    assert blocks.block_links(res.blocks, [toc])[0][0][1] == "2"
    material = NS(row=NS(text_first=False, title="Paper"), toc=toc)
    monkeypatch.setattr(actions, "read_materials", Mock(return_value=[material]))
    monkeypatch.setattr(
        actions, "material_use", Mock(return_value=NS(use="follow", default=False))
    )
    monkeypatch.setattr(actions, "_plan_blocks", Mock(return_value=res))
    args = NS(goal=words, words=[], again=False, source_ids=["paper"], use="follow", notes="")
    plan = actions._new_goal(
        args, None, NS(user_id="u", session_id="c"), NS(sources=Mock(), await_materials=None)
    )
    assert plan.content["goal"] == words and res.title in plan.title      # his words stay his


def test_coverage():
    rows = [
        NS(section_id=t, title=t, parent_id="1" if "." in t else None, ord=i)
        for i, t in enumerate(["1", "1.1", "1.2", "前置页面", "References", "Exercises"])
    ]
    assert uncovered(rows, [], ["1.1"]) == [("1.2", False)]
    assert uncovered(rows, [], ["1"]) == []


def test_second_source_and_lecture():
    inp = refine_apply.RefineInput(
        user_id="u",
        page_id="p",
        title="标题",
        goal="g",
        kview=None,
        names={},
        known="",
        gaps="",
        page_cells=(),
        teaching=None,
        page=None,
        page_kind="learn",
        revise=None,
        sources=(
            NS(
                source_id="a",
                source_title="A",
                page_offset=None,
                section_id="a",
                page_from=1,
                page_to=1,
                text="first",
            ),
        ),
    )
    raw = "核对这句话 〔书 p.4：「足够长的原文片段」〕。\n\n第二句 〔不存在 p.8〕。"
    keys = tuple(KeyQuote(quote=x) for x in raw.split("\n\n"))
    draft = RefineDraft.model_construct(
        sections=(
            RefinedSection.model_construct(
                section_id="s", heading="标题", body=raw, keys=keys
            ),
        )
    )
    reader = NS(page_texts=lambda *_: {4: "足够长的原文片段"})
    trace = refine_apply.PageSourceTrace(Mock())
    reader.for_nodes = Mock(return_value=inp.sources)
    inp = refine_apply.with_sources(inp, [], reader, readable=True)
    with trace.capture():
        trace.reads.append(PageSource(source_id="b", title="书"))
    implicit, _ = refine_apply.checked_citations(draft, inp, reader)
    stale, _ = refine_apply.checked_citations(draft, inp, reader)
    assert "书 p.4" not in stale.sections[0].body
    checked, _ = refine_apply.checked_citations(draft, inp, reader, trace.reads)
    assert implicit == checked
    s = checked.sections[0]
    assert [k.quote for k in s.keys] == ["核对这句话 〔书 p.4｜4〕。", "第二句。"]
    assert len(annotate("s", "标题", s.body, s.keys).keys) == 2


@pytest.mark.parametrize(
    "phrase", ["数学教材线性代数矩阵运算", "Linear algebra and matrix operations "]
)
def test_latex(phrase):
    noise = "".join(chr(i) for i in range(0xF8EE, 0xF8FC)) + "\x12\x13\x14\x15"
    page = judge(PageText(1, (phrase + noise) * 40, "text"))
    assert page.read_by == "text" and page.text == phrase * 40


def test_headers_offset_depths():
    pages = [
        PageText(
            i + 4,
            (f"{i}   Chapter {chapter}" if i % 2 else f"3.2 {chapter}   {i}")
            + "\n正文"
            + chr(1000 + i),
            "text",
        )
        for i, chapter in enumerate(["Algebra"] * 16 + ["Geometry"] * 16 + ["Calculus"] * 16, 1)
    ]
    assert find_page_offset(pages) == 4
    assert all(p.text.startswith("正文") for p in strip_running_lines(pages))
    toc = [("Part I", 0, 1), ("Chapter 1", 1, 2), ("1.1 Algebra", 2, 3), ("1.1.1 Groups", 3, 4)]
    assert _checked_depths(toc) == (toc, None, False)


def test_batch(monkeypatch):
    monkeypatch.setenv("EVOWIKI_MAX_SUMMARY_CALLS", "2")
    llm = Mock(
        return_value=summary.SummaryBatch(
            summaries=[{"section_id": f"s{i}", "summary": "概括"} for i in range(26)]
        )
    )
    rows = summary.summarize(
        [sec(i, str(i)) for i in range(26)], llm=llm, cached={}, on_done=Mock()
    )
    assert len(rows) == 24 and llm.call_count == 2


def test_short_ask(pool):
    pool, deps = make_env(pool)
    insert_source(pool, "t1", TEXT, kind="text")
    go(deps(embedder=None), "t1", mode="ask")
    assert _chunks(pool, "t1")


def test_duplicate(monkeypatch):
    row = NS(source_id="s", origin="file", title="book", deleted_at=None)
    for name in ["check_pdf", "pdf_title", "image_pages_of"]:
        monkeypatch.setattr(add_source, name, Mock(side_effect=AssertionError))
    monkeypatch.setattr(add_source, "get_user", Mock())
    monkeypatch.setattr(add_source, "user_writer", MagicMock())
    for name, value in [("find_by_sha", row), ("uses_of", []), ("get_source", row)]:
        monkeypatch.setattr(add_source.store, name, Mock(return_value=value))
    upload = NS(filename="a.pdf", file=BytesIO(b"%PDF-1.7"))
    assert add_source.add_source(
        MagicMock(),
        None,
        "u",
        fetcher=None,
        upload=upload,
        fields={},
        use=None,
        clock=Mock(),
        new_id=None,
        source_added=None,
    ) == (row, False)




def test_reading_deleted(monkeypatch):
    r = NS(reading_id="r", source_id="s", title="书", units=[])
    state = NS(paths={}, readings={"r": r})
    assert reading_view.reading_out(state, None, r, source_deleted=True).source_deleted
    r.units.append(NS(unit_id="x"))
    repo = NS(load=lambda _: NS(state=state))
    monkeypatch.setattr(reading.source_store, "get_source", Mock(return_value=NS(deleted_at=NOW)))
    with pytest.raises(WikiConflict) as err:
        reading.start_unit_page(repo, "u", "r", "x", pool=MagicMock(), now=NOW, new_id=None)
    assert err.value.public_message
    with pytest.raises(WikiConflict):
        reading.analyze_unit_with_source(
            repo, MagicMock(), None, "u", "r", "x", now=NOW, new_id=None
        )


def test_revise(monkeypatch):
    svc = MagicMock()
    src = NS(deleted_at=None, status="reading")
    monkeypatch.setattr(routes_revise.source_store, "get_source", Mock(return_value=src))
    monkeypatch.setattr(routes_revise, "check_user", Mock())
    monkeypatch.setattr(routes_revise, "_ledger", Mock())
    body = NS(page_ids=["a", "b", "c"])
    with pytest.raises(HTTPException) as err:
        routes_revise.post_source_revise("s", body, svc, "u")
    assert err.value.status_code == 409
    src.status = "partial"
    monkeypatch.setattr(routes_revise, "revisable", Mock(side_effect=[WikiConflict(), None, None]))
    monkeypatch.setattr(
        routes_revise,
        "_start",
        Mock(side_effect=[WikiConflict(), {"action_id": "a", "run_id": "b", "page_id": "c"}]),
    )
    assert routes_revise.post_source_revise("s", body, svc, "u").started[0].page_id == "c"


@pytest.mark.parametrize(
    ("kind", "result", "code"),
    [("single", "right", "auto_graded_question"), ("essay", "done", "question_has_key")],
)
def test_self(monkeypatch, kind, result, code):
    it = NS(kind=kind, has_key=True, answer="A", options=["yes", "no"])
    monkeypatch.setattr(exam_view, "_item_with_version", Mock(return_value=(it, "v1")))
    with pytest.raises(WikiInvalid) as err:
        exam_view.self_report(None, None, "u", "q", result, now=NOW, new_id=None)
    assert err.value.error_code == code


def test_trash(monkeypatch):
    snap = NS(state=NS(pages={"p": None}, trashed_pages={"p"}))
    with pytest.raises(LookupError):
        exam_view.page_exam(None, snap, "u", "p", now=NOW)
    monkeypatch.setattr(routes_exam, "PgRepo", lambda _: NS(load=lambda _: snap))
    with pytest.raises(HTTPException) as err:
        routes_exam.get_page_exam("p", MagicMock(), "u")
    assert err.value.status_code == 404
    monkeypatch.setattr(bot, "load_in", Mock(return_value=snap))
    monkeypatch.setattr(bot.store_bot, "get_settings", Mock(return_value=NS(timezone="UTC")))
    save = Mock(return_value=True)
    monkeypatch.setattr(bot.bot_goals, "add_reading", save)
    body = NS(batch_id="b", entries=[NS(page_id="p", at=NOW, seconds=20)])
    assert bot.record_reading(MagicMock(), "u", body, now=NOW).dropped == 1
    assert save.call_args.args[3] == []


def test_search(monkeypatch):
    embedder = NS(id="x", model_version="v", dim=2, embed_query=Mock(return_value=[0, 1]))
    chunk = NS(source_id="s", section_id=None, chunk_id="c1", text="body", heading=None,
               page_start=None, page_end=None)
    monkeypatch.setattr(search, "_cached_corpus", Mock(return_value=(["s"], [chunk], None, False, {"s": "Title"})))
    monkeypatch.setattr(search, "vector_hits", Mock(return_value=[NS(score=0.01)]))
    for query in ("?!", "noise"):
        assert not search.diagnose_search(MagicMock(), "u", query, embedder=embedder).hits
    assert embedder.embed_query.call_count == 1


@pytest.mark.parametrize("title", ["a\t", "\u200ba", "a\nb", "a" * (TITLE_MAX + 1), "   "])
def test_rename(monkeypatch, title):
    with pytest.raises(ValueError):
        routes_sources.RenameSourceIn(title=title)
    monkeypatch.setattr(routes_sources, "user_writer", MagicMock())
    monkeypatch.setattr(routes_sources, "_live", Mock())
    with pytest.raises(HTTPException) as err:
        routes_sources.patch_source("s", NS(title=title), MagicMock(), "u")
    assert err.value.status_code == 422
