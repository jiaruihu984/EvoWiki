"""cross-section shared OCR page correction must update all affected sections without
leaving stale typos, without duplicating full-page text across sections, and with atomic rollback
on mid-correction failure."""

from datetime import UTC, datetime

import pytest

from evowiki.retrieval.embed import HashingEmbedder
from evowiki.sources import store
from evowiki.sources.excerpts import PooledSourceExcerpts, pages_of
from evowiki.sources.importer import section_chunks
from evowiki.sources.models import LinkRow, PageRead, SectionRow
from evowiki.sources.search import lexical_sources
from evowiki.wikiapp.repo import PgRepo
from evowiki.wikiapp.source_exam_flow import ExamDeps, _patch
from tests.runtime.helpers import make_user
from tests.sources.test_store import _src
from tests.wikiapp.script import Script
from tests.wikiapp.test_goal import Ids
from tests.wikiapp.test_page import open_
from tests.wikiapp.test_page_sources import write_with

NOW = datetime(2026, 10, 22, 9, 0, tzinfo=UTC)
EMB = HashingEmbedder()

SEC1_TEXT = "〔p.1〕\n1 Introduction\nPage one intro body.\n\n〔p.2〕\nEnd of intro with OLDTYPO1 token."
SEC2_TEXT = "〔p.2〕\n2 Methods\nStart of methods with OLDTYPO2 token.\n\n〔p.3〕\nPage three methods body."
FIXED_PAGE2 = "End of intro with FIXEDONE token.\n2 Methods\nStart of methods with FIXEDTWO token."


def _seed_shared_page(pool, sid="s_shared"):
    make_user(pool, "u1")
    secs = [
        SectionRow(section_id="sec1", source_id=sid, parent_id=None, ord=0, depth=0,
                   title="1 Introduction", page_from=1, page_to=2, text=SEC1_TEXT,
                   tokens=20, summary="Intro summary", read_by="text"),
        SectionRow(section_id="sec2", source_id=sid, parent_id=None, ord=1, depth=0,
                   title="2 Methods", page_from=2, page_to=3, text=SEC2_TEXT,
                   tokens=20, summary="Methods summary", read_by="text"),
    ]
    ids = iter(range(1, 10_000))
    new_id = lambda: f"chk-{next(ids)}"
    with pool.connection() as conn:
        store.insert_source(conn, _src(sid, "u1", sha=f"sha-{sid}", title="Shared PDF", status="ready"),
                            b"%PDF", "application/pdf")
        store.replace_sections(conn, "u1", sid, secs)
        store.put_chunks(conn, "u1", sid, section_chunks(secs, new_id))
        conn.commit()
    return sid, secs


