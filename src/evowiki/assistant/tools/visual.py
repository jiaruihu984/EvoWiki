"""Chat-side interactive visual preview (`show_visual`) and re-checked page insertion (G4.4b).

`show_visual` is a strictly read-only tool: it compiles optional EvoUI markup or validates raw EvoUI
JSON (strict XOR), runs optional render checks, and returns a structured `VisualCard` payload for
the chat UI to mount in a dedicated sandboxed visual card OUTSIDE answer Markdown (so Markdown
DOMPurify never strips the iframe). Previewing makes ZERO writes to WikiState, PageRecord, or Vault.

When the user explicitly clicks 「插入当前页面」, `insert_visual_into_page` re-checks account
ownership, page existence & non-trashed state, written body, target section existence, non-check
role, non-locked (`pinned`) status, and optional expected page/section versions, then commits
through the existing transactional `page_practice` ledger + `DeepPracticeWriter` path (atomic
asset + `PageSaved` + undoable action row).
"""

from __future__ import annotations

import hashlib
import threading
import uuid
import weakref
from collections import OrderedDict
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from evowiki.actions.ledger import (
    ActionChanged,
    ActionLedger,
    ActionRefused,
    ActionRow,
    NotDecidable,
    can_undo,
)
from evowiki.agent.effects import EffectConflict, payload_hash
from evowiki.agent.tool_helpers import fail, run_guarded, spec
from evowiki.agent.tools import ToolContext, ToolResult, VisualCard
from evowiki.bot.practice import (
    NOT_WRITTEN,
    PAGE_GONE,
    SECTION_LOCKED,
    PracticeDraft,
)
from evowiki.deep.contracts import BlockChecker, RenderCheck
from evowiki.deep.evoui import block_json
from evowiki.deep.evoui.contracts import MAX_FALLBACK_CHARS, EvoUIBlock
from evowiki.deep.evoui.markup import MarkupError, compile_markup
from evowiki.deep.evoui.validate import validate as validate_block
from evowiki.deep.render import PlaywrightChecker
from evowiki.deep.tools import check_text
from evowiki.goals.contracts import SectionRole
from evowiki.store import bot as action_store
from evowiki.wikiapp.page_version import page_fingerprint, same_page, section_fingerprint
from evowiki.wikiapp.repo import Repo

MAX_ERRORS = 8
_CHECK_CACHE_MAX = 256
_CHECKER_UNAVAILABLE_MARKER = "渲染检查不可用"

_DEFAULT_CHECKER_LOCK = threading.Lock()
_DEFAULT_CHECKER: PlaywrightChecker | None = None

_CHECK_CACHE_LOCK = threading.Lock()
# Maps (id(checker), content_fingerprint) -> (weakref_to_checker, RenderCheck)
_VERIFIED_CHECKS: OrderedDict[tuple[int, str], tuple[weakref.ReferenceType[Any], RenderCheck]] = OrderedDict()


def default_visual_checker() -> BlockChecker:
    """Process-wide default headless-browser checker (lazy: Chromium starts on first check)."""
    global _DEFAULT_CHECKER
    with _DEFAULT_CHECKER_LOCK:
        if _DEFAULT_CHECKER is None:
            _DEFAULT_CHECKER = PlaywrightChecker()
        return _DEFAULT_CHECKER


def block_fingerprint(block: EvoUIBlock) -> str:
    """Canonical SHA-256 fingerprint of a validated EvoUIBlock (preserves `derived` key order)."""
    return hashlib.sha256(block_json(block).encode("utf-8")).hexdigest()


def _is_checker_unavailable(chk: RenderCheck) -> bool:
    return _CHECKER_UNAVAILABLE_MARKER in (chk.detail or "")


