"""G4.3 Semantic PageSummaryCard on `finish`, invalidation boundaries, legacy fallback,
and single-shot authorized backfill tests."""

from __future__ import annotations

from datetime import UTC, datetime

from evowiki.agent.tools import ToolContext
from evowiki.assistant.wiki import WikiData
from evowiki.deep.contracts import RefineDraft, RefinedSection, RefinePlan
from evowiki.deep.tools import FinishTool, Workspace
from evowiki.goals.contracts import SectionText
from evowiki.wikiapp.events import PageOpened, PageRecord, PageSaved, PagesTrashed, WikiEvent
from evowiki.wikiapp.kwrite import page_spec
from evowiki.wikiapp.page_version import (
    backfill_page_summary,
    effective_page_summary,
    is_summary_card_valid,
    summary_content_version,
)
from evowiki.wikiapp.refine_apply import written_record
from evowiki.wikiapp.repo import Commit, MemoryRepo
from evowiki.wikiapp.state import WikiState, apply_event
from tests.deep.fakes import PLAN
from tests.deep.test_series_prompt import _page

T0 = datetime(2026, 12, 21, 10, 0, tzinfo=UTC)


def _draft(page_id: str = "p1", *, body: str = "z 分数把原始值按均值和标准差标准化。",
           summary: str | None = "本页系统讲解 z 分数的定义、标准化计算公式及跨分布比较直觉。") -> RefineDraft:
    return RefineDraft(
        page_id=page_id,
        plan=RefinePlan(
            known="已知均值和标准差",
            observable=PLAN["observable"],
            one_at_a_time=tuple(PLAN["one_at_a_time"]),
            contrast=PLAN["contrast"],
            spoken_answer=PLAN["spoken_answer"],
        ),
        sections=(RefinedSection(
            section_id="s1", heading="定义", role="explain", depth="quick",
            body=body, cue="z = (x-μ)/σ",
        ),),
        summary=summary,
    )


def _base_record(page_id: str = "p1", title: str = "学会 z 分数") -> PageRecord:
    pg = _page(page_id, title, ("zscore",), ("zscore",))
    pg = pg.model_copy(update={
        "texts": {"s1": SectionText(section_id="s1", cue="z = (x-μ)/σ", body="原始定义正文。", cache_key="k1")},
    })
    return PageRecord(
        page_id=page_id,
        title=title,
        goal="理解 z 分数",
        concepts=("zscore",),
        targets=("zscore",),
        page=pg,
        created_at=T0,
    )


def test_finish_tool_produces_semantic_summary_and_retry_never_creates_two_versions():
    ws = Workspace(_page("p1", "学会 z 分数", ("zscore",), ("zscore",)))
    ws.plan = RefinePlan(
        known="已知", observable=PLAN["observable"], one_at_a_time=tuple(PLAN["one_at_a_time"]),
        contrast=PLAN["contrast"], spoken_answer=PLAN["spoken_answer"],
    )
    ws.sections["s1"] = RefinedSection(
        section_id="s1", heading="定义", role="explain", depth="quick", body="正文内容", cue="线索",
    )
    rules = {"accuracy": "准确"}
    tool = FinishTool(ws, "p1", None, rules)
    ctx = ToolContext(user_id="u1", session_id="refine:p1", page_id="p1")

    # 1. Failing finish (missing required rule) leaves ws.finished = None
    bad = tool.run({"self_check": []}, ctx)
    assert bad.error is not None and ws.finished is None

    # 2. Retry succeeds and produces exactly ONE draft with a summary
    ok = tool.run({
        "self_check": [{"rule": "accuracy", "ok": True, "section_id": "s1", "note": "无误"}],
        "page_card": {"written_for": "初学统计的人", "core_question": "z 分数说明什么",
                      "generality": "domain_bound"},
    }, ctx)
    assert ok.error is None and ws.finished is not None
    assert "z 分数说明什么" in ws.finished.summary