def test_shared_ocr_page_updates_both_sections_reassembly_chunks_search_and_freshness(pool):
    """Whole-page OCR correction on a page spanning sec1 and sec2 updates both sections properly:
    old typo is gone from sec1/chunks/search, full page is NOT duplicated into both sections,
    pages_of reassembles the exact clean page, and citation fingerprints on sec1 mark changed."""
    sid, _ = _seed_shared_page(pool)
    repo, ids = PgRepo(pool), Ids()
    writer_env = (repo, Script(), ids)

    # Link concept c1 ONLY to sec1 so a wiki page records citation fingerprints on sec1
    with pool.connection() as conn:
        store.replace_links(conn, "u1", ["c1"], [LinkRow("c1", "sec1", sid, "teaches", "intake")],
                            by="intake", now=NOW)
        store.put_page_reads(conn, "u1", sid, [PageRead(2, FIXED_PAGE2, "claude", False)], NOW)
        conn.commit()

    pid, events, _ = write_with(writer_env, PooledSourceExcerpts(pool))
    assert events[-1][0] == "done" and open_(writer_env, pid).source_changed == []

    # Pre-check: OLDTYPO1 matches sec1 before correction
    assert [h.section_id for h in lexical_sources(pool, "u1", ["OLDTYPO1"])] == ["sec1"]

    # Run whole-page OCR patch via source_exam_flow._patch (uses swap_reads + freshness + chunks)
    deps = ExamDeps(pool=pool, repo=repo, embedder=EMB, llm_for=lambda _u: None,
                    clock=lambda: NOW, new_id=ids, sleep=lambda _s: None)
    patched = _patch(deps, "u1", sid, 0, [2])
    assert set(patched["changed"]) == {"sec1", "sec2"}

    with pool.connection() as conn:
        secs = store.sections(conn, "u1", sid)
        chunks = store.chunks_of(conn, "u1", [sid])
    by_id = {s.section_id: s for s in secs}

    # 1. Sections: sec1 got only its half, sec2 got only its half (no stale typo, no duplication)
    assert "FIXEDONE" in by_id["sec1"].text and "OLDTYPO1" not in by_id["sec1"].text
    assert "FIXEDTWO" not in by_id["sec1"].text
    assert "Page one intro body." in by_id["sec1"].text

    assert "FIXEDTWO" in by_id["sec2"].text and "OLDTYPO2" not in by_id["sec2"].text
    assert "FIXEDONE" not in by_id["sec2"].text
    assert "Page three methods body." in by_id["sec2"].text

    # 2. Page reassembly (excerpts.pages_of): exact clean page 2, zero old typo, zero duplication
    reassembled = pages_of(secs, [2])[2]
    assert reassembled == FIXED_PAGE2
    assert "OLDTYPO1" not in reassembled and "OLDTYPO2" not in reassembled
    assert reassembled.count("FIXEDONE") == 1 and reassembled.count("FIXEDTWO") == 1

    # 3. Chunks and lexical search: old typos gone, new tokens hit their respective sections
    assert not any("OLDTYPO1" in c.text or "OLDTYPO2" in c.text for c in chunks)
    assert lexical_sources(pool, "u1", ["OLDTYPO1"]) == []
    assert lexical_sources(pool, "u1", ["OLDTYPO2"]) == []
    assert [h.section_id for h in lexical_sources(pool, "u1", ["FIXEDONE"])] == ["sec1"]
    assert [h.section_id for h in lexical_sources(pool, "u1", ["FIXEDTWO"])] == ["sec2"]

    # 4. Citation fingerprint freshness: wiki page citing sec1 was notified
    assert open_(writer_env, pid).source_changed == ["Shared PDF"]


def test_shared_ocr_page_without_locatable_heading_clears_stale_typo_without_duplicating(pool):
    """When OCR text on a shared page does not contain a locatable section heading, the stale
    page segment in sec1 MUST still be cleared so OLDTYPO1 never lingers, and the full page text
    MUST NOT be duplicated into both sections."""
    sid, _ = _seed_shared_page(pool, sid="s_unsplit")
    rewritten = "Completely rewritten page two containing CLEANONLY token."
    with pool.connection() as conn:
        store.put_page_reads(conn, "u1", sid, [PageRead(2, rewritten, "claude", False)], NOW)
        conn.commit()
    deps = ExamDeps(pool=pool, repo=PgRepo(pool), embedder=EMB, llm_for=lambda _u: None,
                    clock=lambda: NOW, new_id=Ids(), sleep=lambda _s: None)
    patched = _patch(deps, "u1", sid, 0, [2])
    assert set(patched["changed"]) == {"sec1", "sec2"}

    with pool.connection() as conn:
        secs = store.sections(conn, "u1", sid)
        chunks = store.chunks_of(conn, "u1", [sid])
    by_id = {s.section_id: s for s in secs}

    # sec1 keeps page 1, loses stale page 2 (no OLDTYPO1, no duplicate CLEANONLY)
    assert "Page one intro body." in by_id["sec1"].text
    assert "OLDTYPO1" not in by_id["sec1"].text
    assert "CLEANONLY" not in by_id["sec1"].text

    # sec2 gets the clean page 2 once, keeps page 3
    assert "CLEANONLY" in by_id["sec2"].text
    assert "OLDTYPO2" not in by_id["sec2"].text
    assert "Page three methods body." in by_id["sec2"].text

    # Page reassembly has exact clean text once
    assert pages_of(secs, [2])[2] == rewritten
    assert sum(c.text.count("CLEANONLY") for c in chunks) == 1
    assert lexical_sources(pool, "u1", ["OLDTYPO1"]) == []
    assert lexical_sources(pool, "u1", ["OLDTYPO2"]) == []
    assert [h.section_id for h in lexical_sources(pool, "u1", ["CLEANONLY"])] == ["sec2"]


