"""Current verified evidence, independent of LLMs and databases."""
from datetime import UTC, datetime

from evowiki.goals.contracts import OutlineSection, PageOutline, SectionText
from evowiki.goals.fold import Page
from evowiki.sources.cite import CiteIssue
from evowiki.sources.fingerprints import PageSource
from evowiki.wikiapp.events import PageRecord
from evowiki.wikiapp.state import WikiState
from evowiki.wikiapp.views import citation_groups, record_section_out
from evowiki.wikiapp.wiki_schemas import PageSourceOut

MARK = "〔讲义 p.2｜12〕"
LOC = {"source_id": "src", "page": 12, "bbox": [0.1, 0.2, 0.4, 0.3]}


def record(body=MARK):
    sec = OutlineSection(id="s", heading="概念", role="explain")
    page = Page(outline=PageOutline(page_id="p", goal="学概念", concepts=("c",), targets=("c",),
                                  sections=(sec,)), states={},
                texts={"s": SectionText(section_id="s", body=body, cache_key="new-write")})
    issues = tuple(CiteIssue(kind="verified", mark=MARK, quote=q, source_id="src", page=12,
                            section_id="s", locator=LOC if i == 0 else None)
                   for i, q in enumerate(("第一段原文", "另一段原文")))
    return PageRecord(page_id="p", title="概念", goal="学概念", concepts=("c",), targets=("c",),
                      page=page, created_at=datetime(2026, 12, 2, tzinfo=UTC), cite_issues=issues,
                      sources=(PageSource(source_id="src", title="讲义"),))


def test_group_current_records_and_stable_version():
    rec = record(MARK + "另一处" + MARK)
    # No cells: the view never reads K; no model or database is involved.
    out = record_section_out(WikiState(), None, rec, "s", user_id="u")
    group, = out.citations
    assert [p.quote for p in group.passages] == ["第一段原文", "另一段原文"]
    assert [p.has_locator for p in group.passages] == [True, False]
    assert all(p.printed_page == "2" and p.page == 12 for p in group.passages)
    assert citation_groups(rec, "s", user_id="u")[0].id == group.id
    rewritten = record("重写后沿用：" + MARK)
    assert citation_groups(rewritten, "s", user_id="u")[0].id != group.id
    assert len(citation_groups(rewritten, "s", user_id="u")[0].passages) == 2


def test_removed_mark_and_unverified_records_never_show():
    assert citation_groups(record("已经重写，不再引用"), "s") == []
    assert citation_groups(record(), "other") == []
    rec = record()
    rec = rec.model_copy(update={"cite_issues": (rec.cite_issues[0].model_copy(update={"kind": "quote_not_found"}),)})
    assert citation_groups(rec, "s") == []


def test_deleted_missing_and_renamed_sources_keep_quotes():
    rec = record()
    src = PageSourceOut(id="src", title="讲义", current_title="新讲义", kind="pdf", origin="书.pdf", deleted=False)
    live, = citation_groups(rec, "s", sources=[src])
    assert live.passages[0].source_title == "新讲义"
    assert live.mark == MARK
    for sources in ([], [src.model_copy(update={"deleted": True})]):
        gone, = citation_groups(rec, "s", sources=sources)
        assert all(p.deleted and not p.has_locator for p in gone.passages)
        assert gone.passages[0].quote == "第一段原文"
