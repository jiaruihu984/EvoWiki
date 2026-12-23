"""Freshness from the material given to the writer, through the import hook to the page view."""

from contextlib import nullcontext
from dataclasses import replace
from types import SimpleNamespace

import pytest

from evowiki.service import deps
from evowiki.service.rsi_runs import stale_rewrite
from evowiki.service.wiring import page_wiring
from evowiki.sources import store
from evowiki.sources.excerpts import MemorySourceExcerpts, PooledSourceExcerpts
from evowiki.sources.fingerprints import PageSource
from evowiki.sources.importer import swap_reads
from evowiki.sources.models import LinkRow
from evowiki.sources.reader import MemorySourceReader
from evowiki.wikiapp.events import PageSaved
from evowiki.wikiapp.page import set_pin
from evowiki.wikiapp.repo import MemoryRepo, PgRepo
from evowiki.wikiapp.stale import patch_due, rewrite_due
from tests.runtime.helpers import make_user
from tests.service.test_stale_rewrite import _Deep
from tests.sources.test_store import _sec, _src
from tests.wikiapp.fake_writer import PLAN_PAGE, WRITE, writing
from tests.wikiapp.script import Script
from tests.wikiapp.test_goal import NOW, Ids
from tests.wikiapp.test_organize import OUTLINE, page1, run, script_page
from tests.wikiapp.test_page import commit_wiki, open_
from tests.wikiapp.test_page_sources import BOOK, write_with


@pytest.fixture
def env():
    return MemoryRepo(["u1"]), Script(), Ids()


@pytest.fixture
def material(env, monkeypatch):
    source = _src("s1", title=BOOK, status="ready")
    sections = [_sec("used", 0, text="向量相加按列计算。"), _sec("unused", 1, text="另一个主题。")]
    data = {"u1": [(source, sections, [LinkRow("c1", "used", "s1", "teaches", "intake")])]}
    reader = MemorySourceExcerpts(data)
    # The writer and the import hook see the same rows. Only SQL access is replaced.
    repo_calls = []

    def fake_pg_repo(pool):
        repo_calls.append(pool)
        return env[0]

    monkeypatch.setattr(page_wiring, "PgRepo", fake_pg_repo)
    monkeypatch.setattr(deps.pinned, "wiki_transaction", lambda pool: nullcontext())
    monkeypatch.setattr(store, "get_source", lambda conn, uid, sid: data[uid][0][0])
    monkeypatch.setattr(store, "sections", lambda conn, uid, sid: list(sections))
    svc = SimpleNamespace(pool=SimpleNamespace(connection=nullcontext), material_embedder=None,
                          clock=lambda: NOW, new_id=env[2], durable=None)
    yield reader, sections, deps.import_deps(svc)
    assert repo_calls, "monkeypatched page_wiring.PgRepo was never invoked"


def rewrite(env, pid, excerpts, *, before=None, reader=None):
    script_page(env[1])
    kit = replace(writing(env), sources=excerpts, reader=reader)
    kit.writer.before_write = before
    items, _ = run(env, pid, writing=kit)
    assert items[-1][0] == "done", items[-1]


def test_only_a_change_to_the_used_text_marks_the_page(env, material):
    reader, sections, hooks = material
    pid, items, _ = write_with(env, reader)
    assert items[-1][0] == "done"
    hooks.on_text_changed("u1", "s1", ["used"])
    assert open_(env, pid).source_changed == []

    sections[0] = replace(sections[0], title="改过的节标题")
    sections[1] = replace(sections[1], text="另一节重新识别的文字")
    hooks.on_text_changed("u1", "s1", ["used", "unused"])
    assert open_(env, pid).source_changed == []

    sections[0] = replace(sections[0], text="向量相加按分量计算。")
    hooks.on_text_changed("u1", "s1", ["used"])
    assert open_(env, pid).source_changed == [BOOK]
    state = env[0].load("u1").state
    assert not rewrite_due(state, pid, NOW) and not patch_due(state, pid, NOW)


def test_an_older_page_has_no_invented_baseline(env, material):
    reader, sections, hooks = material
    pid, _, _ = write_with(env, reader)
    record = env[0].load("u1").state.pages[pid]
    legacy = record.model_copy(update={"sources": (PageSource(source_id="s1", title=BOOK),)})
    commit_wiki(env, PageSaved(record=legacy, action="organized"))
    sections[0] = replace(sections[0], text="新识别的原文")
    hooks.on_text_changed("u1", "s1", ["used"])
    assert open_(env, pid).source_changed == []


def test_late_and_failed_writes_keep_the_mark_until_the_new_text_is_committed(env, material):
    reader, sections, hooks = material
    pid, _, _ = write_with(env, reader)

    def ocr_finishes():
        sections[0] = replace(sections[0], text="新识别的原文")
        hooks.on_text_changed("u1", "s1", ["used"])

    # OCR commits after the old input was handed to the writer, before its final PageSaved.
    source, _, _ = reader._data["u1"][0]
    live = MemorySourceReader({"u1": [(source, sections)]})
    rewrite(env, pid, reader, before=ocr_finishes, reader=live)
    assert open_(env, pid).source_changed == [BOOK]

    env[1].push(PLAN_PAGE, OUTLINE).push(WRITE, "UNAVAILABLE")
    items, _ = run(env, pid, writing=replace(writing(env), sources=reader))
    assert items[-1][0] == "error"
    assert open_(env, pid).source_changed == [BOOK]

    rewrite(env, pid, reader)
    assert open_(env, pid).source_changed == []