@pytest.mark.parametrize("fail_at", ["second_section", "put_chunks"])
def test_shared_ocr_page_mid_correction_failure_rolls_back_atomically(pool, monkeypatch, fail_at):
    """Fault test: a failure after updating the first section or while replacing chunks MUST roll
    back the entire transaction so no half-old / half-new sections or chunks are exposed."""
    sid, _ = _seed_shared_page(pool, sid=f"s_fault_{fail_at}")
    with pool.connection() as conn:
        store.put_page_reads(conn, "u1", sid, [PageRead(2, FIXED_PAGE2, "claude", False)], NOW)
        secs_before = store.sections(conn, "u1", sid)
        chunks_before = store.chunks_of(conn, "u1", [sid])
        conn.commit()

    if fail_at == "second_section":
        orig_update = store.update_section_text
        calls = {"n": 0}

        def boom_on_second(*args, **kwargs):
            calls["n"] += 1
            if calls["n"] == 2:
                raise RuntimeError("injected failure on second section")
            return orig_update(*args, **kwargs)

        monkeypatch.setattr(store, "update_section_text", boom_on_second)
    else:
        def boom_chunks(*args, **kwargs):
            raise RuntimeError("injected failure on put_chunks")

        monkeypatch.setattr(store, "put_chunks", boom_chunks)

    deps = ExamDeps(pool=pool, repo=PgRepo(pool), embedder=EMB, llm_for=lambda _u: None,
                    clock=lambda: NOW, new_id=Ids(), sleep=lambda _s: None)
    with pytest.raises(RuntimeError, match="injected failure"):
        _patch(deps, "u1", sid, 0, [2])

    with pool.connection() as conn:
        secs_after = store.sections(conn, "u1", sid)
        chunks_after = store.chunks_of(conn, "u1", [sid])
    assert secs_after == secs_before
    assert chunks_after == chunks_before
    assert pages_of(secs_after, [2])[2] == (
        "End of intro with OLDTYPO1 token.\n2 Methods\nStart of methods with OLDTYPO2 token.")
    assert lexical_sources(pool, "u1", ["FIXEDONE"]) == []
    assert [h.section_id for h in lexical_sources(pool, "u1", ["OLDTYPO1"])] == ["sec1"]


def test_importer_run_patch_updates_shared_page_and_rolls_back_on_chunk_failure(pool, monkeypatch):
    """importer._Run.patch also updates both sections atomically with chunks and
    triggers on_text_changed with both section ids."""
    from evowiki.sources.importer import ImportDeps, ImportJob, _Run
    from evowiki.sources.parsed import PageText, ParsedDoc
    from evowiki.sources.vision import NoVision

    sid, _ = _seed_shared_page(pool, sid="s_imp_patch")
    with pool.connection() as conn:
        secs_before = store.sections(conn, "u1", sid)
        chunks_before = store.chunks_of(conn, "u1", [sid])

    notified: list[list[str]] = []
    ids = iter(range(1, 10_000))
    deps = ImportDeps(
        pool=pool, embedder=EMB, llm_for=lambda _u: None, local=NoVision(), claude=NoVision(),
        assistant_sees_images=lambda _u: False, clock=lambda: NOW,
        new_id=lambda: f"ic-{next(ids)}",
        on_text_changed=lambda _u, _s, ch: notified.append(list(ch)),
    )
    run = _Run(ImportJob(user_id="u1", source_id=sid, gen=0), lambda _e, _p: None, deps)
    doc = ParsedDoc(kind="pdf", title="Shared PDF",
                    pages=(PageText(1, "p1", "text"), PageText(2, FIXED_PAGE2, "vision"),
                           PageText(3, "p3", "text")),
                    outline=(), headings_inline=False)

    # First inject failure on put_chunks -> must roll back both sections and chunks
    with monkeypatch.context() as m:
        m.setattr(store, "put_chunks", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom")))
        with pytest.raises(RuntimeError, match="boom"):
            run.patch(doc, [[2, FIXED_PAGE2, "local", False]], embedded=False, turn=[])
    assert notified == []
    with pool.connection() as conn:
        assert store.sections(conn, "u1", sid) == secs_before
        assert store.chunks_of(conn, "u1", [sid]) == chunks_before

    # Now succeed -> both sections updated, rechunked, and notified
    run.patch(doc, [[2, FIXED_PAGE2, "local", False]], embedded=False, turn=[])
    assert len(notified) == 1 and set(notified[0]) == {"sec1", "sec2"}
    with pool.connection() as conn:
        secs_after = store.sections(conn, "u1", sid)
    assert pages_of(secs_after, [2])[2] == FIXED_PAGE2
    assert lexical_sources(pool, "u1", ["OLDTYPO1"]) == []
    assert [h.section_id for h in lexical_sources(pool, "u1", ["FIXEDONE"])] == ["sec1"]
    assert [h.section_id for h in lexical_sources(pool, "u1", ["FIXEDTWO"])] == ["sec2"]