def _cache_verified_check(checker: BlockChecker, content_fp: str, chk: RenderCheck) -> None:
    if not chk.ok:
        return
    try:
        ref = weakref.ref(checker)
    except TypeError:
        return
    key = (id(checker), content_fp)
    with _CHECK_CACHE_LOCK:
        _VERIFIED_CHECKS[key] = (ref, chk)
        _VERIFIED_CHECKS.move_to_end(key)
        while len(_VERIFIED_CHECKS) > _CHECK_CACHE_MAX:
            _VERIFIED_CHECKS.popitem(last=False)


def _lookup_verified_check(
    checker: BlockChecker, content_fp: str, target_block_id: str
) -> RenderCheck | None:
    key = (id(checker), content_fp)
    with _CHECK_CACHE_LOCK:
        entry = _VERIFIED_CHECKS.get(key)
        if entry is None:
            return None
        ref, chk = entry
        if ref() is not checker or not chk.ok:
            _VERIFIED_CHECKS.pop(key, None)
            return None
        _VERIFIED_CHECKS.move_to_end(key)
        return chk.model_copy(update={"interactive_id": target_block_id})


def _run_block_check(checker: BlockChecker, block_id: str, validated: EvoUIBlock) -> RenderCheck:
    try:
        chk = checker.check_block(block_id, validated)
    except Exception as exc:  # noqa: BLE001 - fail closed, never forge ok=True
        return RenderCheck(
            interactive_id=block_id,
            ok=False,
            detail=f"{_CHECKER_UNAVAILABLE_MARKER}：{exc}"[:1000],
        )
    if chk.interactive_id != block_id:
        chk = chk.model_copy(update={"interactive_id": block_id})
    return chk


def _verify_visual_block(
    checker: BlockChecker,
    block_id: str,
    validated: EvoUIBlock,
    *,
    allow_cache: bool,
) -> tuple[RenderCheck, str]:
    fp = block_fingerprint(validated)
    if allow_cache:
        cached = _lookup_verified_check(checker, fp, block_id)
        if cached is not None:
            return cached, fp
    chk = _run_block_check(checker, block_id, validated)
    if chk.ok:
        _cache_verified_check(checker, fp, chk)
    return chk, fp


def _visual_block_id(
    user_id: str, page_id: str, section_id: str, idempotency_key: str | None
) -> str:
    if not idempotency_key:
        return f"visual-{uuid.uuid4().hex[:12]}"
    digest = hashlib.sha256(
        f"{user_id}\0{page_id}\0{section_id}\0{idempotency_key}".encode()
    ).hexdigest()[:12]
    return f"visual-{digest}"


def _receipt_from_row(row: ActionRow) -> dict[str, Any]:
    content = row.content or {}
    draft_data = content.get("draft") if isinstance(content.get("draft"), dict) else {}
    undo_block = (row.undo or {}).get("block") if isinstance(row.undo, dict) else {}
    if not isinstance(undo_block, dict):
        undo_block = {}
    result = row.result if isinstance(row.result, dict) else {}
    return {
        "page_id": str(row.page_id or content.get("page_id") or draft_data.get("page_id") or ""),
        "section_id": str(undo_block.get("section_id") or draft_data.get("section_id") or ""),
        "block_id": str(result.get("block_id") or draft_data.get("block_id") or ""),
        "asset_id": str(undo_block.get("asset_id") or ""),
        "action_id": row.action_id,
        "can_undo": can_undo(row),
    }


def _refused_from_row(row: ActionRow) -> ActionRefused:
    err = (row.result or {}).get("error") if isinstance(row.result, dict) else None
    code = str(err.get("code") or "action_refused") if isinstance(err, dict) else "action_refused"
    stale = code == "page_changed"
    params = err.get("params") if isinstance(err, dict) and isinstance(err.get("params"), dict) else None
    public_message = (
        err.get("message") if isinstance(err, dict) and isinstance(err.get("message"), str) else None
    )
    return ActionRefused(
        row.detail or "插入失败，请重试",
        stale=stale,
        code=code,
        params=params,
        public_message=public_message,
    )


