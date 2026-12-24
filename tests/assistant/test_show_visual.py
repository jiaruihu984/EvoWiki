"""G4.4b tests: chat `show_visual` preview tool (zero writes, XOR markup/block, cold skill,
session log persistence/restore) and re-checked transactional `insert_visual_into_page`
(account/page/trash/section/check/lock/version/block guards + atomic asset + undo)."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
from pydantic import ValidationError

from evowiki.actions.ledger import ActionLedger, ActionRefused
from evowiki.agent.effects import EffectConflict
from evowiki.agent.tools import ToolContext
from evowiki.assistant.skills import CORE, library
from evowiki.assistant.tools import build_tools, visual
from evowiki.assistant.tools.visual import (
    ShowVisualArgs,
    ShowVisualTool,
    block_fingerprint,
    insert_visual_into_page,
)
from evowiki.bot.executors_assistant import PagePracticeExecutor
from evowiki.bot.practice import DeepPracticeWriter
from evowiki.conversation.session import Entry, SessionInfo, fold, session_out
from evowiki.deep.contracts import BlockLook, RenderCheck
from evowiki.deep.evoui.contracts import EvoUIBlock
from evowiki.deep.evoui.markup import compile_markup
from evowiki.deep.store import PgAssetStore
from evowiki.goals.contracts import SectionRole
from evowiki.wikiapp.events import PageSaved, PagesTrashed, WikiEvent
from evowiki.wikiapp.page_version import page_fingerprint, section_fingerprint
from evowiki.wikiapp.repo import Commit, PgRepo
from tests.runtime.helpers import make_user
from tests.wikiapp.script import Script
from tests.wikiapp.test_goal import NOW, Ids
from tests.wikiapp.test_page import organized

SAMPLE_MARKUP = '{@state x = 2}<box><slider bind="x" min=0 max=5 step=1 label="x" /><text>{x}</text></box>'
SAMPLE_BLOCK = compile_markup(SAMPLE_MARKUP, title="滑动示例", question="看 x 变化", fallback="文字说明")
ALT_MARKUP = '{@state x = 1}<box><slider bind="x" min=0 max=10 step=1 label="y" /><text>值={x}</text></box>'
ALT_BLOCK = compile_markup(ALT_MARKUP, title="另一张图", question="看 y 变化", fallback="另一段文字说明")
DEAD_CONTROL_MARKUP = '{@state x = 2}<box><slider bind="x" min=0 max=5 step=1 label="x" /><text>固定不变的文字</text></box>'
DEAD_CONTROL_BLOCK = compile_markup(
    DEAD_CONTROL_MARKUP,
    title="失灵滑块",
    question="测试静态回退",
    fallback="这是静态文字回退说明",
)


class _StubChecker:
    def __init__(self, handler):
        self._handler = handler
        self.calls: list[tuple[str, str]] = []

    def check_block(self, block_id: str, block: EvoUIBlock, images=None, touch=()) -> RenderCheck:
        fp = block_fingerprint(block)
        self.calls.append((block_id, fp))
        return self._handler(block_id, block)

    def look_block(self, block_id: str, block: EvoUIBlock, probes, images=None) -> BlockLook:
        return BlockLook()


# ---------------------------------------------------------------------------
# 1. Pure unit tests for show_visual tool & session restore
# ---------------------------------------------------------------------------

def test_show_visual_is_cold_in_interact_skill_not_core():
    assert "show_visual" not in CORE
    sk = next(s for s in library().skills if s.key == "interact")
    assert "show_visual" in sk.tools


def test_show_visual_args_and_validation():
    pytest.importorskip("playwright")
    with pytest.raises(ValidationError):
        ShowVisualArgs(title="图")
    with pytest.raises(ValidationError):
        ShowVisualArgs(title="图", block=SAMPLE_BLOCK, markup=SAMPLE_MARKUP)     # one way in: the markup

    tool = ShowVisualTool()
    ctx = ToolContext(user_id="u1", session_id="s1", page_id="p1")

    # markup path
    res = tool.run({"title": "线性演示", "markup": SAMPLE_MARKUP}, ctx)
    assert res.error is None, res.content
    assert res.visual is not None
    assert res.visual.title == "线性演示"
    assert res.visual.page_id == "p1"
    assert res.visual.block["type"] == "evoui"

    # invalid markup fails closed
    bad = tool.run({"title": "坏图", "markup": "<nonexistent-tag />"}, ctx)
    assert bad.error is not None
    assert bad.visual is None


def test_session_fold_restores_visual_cards_from_tool_log():
    pytest.importorskip("playwright")
    now = datetime(2026, 12, 21, 12, 0, tzinfo=UTC)
    info = SessionInfo(session_id="ses_vis", user_id="u1", page_id="p1", note_concept_id=None, created_at=now)
    tool = ShowVisualTool()
    res = tool.run({"title": "波动", "markup": SAMPLE_MARKUP}, ToolContext(user_id="u1", session_id="ses_vis", page_id="p1"))
    assert res.visual is not None
    entries = [
        Entry(entry_id="e1", session_id="ses_vis", seq=1, type="user",
              payload={"message_id": "m1", "text": "画个互动图"}, at=now),
        Entry(entry_id="e2", session_id="ses_vis", seq=2, type="tool",
              payload={
                  "message_id": "m1", "call_id": "c1", "name": "show_visual", "effect": "read",
                  "args": {"title": "波动"}, "ok": True, "summary": "波动", "content": res.content,
                  "sources": [], "visual": res.visual.model_copy(update={"message_id": "m1"}).model_dump(mode="json"),
              }, at=now),
        Entry(entry_id="e3", session_id="ses_vis", seq=3, type="assistant",
              payload={"message_id": "m2", "text": "看上面的互动卡片。"}, at=now),
    ]
    st = fold(info, entries)
    out = session_out(st)
    assert len(out.visuals) == 1
    assert out.visuals[0].visual_id == res.visual.visual_id
    assert out.visuals[0].title == "波动"
    assert out.visuals[0].message_id == "m1"


# ---------------------------------------------------------------------------
# 2. Isolated PostgreSQL tests for re-checked transactional insert & undo
# ---------------------------------------------------------------------------

def _pg_env(pool):
    make_user(pool, "u1")
    make_user(pool, "u2")
    repo, ids = PgRepo(pool), Ids()
    assets = PgAssetStore(pool)
    practice = DeepPracticeWriter(repo, lambda: None, assets, lambda: NOW, ids, on_dbos=False)
    ledger = ActionLedger(pool, lambda: NOW, ids, executors={
        "page_practice": PagePracticeExecutor(repo, practice, lambda: NOW, ids),
    })
    pid = organized((repo, Script(), ids))
    return repo, assets, ledger, ids, pid


def test_insert_visual_commits_asset_page_ledger_and_supports_undo(pool):
    pytest.importorskip("playwright")
    repo, assets, ledger, _ids, pid = _pg_env(pool)
    snap0 = repo.load("u1")
    rec0 = snap0.state.pages[pid]
    assert rec0.page is not None
    sec_id = next(s.id for s in rec0.page.outline.sections if s.role != SectionRole.CHECK)
    pver = page_fingerprint(rec0)
    sver = section_fingerprint(rec0, sec_id)

    out = insert_visual_into_page(
        repo=repo,
        ledger=ledger,
        user_id="u1",
        page_id=pid,
        section_id=sec_id,
        title="滑动示例",
        block=SAMPLE_BLOCK,
        expected_page_version=pver,
        expected_section_version=sver,
    )
    assert out["page_id"] == pid
    assert out["section_id"] == sec_id
    assert out["asset_id"]
    assert out["can_undo"] is True

    # Persisted page contains the asset fence & asset exists in PgAssetStore
    snap1 = repo.load("u1")
    body1 = snap1.state.pages[pid].page.texts[sec_id].body  # type: ignore[union-attr]
    assert f"asset: {out['asset_id']}" in body1
    assert assets.get("u1", out["asset_id"]) is not None

    # Undo cleanly removes the fence
    undone = ledger.undo("u1", out["action_id"])
    assert undone.status == "undone"
    snap2 = repo.load("u1")
    body2 = snap2.state.pages[pid].page.texts[sec_id].body  # type: ignore[union-attr]
    assert f"asset: {out['asset_id']}" not in body2


def test_insert_visual_refuses_trashed_locked_check_stale_wrong_user_and_invalid_block(pool):
    repo, _assets, ledger, ids, pid = _pg_env(pool)
    snap0 = repo.load("u1")
    rec0 = snap0.state.pages[pid]
    assert rec0.page is not None
    sec_id = next(s.id for s in rec0.page.outline.sections if s.role != SectionRole.CHECK)
    check_sec = next((s.id for s in rec0.page.outline.sections if s.role == SectionRole.CHECK), None)

    # 1. Invalid block JSON refused before touching page
    with pytest.raises(ActionRefused, match="图示块"):
        insert_visual_into_page(
            repo=repo, ledger=ledger, user_id="u1", page_id=pid, section_id=sec_id,
            title="坏块", block={"type": "evoui", "body": {"kind": "bogus"}},
        )

    # 2. Wrong account refused
    with pytest.raises(ActionRefused):
        insert_visual_into_page(
            repo=repo, ledger=ledger, user_id="u2", page_id=pid, section_id=sec_id,
            title="跨账号", block=SAMPLE_BLOCK,
        )

    # 3. Stale page / section version refused
    with pytest.raises(ActionRefused) as exc_stale:
        insert_visual_into_page(
            repo=repo, ledger=ledger, user_id="u1", page_id=pid, section_id=sec_id,
            title="旧版本", block=SAMPLE_BLOCK, expected_page_version="stale_ver",
        )
    assert exc_stale.value.stale

    # 4. CHECK section refused
    if check_sec is not None:
        with pytest.raises(ActionRefused, match="确认题"):
            insert_visual_into_page(
                repo=repo, ledger=ledger, user_id="u1", page_id=pid, section_id=check_sec,
                title="确认题段", block=SAMPLE_BLOCK,
            )

    # 5. Locked (pinned) section refused
    pinned_states = {**rec0.page.states, sec_id: rec0.page.state(sec_id).model_copy(update={"pinned": True})}
    pinned_rec = rec0.model_copy(update={"page": rec0.page.model_copy(update={"states": pinned_states})})
    repo.commit(snap0, Commit(wiki=[WikiEvent(event_id=ids("wev"), ts=NOW,
                                              body=PageSaved(record=pinned_rec, action="pin"))]))
    with pytest.raises(ActionRefused) as exc_lock:
        insert_visual_into_page(
            repo=repo, ledger=ledger, user_id="u1", page_id=pid, section_id=sec_id,
            title="锁定段", block=SAMPLE_BLOCK,
        )
    assert exc_lock.value.error_code == "section_locked"

    # 6. Trashed page refused
    snap_pin = repo.load("u1")
    repo.commit(snap_pin, Commit(wiki=[WikiEvent(event_id=ids("wev"), ts=NOW,
                                                 body=PagesTrashed(page_ids=(pid,)))]))
    with pytest.raises(ActionRefused):
        insert_visual_into_page(
            repo=repo, ledger=ledger, user_id="u1", page_id=pid, section_id=sec_id,
            title="回收站", block=SAMPLE_BLOCK,
        )


# ---------------------------------------------------------------------------
# 3. P1-08: real render checker & content-fingerprint-bound verification
# ---------------------------------------------------------------------------

def _set_section_pinned(repo: PgRepo, ids: Ids, user_id: str, page_id: str, sec_id: str, pinned: bool) -> None:
    snap = repo.load(user_id)
    rec = snap.state.pages[page_id]
    assert rec.page is not None
    new_states = {**rec.page.states, sec_id: rec.page.state(sec_id).model_copy(update={"pinned": pinned})}
    new_rec = rec.model_copy(update={"page": rec.page.model_copy(update={"states": new_states})})
    repo.commit(
        snap,
        Commit(wiki=[WikiEvent(event_id=ids("wev"), ts=NOW, body=PageSaved(record=new_rec, action="pin"))]),
    )


def test_build_tools_injects_default_visual_checker():
    default_tool = build_tools(pages=None, kview=None)["show_visual"]  # type: ignore[arg-type]
    assert default_tool._checker is not None  # type: ignore[attr-defined]
    assert ShowVisualTool()._checker is not None

    stub = _StubChecker(lambda bid, _blk: RenderCheck(interactive_id=bid, ok=True))
    custom_tool = build_tools(pages=None, kview=None, visual_checker=stub)["show_visual"]  # type: ignore[arg-type]
    assert custom_tool._checker is stub  # type: ignore[attr-defined]


def test_show_visual_render_failure_and_unavailable_browser_return_static_fallback():
    ctx = ToolContext(user_id="u1", session_id="s1", page_id="p1")

    failing_checker = _StubChecker(
        lambda bid, _blk: RenderCheck(
            interactive_id=bid,
            ok=False,
            console_errors=("ReferenceError: boom",),
            probes_passed=0,
            probes_total=1,
            detail="控制台报错：ReferenceError: boom",
        )
    )
    res_fail = ShowVisualTool(checker=failing_checker).run(
        {"title": "坏渲染", "fallback": "文字说明", "markup": SAMPLE_MARKUP}, ctx
    )
    assert res_fail.visual is None
    assert res_fail.error is not None
    assert res_fail.data.get("render_ok") is False
    assert "文字说明" in res_fail.content
    assert res_fail.data.get("static_fallback") == "文字说明"

    unavailable_checker = _StubChecker(
        lambda bid, _blk: RenderCheck(
            interactive_id=bid,
            ok=False,
            probes_total=1,
            detail="渲染检查不可用：没有安装 playwright（uv sync --extra deep）",
        )
    )
    res_unavail = ShowVisualTool(checker=unavailable_checker).run(
        {"title": "无浏览器", "fallback": "文字说明", "markup": SAMPLE_MARKUP}, ctx
    )
    assert res_unavail.visual is None
    assert res_unavail.error == "render_checker_unavailable"
    assert res_unavail.data.get("checker_unavailable") is True
    assert res_unavail.data.get("render_ok") is False
    assert "文字说明" in res_unavail.content

    # Real default PlaywrightChecker rejects a structurally valid block whose control never updates UI
    real_fail = ShowVisualTool().run(
        {"title": "失灵滑块", "markup": DEAD_CONTROL_MARKUP, "fallback": "这是静态文字回退说明"},
        ctx,
    )
    assert real_fail.visual is None
    assert real_fail.error is not None
    assert real_fail.data.get("render_ok") is False
    assert "这是静态文字回退说明" in real_fail.content


def test_insert_visual_binds_check_to_fingerprint_and_rejects_tampered_or_failed_block(pool):
    pytest.importorskip("playwright")
    visual._VERIFIED_CHECKS.clear()
    repo, assets, ledger, _ids, pid = _pg_env(pool)
    rec0 = repo.load("u1").state.pages[pid]
    assert rec0.page is not None
    sec_id = next(s.id for s in rec0.page.outline.sections if s.role != SectionRole.CHECK)
    ctx = ToolContext(user_id="u1", session_id="s1", page_id=pid)

    sample_fp = block_fingerprint(EvoUIBlock.model_validate(SAMPLE_BLOCK))

    def _selective(bid: str, blk: EvoUIBlock) -> RenderCheck:
        if block_fingerprint(blk) == sample_fp:
            return RenderCheck(
                interactive_id=bid,
                ok=True,
                probes_passed=1,
                probes_total=1,
                readings=("滑动示例 | x | 2", "x=5：5"),
            )
        return RenderCheck(
            interactive_id=bid,
            ok=False,
            probes_passed=0,
            probes_total=1,
            detail="篡改后的块渲染失败",
        )

    spy = _StubChecker(_selective)

    # 1. Preview caches verified check bound to exact content fingerprint
    preview = ShowVisualTool(checker=spy).run(
        {"title": "滑动示例", "question": "看 x 变化", "fallback": "文字说明", "markup": SAMPLE_MARKUP}, ctx)
    assert preview.error is None and preview.visual is not None
    assert len(spy.calls) == 1

    # 2. Tampered block misses fingerprint cache, triggers real check, and is refused without writing
    tampered = {**SAMPLE_BLOCK, "title": "被篡改的图示"}
    with pytest.raises(ActionRefused) as exc_tampered:
        insert_visual_into_page(
            repo=repo,
            ledger=ledger,
            user_id="u1",
            page_id=pid,
            section_id=sec_id,
            title="被篡改的图示",
            block=tampered,
            checker=spy,
        )
    assert exc_tampered.value.error_code == "render_failed"
    assert len(spy.calls) == 2

    # 3. Unmodified block reuses the fingerprint-bound verified check (no redundant check call)
    out = insert_visual_into_page(
        repo=repo,
        ledger=ledger,
        user_id="u1",
        page_id=pid,
        section_id=sec_id,
        title="滑动示例",
        block=SAMPLE_BLOCK,
        checker=spy,
    )
    assert len(spy.calls) == 2
    stored = assets.get("u1", out["asset_id"])
    assert stored is not None
    assert stored.meta.check.ok is True
    assert stored.meta.check.interactive_id == out["block_id"]
    assert stored.meta.check.probes_total == 1
    assert stored.meta.check.probes_passed == 1
    assert stored.meta.check.readings == ("滑动示例 | x | 2", "x=5：5")

    # 4. Browser unavailable fails closed on insert (never forges ok=True)
    unavail = _StubChecker(
        lambda bid, _blk: RenderCheck(
            interactive_id=bid,
            ok=False,
            detail="渲染检查不可用：chromium missing",
        )
    )
    with pytest.raises(ActionRefused) as exc_unavail:
        insert_visual_into_page(
            repo=repo,
            ledger=ledger,
            user_id="u1",
            page_id=pid,
            section_id=sec_id,
            title="无浏览器插入",
            block=SAMPLE_BLOCK,
            checker=unavail,
        )
    assert exc_unavail.value.error_code == "render_checker_unavailable"

    # 5. Real default PlaywrightChecker rejects broken block on insert and stores real check on valid block
    with pytest.raises(ActionRefused) as exc_real:
        insert_visual_into_page(
            repo=repo,
            ledger=ledger,
            user_id="u1",
            page_id=pid,
            section_id=sec_id,
            title="失灵滑块",
            block=DEAD_CONTROL_BLOCK,
        )
    assert exc_real.value.error_code == "render_failed"

    out_real = insert_visual_into_page(
        repo=repo,
        ledger=ledger,
        user_id="u1",
        page_id=pid,
        section_id=sec_id,
        title="真实检查通过",
        block=SAMPLE_BLOCK,
    )
    stored_real = assets.get("u1", out_real["asset_id"])
    assert stored_real is not None
    assert stored_real.meta.check.ok is True
    assert stored_real.meta.check.probes_total == 1
    assert stored_real.meta.check.probes_passed == 1
    assert stored_real.meta.check.readings


# ---------------------------------------------------------------------------
# 4. P1-09: visual insert idempotency & transaction recovery
# ---------------------------------------------------------------------------

def test_insert_visual_idempotent_retry_returns_original_receipt_even_with_pre_insert_versions(pool):
    repo, assets, ledger, ids, pid = _pg_env(pool)
    rec0 = repo.load("u1").state.pages[pid]
    assert rec0.page is not None
    sec_id = next(s.id for s in rec0.page.outline.sections if s.role != SectionRole.CHECK)
    pver0 = page_fingerprint(rec0)
    sver0 = section_fingerprint(rec0, sec_id)
    key = f"vis_insert:ses_lost:vis_1:{pid}"
    passing = _StubChecker(
        lambda bid, _blk: RenderCheck(interactive_id=bid, ok=True, probes_passed=1, probes_total=1)
    )

    out1 = insert_visual_into_page(
        repo=repo,
        ledger=ledger,
        user_id="u1",
        page_id=pid,
        section_id=sec_id,
        title="提交后丢响应",
        block=SAMPLE_BLOCK,
        expected_page_version=pver0,
        expected_section_version=sver0,
        idempotency_key=key,
        checker=passing,
    )
    assert assets.get("u1", out1["asset_id"]) is not None

    # Retry with the exact same pre-insert versions returns original receipt without duplicate writes
    out2 = insert_visual_into_page(
        repo=repo,
        ledger=ledger,
        user_id="u1",
        page_id=pid,
        section_id=sec_id,
        title="提交后丢响应",
        block=SAMPLE_BLOCK,
        expected_page_version=pver0,
        expected_section_version=sver0,
        idempotency_key=key,
        checker=passing,
    )
    assert out2 == out1

    body = repo.load("u1").state.pages[pid].page.texts[sec_id].body  # type: ignore[union-attr]
    assert body.count(f"asset: {out1['asset_id']}") == 1

    # Even if the section is locked AFTER commit, delayed retry still returns the committed receipt
    _set_section_pinned(repo, ids, "u1", pid, sec_id, True)
    out3 = insert_visual_into_page(
        repo=repo,
        ledger=ledger,
        user_id="u1",
        page_id=pid,
        section_id=sec_id,
        title="提交后丢响应",
        block=SAMPLE_BLOCK,
        expected_page_version=pver0,
        expected_section_version=sver0,
        idempotency_key=key,
        checker=passing,
    )
    assert out3 == out1


def test_insert_visual_idempotency_key_conflict_on_different_payload_or_user(pool):
    repo, _assets, ledger, _ids, pid = _pg_env(pool)
    rec0 = repo.load("u1").state.pages[pid]
    assert rec0.page is not None
    non_check_secs = [s.id for s in rec0.page.outline.sections if s.role != SectionRole.CHECK]
    sec_id = non_check_secs[0]
    key = f"vis_insert:ses_conflict:vis_1:{pid}"
    passing = _StubChecker(
        lambda bid, _blk: RenderCheck(interactive_id=bid, ok=True, probes_passed=1, probes_total=1)
    )

    insert_visual_into_page(
        repo=repo,
        ledger=ledger,
        user_id="u1",
        page_id=pid,
        section_id=sec_id,
        title="原图示",
        block=SAMPLE_BLOCK,
        idempotency_key=key,
        checker=passing,
    )

    # Different block with same key -> EffectConflict
    with pytest.raises(EffectConflict):
        insert_visual_into_page(
            repo=repo,
            ledger=ledger,
            user_id="u1",
            page_id=pid,
            section_id=sec_id,
            title="原图示",
            block=ALT_BLOCK,
            idempotency_key=key,
            checker=passing,
        )

    # Different title with same key -> EffectConflict
    with pytest.raises(EffectConflict):
        insert_visual_into_page(
            repo=repo,
            ledger=ledger,
            user_id="u1",
            page_id=pid,
            section_id=sec_id,
            title="换个标题",
            block=SAMPLE_BLOCK,
            idempotency_key=key,
            checker=passing,
        )

    # Different section_id with same key -> EffectConflict
    other_sec = non_check_secs[1] if len(non_check_secs) > 1 else "other_sec"
    with pytest.raises(EffectConflict):
        insert_visual_into_page(
            repo=repo,
            ledger=ledger,
            user_id="u1",
            page_id=pid,
            section_id=other_sec,
            title="原图示",
            block=SAMPLE_BLOCK,
            idempotency_key=key,
            checker=passing,
        )

    # Different user with same key -> EffectConflict (never leaks u1 receipt)
    with pytest.raises(EffectConflict):
        insert_visual_into_page(
            repo=repo,
            ledger=ledger,
            user_id="u2",
            page_id=pid,
            section_id=sec_id,
            title="原图示",
            block=SAMPLE_BLOCK,
            idempotency_key=key,
            checker=passing,
        )


def test_insert_visual_resumes_interrupted_after_propose(pool, monkeypatch):
    repo, assets, ledger, _ids, pid = _pg_env(pool)
    rec0 = repo.load("u1").state.pages[pid]
    assert rec0.page is not None
    sec_id = next(s.id for s in rec0.page.outline.sections if s.role != SectionRole.CHECK)
    key = f"vis_insert:ses_crash:vis_1:{pid}"
    passing = _StubChecker(
        lambda bid, _blk: RenderCheck(interactive_id=bid, ok=True, probes_passed=1, probes_total=1)
    )

    real_approve = ledger.approve

    def crash_once(*_args, **_kwargs):
        raise RuntimeError("simulated crash after propose")

    monkeypatch.setattr(ledger, "approve", crash_once)
    with pytest.raises(RuntimeError, match="simulated crash after propose"):
        insert_visual_into_page(
            repo=repo,
            ledger=ledger,
            user_id="u1",
            page_id=pid,
            section_id=sec_id,
            title="提案后中断",
            block=SAMPLE_BLOCK,
            idempotency_key=key,
            checker=passing,
        )

    pending = ledger.get_by_key(key)
    assert pending is not None
    assert pending.status == "approved"
    body_before = repo.load("u1").state.pages[pid].page.texts[sec_id].body  # type: ignore[union-attr]
    assert "```evoui" not in body_before

    # Restore approve and retry with the same key: resumes the exact same action_id and commits once
    monkeypatch.setattr(ledger, "approve", real_approve)
    out = insert_visual_into_page(
        repo=repo,
        ledger=ledger,
        user_id="u1",
        page_id=pid,
        section_id=sec_id,
        title="提案后中断",
        block=SAMPLE_BLOCK,
        idempotency_key=key,
        checker=passing,
    )
    assert out["action_id"] == pending.action_id
    assert assets.get("u1", out["asset_id"]) is not None
    body_after = repo.load("u1").state.pages[pid].page.texts[sec_id].body  # type: ignore[union-attr]
    assert body_after.count(f"asset: {out['asset_id']}") == 1

    # Subsequent retry returns the exact same receipt
    out_again = insert_visual_into_page(
        repo=repo,
        ledger=ledger,
        user_id="u1",
        page_id=pid,
        section_id=sec_id,
        title="提案后中断",
        block=SAMPLE_BLOCK,
        idempotency_key=key,
        checker=passing,
    )
    assert out_again == out


def test_insert_visual_unlock_retry_after_locked_and_failed_row(pool, monkeypatch):
    repo, assets, ledger, ids, pid = _pg_env(pool)
    rec0 = repo.load("u1").state.pages[pid]
    assert rec0.page is not None
    sec_id = next(s.id for s in rec0.page.outline.sections if s.role != SectionRole.CHECK)
    passing = _StubChecker(
        lambda bid, _blk: RenderCheck(interactive_id=bid, ok=True, probes_passed=1, probes_total=1)
    )

    # Path A: section locked before propose -> refused -> unlock -> retry with same key succeeds
    key_a = f"vis_insert:ses_lock_a:vis_1:{pid}"
    _set_section_pinned(repo, ids, "u1", pid, sec_id, True)
    with pytest.raises(ActionRefused) as exc_a:
        insert_visual_into_page(
            repo=repo,
            ledger=ledger,
            user_id="u1",
            page_id=pid,
            section_id=sec_id,
            title="解锁重试A",
            block=SAMPLE_BLOCK,
            idempotency_key=key_a,
            checker=passing,
        )
    assert exc_a.value.error_code == "section_locked"
    _set_section_pinned(repo, ids, "u1", pid, sec_id, False)
    out_a = insert_visual_into_page(
        repo=repo,
        ledger=ledger,
        user_id="u1",
        page_id=pid,
        section_id=sec_id,
        title="解锁重试A",
        block=SAMPLE_BLOCK,
        idempotency_key=key_a,
        checker=passing,
    )
    assert assets.get("u1", out_a["asset_id"]) is not None

    # Path B: race locks section between propose_in and approve -> ledger row becomes `failed` ->
    # retry while locked still refuses -> unlock -> retry with same key recovers & executes same row
    key_b = f"vis_insert:ses_lock_b:vis_2:{pid}"
    real_approve = ledger.approve

    def lock_then_approve(uid: str, action_id: str, **kw):
        _set_section_pinned(repo, ids, "u1", pid, sec_id, True)
        monkeypatch.setattr(ledger, "approve", real_approve)
        return real_approve(uid, action_id, **kw)

    monkeypatch.setattr(ledger, "approve", lock_then_approve)
    with pytest.raises(ActionRefused) as exc_b:
        insert_visual_into_page(
            repo=repo,
            ledger=ledger,
            user_id="u1",
            page_id=pid,
            section_id=sec_id,
            title="解锁重试B",
            block=ALT_BLOCK,
            idempotency_key=key_b,
            checker=passing,
        )
    assert exc_b.value.error_code == "section_locked"
    failed_row = ledger.get_by_key(key_b)
    assert failed_row is not None
    assert failed_row.status == "failed"

    # Retrying while still locked keeps refusing
    with pytest.raises(ActionRefused) as exc_still_locked:
        insert_visual_into_page(
            repo=repo,
            ledger=ledger,
            user_id="u1",
            page_id=pid,
            section_id=sec_id,
            title="解锁重试B",
            block=ALT_BLOCK,
            idempotency_key=key_b,
            checker=passing,
        )
    assert exc_still_locked.value.error_code == "section_locked"

    # Unlocking allows retrying with the same idempotency_key and recovers the failed row cleanly
    _set_section_pinned(repo, ids, "u1", pid, sec_id, False)
    out_b = insert_visual_into_page(
        repo=repo,
        ledger=ledger,
        user_id="u1",
        page_id=pid,
        section_id=sec_id,
        title="解锁重试B",
        block=ALT_BLOCK,
        idempotency_key=key_b,
        checker=passing,
    )
    assert out_b["action_id"] == failed_row.action_id
    assert assets.get("u1", out_b["asset_id"]) is not None
    recovered_row = ledger.get_by_key(key_b)
    assert recovered_row is not None
    assert recovered_row.status == "executed"

    # Retry after recovery returns the exact same receipt
    out_b2 = insert_visual_into_page(
        repo=repo,
        ledger=ledger,
        user_id="u1",
        page_id=pid,
        section_id=sec_id,
        title="解锁重试B",
        block=ALT_BLOCK,
        idempotency_key=key_b,
        checker=passing,
    )
    assert out_b2 == out_b


def test_insert_visual_undo_then_replay_does_not_resurrect(pool):
    repo, _assets, ledger, _ids, pid = _pg_env(pool)
    rec0 = repo.load("u1").state.pages[pid]
    assert rec0.page is not None
    sec_id = next(s.id for s in rec0.page.outline.sections if s.role != SectionRole.CHECK)
    key = f"vis_insert:ses_undo:vis_1:{pid}"
    passing = _StubChecker(
        lambda bid, _blk: RenderCheck(interactive_id=bid, ok=True, probes_passed=1, probes_total=1)
    )

    out1 = insert_visual_into_page(
        repo=repo,
        ledger=ledger,
        user_id="u1",
        page_id=pid,
        section_id=sec_id,
        title="撤销后重放",
        block=SAMPLE_BLOCK,
        idempotency_key=key,
        checker=passing,
    )
    undone = ledger.undo("u1", out1["action_id"])
    assert undone.status == "undone"

    # Replaying the exact same idempotency_key MUST NOT resurrect the undone visual
    with pytest.raises(ActionRefused) as exc_undone:
        insert_visual_into_page(
            repo=repo,
            ledger=ledger,
            user_id="u1",
            page_id=pid,
            section_id=sec_id,
            title="撤销后重放",
            block=SAMPLE_BLOCK,
            idempotency_key=key,
            checker=passing,
        )
    assert exc_undone.value.error_code == "action_undone"
    body = repo.load("u1").state.pages[pid].page.texts[sec_id].body  # type: ignore[union-attr]
    assert f"asset: {out1['asset_id']}" not in body
    row = ledger.get_by_key(key)
    assert row is not None and row.status == "undone"

    # A brand-new explicit request with a fresh key succeeds
    out_new = insert_visual_into_page(
        repo=repo,
        ledger=ledger,
        user_id="u1",
        page_id=pid,
        section_id=sec_id,
        title="撤销后重放",
        block=SAMPLE_BLOCK,
        idempotency_key=f"vis_insert:ses_undo:vis_2:{pid}",
        checker=passing,
    )
    assert out_new["action_id"] != out1["action_id"]