def test_written_record_commits_valid_summary_card_and_mutations_invalidate_it():
    rec0 = _base_record()
    # Legacy record without summary_card falls back deterministically with 0 LLM calls
    assert rec0.summary_card is None
    assert not is_summary_card_valid(rec0)
    fallback = effective_page_summary(rec0)
    assert fallback != ""

    # Atomic finish commit attaches valid PageSummaryCard
    rec1 = written_record(rec0, _draft(), [], job_id="j1", now=T0, kind="page")
    assert rec1.summary_card is not None
    assert rec1.summary_card.source == "finish"
    assert rec1.summary_card.covered_concepts == ("zscore",)
    assert rec1.summary_card.section_count == len(rec1.page.texts)
    assert is_summary_card_valid(rec1)
    assert effective_page_summary(rec1) == rec1.summary_card.summary

    # Opening the page does NOT invalidate the card
    s = apply_event(WikiState(), WikiEvent(event_id="e1", ts=T0,
                                           body=PageSaved(record=rec1, action="written")))
    s = apply_event(s, WikiEvent(event_id="e2", ts=T0, body=PageOpened(page_id="p1")))
    assert is_summary_card_valid(s.pages["p1"])

    # 1. Title rename invalidates summary_card in projection
    renamed = rec1.model_copy(update={"title": "z 分数与正态分布"})
    s_renamed = apply_event(s, WikiEvent(event_id="e3", ts=T0,
                                         body=PageSaved(record=renamed, action="renamed")))
    assert s_renamed.pages["p1"].summary_card is None
    assert not is_summary_card_valid(s_renamed.pages["p1"])

    # 2. Hand edit invalidates summary_card in projection
    edited_texts = dict(rec1.page.texts)
    edited_texts["s1"] = edited_texts["s1"].model_copy(update={"body": "用户手改后的新正文。"})
    hand_edited = rec1.model_copy(update={"page": rec1.page.model_copy(update={"texts": edited_texts})})
    s_hand = apply_event(s, WikiEvent(event_id="e4", ts=T0,
                                      body=PageSaved(record=hand_edited, action="hand_edit")))
    assert s_hand.pages["p1"].summary_card is None

    # 3. Partial revision without new summary invalidates old card
    revised = written_record(rec1, _draft(body="局部修订后的正文。", summary=None),
                             [], job_id="j2", now=T0, kind="rewrite")
    assert revised.summary_card is None
    assert not is_summary_card_valid(revised)

    # 4. Trash/delete invalidates card
    s_trashed = apply_event(s, WikiEvent(event_id="e5", ts=T0,
                                         body=PagesTrashed(page_ids=("p1",), trashed=True)))
    assert not is_summary_card_valid(s_trashed.pages["p1"], trashed="p1" in s_trashed.trashed_pages)
    assert effective_page_summary(s_trashed.pages["p1"], trashed=True) == ""

    # 5. Undo back to rec0 (without card) does not keep rec1's card
    s_undo = apply_event(s, WikiEvent(event_id="e6", ts=T0,
                                      body=PageSaved(record=rec0, action="write_undo")))
    assert s_undo.pages["p1"].summary_card is None


def test_legacy_event_without_summary_card_deserializes_and_consumers_read_effective_summary():
    raw_payload = _base_record().model_dump(mode="json")
    raw_payload.pop("summary_card", None)  # simulate pre-G4.3 event payload
    restored = PageRecord.model_validate(raw_payload)
    assert restored.summary_card is None

    repo = MemoryRepo(["u1"])
    rec1 = written_record(_base_record("p1", "学会 z 分数"), _draft("p1"), [], job_id="j1", now=T0, kind="page")
    rec2 = _base_record("p2", "均值与方差")  # legacy page with no summary_card
    repo.commit(repo.load("u1"), Commit(wiki=[
        WikiEvent(event_id="e1", ts=T0, body=PageSaved(record=rec1, action="created")),
        WikiEvent(event_id="e2", ts=T0, body=PageSaved(record=rec2, action="created")),
    ]))

    # Assistant WikiData.pages uses semantic card for p1, deterministic fallback for legacy p2
    digests = {d.page_id: d for d in WikiData(repo, lambda: T0).pages("u1")}
    assert digests["p1"].summary == rec1.summary_card.summary
    assert digests["p2"].summary != ""

    # Writer page_spec.other_pages also receives p1's semantic summary card
    snap = repo.load("u1")
    spec = page_spec(snap.state, snap.k, "p2", user_id="u1", bands_only=True)
    others = {o.page_id: o for o in spec.other_pages}
    assert others["p1"].summary == rec1.summary_card.summary


def test_authorized_backfill_runs_once_and_rejects_concurrent_edit_or_trash():
    repo = MemoryRepo(["u1"])
    rec_legacy = _base_record("p1", "旧页面")
    repo.commit(repo.load("u1"), Commit(wiki=[
        WikiEvent(event_id="e1", ts=T0, body=PageSaved(record=rec_legacy, action="created")),
    ]))
    ids = iter(f"ev_{i}" for i in range(10))
    calls = 0

    def summarize(rec: PageRecord) -> str:
        nonlocal calls
        calls += 1
        return f"补写摘要：{rec.title} 的核心概念与例题总结。"

    # First backfill generates ONCE
    c1 = backfill_page_summary(repo, "u1", "p1", summarize, now=lambda: T0, new_id=lambda _: next(ids))
    assert c1 is not None and c1.source == "backfill" and calls == 1
    assert c1.content_version == summary_content_version(repo.load("u1").state.pages["p1"])

    # Second backfill is a zero-call no-op!
    c2 = backfill_page_summary(repo, "u1", "p1", summarize, now=lambda: T0, new_id=lambda _: next(ids))
    assert c2 == c1 and calls == 1

    # Concurrent edit during backfill discards stale backfill result
    rec_legacy2 = _base_record("p2", "并发页面")
    repo.commit(repo.load("u1"), Commit(wiki=[
        WikiEvent(event_id="e2", ts=T0, body=PageSaved(record=rec_legacy2, action="created")),
    ]))

    def summarize_with_concurrent_rename(rec: PageRecord) -> str:
        renamed = rec.model_copy(update={"title": "并发改名后的页面"})
        repo.commit(repo.load("u1"), Commit(wiki=[
            WikiEvent(event_id="e3", ts=T0, body=PageSaved(record=renamed, action="renamed")),
        ]))
        return "基于旧标题生成的过时摘要"

    stale_out = backfill_page_summary(
        repo, "u1", "p2", summarize_with_concurrent_rename, now=lambda: T0, new_id=lambda _: next(ids),
    )
    assert stale_out is None
    assert repo.load("u1").state.pages["p2"].summary_card is None