def _matches_business_inputs(
    row: ActionRow,
    *,
    user_id: str,
    page_id: str,
    section_id: str | None,
    title: str,
    validated: EvoUIBlock,
    content_fp: str,
) -> bool:
    if row.user_id != user_id:
        return False
    if row.kind != "page_practice" or row.source != "assistant":
        return False
    content = row.content or {}
    if content.get("kind") != "interactive":
        return False
    if row.page_id != page_id or content.get("page_id") != page_id:
        return False
    expected_covers = (title or validated.title)[:120]
    if content.get("covers") != expected_covers:
        return False
    draft_data = content.get("draft")
    if not isinstance(draft_data, dict):
        return False
    if draft_data.get("page_id") != page_id:
        return False
    if "requested_section_id" in content:
        if content.get("requested_section_id") != section_id:
            return False
    elif section_id is not None and draft_data.get("section_id") != section_id:
        return False
    if section_id is not None and draft_data.get("section_id") != section_id:
        return False
    existing_block = draft_data.get("block")
    if not isinstance(existing_block, str) or existing_block != block_json(validated):
        return False
    stored_fp = content.get("content_fingerprint")
    return not (stored_fp is not None and stored_fp != content_fp)


def _approve_or_resolve(ledger: ActionLedger, user_id: str, row: ActionRow) -> dict[str, Any]:
    try:
        executed = ledger.approve(user_id, row.action_id, expected_hash=row.content_hash)
    except (ActionChanged, NotDecidable) as exc:
        latest = ledger.get(user_id, row.action_id)
        if latest is not None:
            if latest.status == "executed":
                return _receipt_from_row(latest)
            if latest.status == "undone":
                raise ActionRefused("该图示已撤销，如需重新插入请重新发起", code="action_undone") from exc
            if latest.status == "rejected":
                raise ActionRefused("该图示插入请求已取消，如需重新插入请重新发起", code="action_rejected") from exc
        raise ActionRefused(str(exc) or "插入失败，请重试") from exc
    if executed.status == "executed":
        return _receipt_from_row(executed)
    raise _refused_from_row(executed)


class ShowVisualArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: str = Field(min_length=1, max_length=120, description="互动图示标题")
    question: str = Field(default="", max_length=200, description="这张图帮学习者看懂什么问题")
    fallback: str = Field(default="", max_length=MAX_FALLBACK_CHARS, description="无法交互时的文字回退说明")
    markup: str = Field(min_length=1, max_length=20000, description="图的标记源码，写法见 interact/evoui")
    page_id: str | None = Field(default=None, max_length=200, description="建议插到哪一页（页面 id）；省略=他现在打开的页")
    section_id: str | None = Field(default=None, max_length=200, description="建议插到哪一段后面（read_page 大纲里的段 id）；省略=不指定")


_INTERACTIVE_OR_VISUAL_KINDS = frozenset({
    "slider", "input", "choice", "select", "toggle", "checkbox", "button",
    "chart", "plot", "svg", "table", "timeline", "deep-dive",
    "quiz", "flashcards", "reveal", "player", "sentence", "pager", "route", "app", "timer",
})


def _has_visual_or_control(node: Any) -> bool:
    if isinstance(node, dict):
        kind = node.get("kind")
        if isinstance(kind, str) and kind in _INTERACTIVE_OR_VISUAL_KINDS:
            return True
        if node.get("click") or node.get("drag"):
            return True
        for key in ("children", "then", "else"):
            val = node.get(key)
            if isinstance(val, list) and any(_has_visual_or_control(c) for c in val):
                return True
            if isinstance(val, dict) and _has_visual_or_control(val):
                return True
    elif isinstance(node, list):
        return any(_has_visual_or_control(c) for c in node)
    return False