def test_first_write_finishing_after_ocr_is_already_out_of_date(pool):
    make_user(pool, "u1")
    pg_env = PgRepo(pool), Script(), Ids()
    reader = PooledSourceExcerpts(pool)
    pid = page1(pg_env)
    with pool.connection() as conn:
        store.insert_source(conn, _src("s1", title=BOOK, status="ready"), b"book", "application/pdf")
        store.replace_sections(conn, "u1", "s1", [_sec("used", 0, text="〔p.1〕旧文字")])
        store.replace_links(conn, "u1", ["c1"], [LinkRow("c1", "used", "s1", "teaches", "intake")],
                            by="intake", now=NOW)
    svc = SimpleNamespace(pool=pool, material_embedder=None, clock=lambda: NOW, new_id=pg_env[2], durable=None)
    hook = deps.import_deps(svc).on_text_changed

    def ocr_finishes():
        changed = swap_reads(pool, "u1", "s1", [(1, "新识别的原文")])
        hook("u1", "s1", changed)

    rewrite(pg_env, pid, reader, before=ocr_finishes)
    assert open_(pg_env, pid).source_changed == [BOOK]
    rewrite(pg_env, pid, reader)
    assert open_(pg_env, pid).source_changed == []
    # Exercise the other commit order too: a finished page, then a committed OCR change.
    changed = swap_reads(pool, "u1", "s1", [(1, "再次校对的原文")])
    hook("u1", "s1", changed)
    assert open_(pg_env, pid).source_changed == [BOOK]
    svc.deep = _Deep()
    assert not stale_rewrite(svc, "u1", pid) and svc.deep.started == []


def test_neither_a_material_rollback_nor_a_write_without_that_material_clears_the_mark(env, material):
    reader, sections, hooks = material
    pid, _, _ = write_with(env, reader)
    original = sections[0]
    sections[0] = replace(original, text="修订的定义。")
    hooks.on_text_changed("u1", "s1", ["used"])
    sections[0] = original
    hooks.on_text_changed("u1", "s1", ["used"])
    assert open_(env, pid).source_changed == [BOOK]
    rewrite(env, pid, MemorySourceExcerpts({}))
    assert open_(env, pid).source_changed == [BOOK]
    rewrite(env, pid, reader)
    assert open_(env, pid).source_changed == []


def test_a_rewrite_keeps_a_pinned_sections_text(env, material):
    reader, sections, hooks = material
    pid, _, _ = write_with(env, reader)
    set_pin(env[0], "u1", pid, "s2", True, now=NOW, new_id=env[2])
    original = env[0].load("u1").state.pages[pid].page.texts["s2"]
    sections[0] = replace(sections[0], text="新识别的原文")
    hooks.on_text_changed("u1", "s1", ["used"])
    rewrite(env, pid, reader)
    page = env[0].load("u1").state.pages[pid].page
    assert page.state("s2").pinned and page.texts["s2"] == original
    assert open_(env, pid).source_changed == [BOOK]
    set_pin(env[0], "u1", pid, "s2", False, now=NOW, new_id=env[2])
    rewrite(env, pid, reader)
    assert open_(env, pid).source_changed == []


def test_full_reparse_can_replace_section_ids_without_changing_the_text(env, material):
    reader, sections, hooks = material
    pid, _, _ = write_with(env, reader)
    source, _, links = reader._data["u1"][0]
    reader._data["u1"][0] = (replace(source, title="修订版讲义"), sections, links)
    sections[0] = replace(sections[0], section_id="new-id", title="修订后的标题")
    hooks.on_ready("u1", "s1")
    assert open_(env, pid).source_changed == []

    sections[0] = replace(sections[0], text="修正后的向量加法")
    hooks.on_text_changed("u1", "s1", ["new-id"])
    assert open_(env, pid).source_changed == ["修订版讲义"]


def test_rereading_identical_text_may_clear_and_regenerate_its_summary(env, material, monkeypatch):
    monkeypatch.setenv("EVOWIKI_FULL_TEXT_TOKENS", "1")
    excerpts, sections, hooks = material
    sections[0] = replace(sections[0], summary="这是向量加法的一节。")
    source, _, _ = excerpts._data["u1"][0]
    reader = MemorySourceReader({"u1": [(source, sections)]})
    pid = page1(env)
    rewrite(env, pid, excerpts, reader=reader)
    # swap_reads clears the summary even when the parsed text was already identical.
    sections[0] = replace(sections[0], summary=None)
    hooks.on_text_changed("u1", "s1", ["used"])
    assert open_(env, pid).source_changed == []
    sections[0] = replace(sections[0], summary="讲解向量加法。")
    hooks.on_ready("u1", "s1")
    assert open_(env, pid).source_changed == []
    sections[0] = replace(sections[0], text="修订后的加法规则。", summary=None)
    hooks.on_text_changed("u1", "s1", ["used"])
    assert open_(env, pid).source_changed == [BOOK]


def test_a_failed_freshness_check_is_logged_and_keeps_the_page(env, material, monkeypatch, caplog):
    reader, _, hooks = material
    pid, _, _ = write_with(env, reader)
    before = env[0].load("u1").state.pages[pid]

    def failed_read(*args):
        raise RuntimeError("test: material read failed")

    monkeypatch.setattr(store, "sections", failed_read)
    hooks.on_text_changed("u1", "s1", ["used"])
    assert env[0].load("u1").state.pages[pid] == before
    assert any(record.exc_info and str(record.exc_info[1]) == "test: material read failed"
               for record in caplog.records)