class ShowVisualTool:
    """Renders an interactive EvoUI visual card directly inside the chat without touching any page."""

    def __init__(self, checker: BlockChecker | None = None):
        self._checker: BlockChecker = checker if checker is not None else default_visual_checker()
        self.spec = spec(
            "show_visual",
            "在聊天中直接展示一张可操作的 EvoUI 互动图示预览卡片（不会改动任何 Wiki 页面）。"
            "用户可在聊天里直接操作，并可手动点击「插入当前页面」将它加入页面。"
            "他要在聊天里动手看一个过程或关系时用。先用 read_ref 读 interact/evoui 的写法。"
            "他要把图画进某一节用 illustrate_section，一句话或一个公式能说清的直接回答。",
            ShowVisualArgs,
            "read",
            "read",
        )

    def run(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        return run_guarded(ShowVisualArgs, args, lambda a: self._run(a, ctx))

    def _run(self, a: ShowVisualArgs, ctx: ToolContext) -> ToolResult:
        try:
            block_data = compile_markup(
                a.markup,
                title=a.title[:120],
                question=(a.question or a.title)[:200],
                fallback=(a.fallback or a.title)[:MAX_FALLBACK_CHARS],
            )
        except MarkupError as exc:
            return fail(f"图示标记编译失败：{exc}")
        problems = validate_block(block_data)
        if problems:
            more = f"（还有 {len(problems) - MAX_ERRORS} 处）" if len(problems) > MAX_ERRORS else ""
            return fail(f"图示块不合法：{'；'.join(problems[:MAX_ERRORS])}{more}")
        try:
            validated = EvoUIBlock.model_validate(block_data)
        except Exception as exc:  # noqa: BLE001
            return fail(f"图示块结构不合法：{exc}")

        if not validated.state and not _has_visual_or_control(validated.body):
            return fail(
                "图示块仅包含纯静态文字，缺少交互控件（如 slider/choice/button）或可视化节点（svg/plot/chart/table）。"
                "请先调用 read_ref(\"interact/evoui\") 查看 EvoUI 写法后再提交。"
            )

        visual_id = f"vis_{uuid.uuid4().hex[:16]}"
        chk, content_fp = _verify_visual_block(
            self._checker, visual_id, validated, allow_cache=False
        )
        if not chk.ok:
            static_text = (validated.fallback or a.fallback or validated.title).strip()
            detail_text = check_text(chk)[:800]
            if _is_checker_unavailable(chk):
                return ToolResult(
                    content=(
                        f"渲染检查不可用，未能验证互动图示《{validated.title}》，"
                        f"已降级为静态说明（未展示互动卡片）：\n{static_text}\n\n检查详情：{detail_text}"
                    ),
                    error="render_checker_unavailable",
                    data={
                        "content_fingerprint": content_fp,
                        "render_ok": False,
                        "checker_unavailable": True,
                        "static_fallback": static_text,
                    },
                )
            return ToolResult(
                content=(
                    f"图示渲染检查未通过，未展示互动卡片。请修正图示或改用以下静态文字说明：\n"
                    f"{static_text}\n\n检查详情：{detail_text}"
                ),
                error=f"图示渲染检查未通过：{detail_text[:260]}",
                data={
                    "content_fingerprint": content_fp,
                    "render_ok": False,
                    "static_fallback": static_text,
                },
            )

        card = VisualCard(
            visual_id=visual_id,
            title=validated.title,
            block=validated.model_dump(mode="json"),
            fallback=validated.fallback,
            page_id=a.page_id or ctx.page_id,
            section_id=a.section_id,
        )
        return ToolResult(
            content=(
                f"已在聊天中展示互动图示预览《{card.title}》（{card.visual_id}）。"
                "该预览未改动任何页面；用户如需保留，可点击卡片上的「插入当前页面」。"
            ),
            summary=card.title[:80],
            visual=card,
            data={"content_fingerprint": content_fp, "render_ok": True},
        )


def insert_visual_into_page(
    *,
    repo: Repo,
    ledger: ActionLedger,
    user_id: str,
    page_id: str,
    section_id: str | None,
    title: str,
    block: dict[str, Any],
    expected_page_version: str | None = None,
    expected_section_version: str | None = None,
    idempotency_key: str | None = None,
    checker: BlockChecker | None = None,
) -> dict[str, Any]:
    """Re-check page/section/lock/version/block invariants and real render check, then insert a
    chat visual into a page through the transactional, undoable `page_practice` ledger path.

    Raises `ActionRefused` (mapped to HTTP 409) when the page is missing/trashed/unwritten, the
    target section is missing/check/locked, the expected version no longer matches, the block fails
    EvoUI validation or real render check, or the action was previously undone/rejected.
    Raises `EffectConflict` when `idempotency_key` is reused with different user/target/content.
    """
    problems = validate_block(block)
    if problems:
        raise ActionRefused(f"图示块校验未通过，未插入：{'；'.join(problems[:MAX_ERRORS])}")
    try:
        validated = EvoUIBlock.model_validate(block)
    except Exception as exc:
        raise ActionRefused(f"图示块格式无效，未插入：{exc}") from exc

    content_fp = block_fingerprint(validated)
    canonical_block = block_json(validated)

    def handle_existing_terminal(row: ActionRow) -> dict[str, Any] | None:
        if not _matches_business_inputs(
            row,
            user_id=user_id,
            page_id=page_id,
            section_id=section_id,
            title=title,
            validated=validated,
            content_fp=content_fp,
        ):
            raise EffectConflict(
                f"idempotency key {idempotency_key!r} was used for a different action"
            )
        if row.status == "executed":
            return _receipt_from_row(row)
        if row.status == "undone":
            raise ActionRefused("该图示已撤销，如需重新插入请重新发起", code="action_undone")
        if row.status == "rejected":
            raise ActionRefused("该图示插入请求已取消，如需重新插入请重新发起", code="action_rejected")
        return None

    existing: ActionRow | None = None
    if idempotency_key:
        existing = ledger.get_by_key(idempotency_key)
        if existing is not None:
            receipt = handle_existing_terminal(existing)
            if receipt is not None:
                return receipt

    snap = repo.load(user_id)
    rec = snap.state.pages.get(page_id)
    if rec is None or page_id in getattr(snap.state, "trashed_pages", ()):
        raise ActionRefused(PAGE_GONE)
    if rec.page is None or not rec.has_body:
        raise ActionRefused(NOT_WRITTEN)

    cur_page_ver = page_fingerprint(rec)
    if expected_page_version is not None and not same_page(rec, expected_page_version):
        raise ActionRefused("该页面在你预览后已发生变化，请刷新后再插入", stale=True)

    target_section_id = section_id
    if target_section_id is None and existing is not None and existing.status in ("proposed", "approved"):
        draft_sec = (existing.content.get("draft") or {}).get("section_id")
        if isinstance(draft_sec, str) and draft_sec:
            target_section_id = draft_sec

    sec = None
    if target_section_id:
        sec = next((s for s in rec.page.outline.sections if s.id == target_section_id), None)
        if sec is None:
            raise ActionRefused("目标段落已不存在，请刷新页面后重试", stale=True)
    else:
        for candidate in rec.page.outline.sections:
            if candidate.role == SectionRole.CHECK:
                continue
            state_fn = getattr(rec.page, "state", None)
            if callable(state_fn) and state_fn(candidate.id).pinned:
                continue
            sec = candidate
            break
        if sec is None:
            raise ActionRefused("该页面没有可插入的非锁定正文段落", code="section_locked")

    if sec.role == SectionRole.CHECK:
        raise ActionRefused("不能把互动图示插入确认题段落")
    state_fn = getattr(rec.page, "state", None)
    if callable(state_fn) and state_fn(sec.id).pinned:
        raise ActionRefused(SECTION_LOCKED, code="section_locked")

    cur_sec_ver = section_fingerprint(rec, sec.id)
    if expected_section_version is not None and cur_sec_ver != expected_section_version:
        raise ActionRefused("目标段落在你预览后已发生变化，请刷新后再插入", stale=True)

    effective_checker = checker if checker is not None else default_visual_checker()
    block_id = _visual_block_id(user_id, page_id, sec.id, idempotency_key)
    if existing is not None and existing.status in ("proposed", "approved"):
        existing_bid = (existing.content.get("draft") or {}).get("block_id")
        if isinstance(existing_bid, str) and existing_bid:
            block_id = existing_bid

    verified_check, _ = _verify_visual_block(
        effective_checker, block_id, validated, allow_cache=True
    )
    if not verified_check.ok:
        detail_text = check_text(verified_check)[:500]
        if _is_checker_unavailable(verified_check):
            raise ActionRefused(
                f"渲染检查不可用，无法验证并插入互动图示，请改用静态说明：{detail_text}",
                code="render_checker_unavailable",
            )
        raise ActionRefused(
            f"图示渲染检查未通过，未插入：{detail_text}",
            code="render_failed",
        )

    if existing is not None and existing.status in ("proposed", "approved"):
        try:
            existing_draft = PracticeDraft.model_validate(existing.content.get("draft"))
        except Exception as exc:
            raise ActionRefused("无法读取该图示草稿，未插入") from exc
        if not existing_draft.check.ok:
            raise ActionRefused("图示渲染检查未通过，未插入", code="render_failed")
        return _approve_or_resolve(ledger, user_id, existing)

    draft = PracticeDraft(
        page_id=page_id,
        base_version=cur_page_ver,
        section_id=sec.id,
        section_heading=sec.heading,
        section_version=cur_sec_ver,
        why=(title or validated.title)[:200],
        block_id=block_id,
        block=canonical_block,
        check=verified_check,
    )
    content = {
        "page_id": page_id,
        "kind": "interactive",
        "covers": (title or validated.title)[:120],
        "requested_section_id": section_id,
        "content_fingerprint": content_fp,
        "draft": draft.model_dump(mode="json"),
    }

    if existing is not None and existing.status == "failed":
        with ledger._pool.connection() as conn, conn.transaction():
            locked = action_store.lock_action(conn, existing.action_id)
            if locked is None:
                raise ActionRefused("插入失败，请重试")
            receipt = handle_existing_terminal(locked)
            if receipt is not None:
                return receipt
            if locked.status == "failed":
                action_store.set_action_redrafted(
                    conn,
                    locked.action_id,
                    content,
                    payload_hash(content),
                    cur_page_ver,
                )
                row = action_store.get_action(conn, locked.action_id)
                if row is None:
                    raise ActionRefused("插入失败，请重试")
            else:
                row = locked
        return _approve_or_resolve(ledger, user_id, row)

    key = idempotency_key or f"visual_insert:{user_id}:{page_id}:{sec.id}:{uuid.uuid4().hex[:12]}"
    try:
        with ledger._pool.connection() as conn, conn.transaction():
            row = ledger.propose_in(
                conn,
                user_id,
                kind="page_practice",
                scope="page_body",
                source="assistant",
                summary=f"为「{rec.title}」插入互动图示《{(title or validated.title)[:60]}》"[:200],
                why="用户从聊天预览卡片确认插入互动图示",
                content=content,
                key=key,
                page_id=page_id,
                page_version=cur_page_ver,
                approved_now=True,
                level="auto_undo",
            )
    except EffectConflict:
        if idempotency_key:
            raced = ledger.get_by_key(idempotency_key)
            if raced is not None:
                receipt = handle_existing_terminal(raced)
                if receipt is not None:
                    return receipt
                if raced.status in ("proposed", "approved"):
                    return _approve_or_resolve(ledger, user_id, raced)
                if raced.status == "failed":
                    raise _refused_from_row(raced)
        raise

    return _approve_or_resolve(ledger, user_id, row)
