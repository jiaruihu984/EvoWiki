"""Canonical Markdown memory grammar, `user_pinned` protection, budget enforcement, and
crash-safe atomic Vault file IO.

Every memory file (`MEMORY.md` or `topics/<slug>.md`) supports two explicit regions:
  <!-- user_pinned:start -->
... verbatim user-locked lines; automated actors may NEVER modify, reorder, or truncate...
  <!-- user_pinned:end -->

  <!-- auto_dreamed:start -->
... AutoDream-managed summary lines...
  <!-- auto_dreamed:end -->

Security & safety invariant:
- `guard_write(..., actor="autodream")` raises `PinnedRegionProtectedError` if ANY `user_pinned`
  region is modified, removed, or truncated, OR if markers were manually removed by the user and
  non-`auto_dreamed` text would be altered (fail closed).
- Budget caps (<= 30 items / <= 800 tokens injected, <= 200 lines `MEMORY.md`, <= 150 lines
  `topics/<slug>.md`) trim ONLY `auto_dreamed` lines on write; if `user_pinned` itself exceeds
  injection limits, the file stays untouched verbatim, `InjectionView` marks the uninjected range,
  and produces a non-destructive merge suggestion diff.
"""

from __future__ import annotations

import difflib
import hashlib
import re
from dataclasses import dataclass
from typing import Any

from evowiki.contracts.memory import (
    MAX_INJECT_ITEMS,
    MAX_INJECT_TOKENS,
    MAX_MEMORY_LINES,
    MAX_TOPIC_LINES,
    MemoryActor,
    PinnedRegionProtectedError,
)

PINNED_START = "<!-- user_pinned:start -->"
PINNED_END = "<!-- user_pinned:end -->"
AUTO_START = "<!-- auto_dreamed:start -->"
AUTO_END = "<!-- auto_dreamed:end -->"
_REGION_MARKERS = (PINNED_START, PINNED_END, AUTO_START, AUTO_END)
_REGION_MARKER_LIKE_RE = re.compile(
    r"<!--\s*(?:user_pinned|auto_dreamed)\b[^\r\n]*?(?:-->|(?=\r|\n|$))"
    r"|(?:user_pinned|auto_dreamed)\s*:\s*(?:start|end)\s*-->",
    re.IGNORECASE,
)
_SID_TAG_RE = re.compile(r"\s*<!--\s*sid:([A-Za-z0-9_.:-]+)\s*-->\s*")
_SAFE_SID_RE = re.compile(r"[^A-Za-z0-9_.:-]+")


def _contains_region_marker(text: str) -> bool:
    return any(tok in text for tok in _REGION_MARKERS) or bool(_REGION_MARKER_LIKE_RE.search(text))


def strip_entry_provenance(text: str) -> str:
    """Remove trailing/inline `<!-- sid:... -->` session provenance comments from memory text."""
    if "<!--" not in text:
        return text
    lines = [_SID_TAG_RE.sub("", ln).rstrip() for ln in text.replace("\r\n", "\n").splitlines()]
    return "\n".join(lines)


def tag_entry_session(entry: str, session_id: str | None) -> str:
    """Attach a non-intrusive `<!-- sid:<session_id> -->` provenance comment to the first line of
    a formatted memory entry so session deletion can erase it precisely."""
    if not session_id:
        return entry
    safe = _SAFE_SID_RE.sub("", session_id.strip())[:120]
    if not safe:
        return entry
    norm = entry.replace("\r\n", "\n").replace("\r", "\n")
    lines = norm.splitlines()
    if not lines:
        return entry
    first = _SID_TAG_RE.sub("", lines[0]).rstrip()
    lines[0] = f"{first} <!-- sid:{safe} -->"
    return "\n".join(lines)


def extract_entry_sessions(text: str) -> list[str]:
    """Return unique ordered session IDs referenced by `<!-- sid:... -->` comments in `text`."""
    if "<!--" not in text:
        return []
    return list(dict.fromkeys(_SID_TAG_RE.findall(text)))


@dataclass(frozen=True)
class MergeDiff:
    """Structured non-destructive deduplication / merge suggestion when a memory file exceeds limits."""

    proposed_content: str
    diff: str
    current_lines: int
    max_lines: int
    pinned_entries: int
    max_pinned_entries: int | None
    pinned_tokens: int
    max_pinned_tokens: int | None

    def to_dict(self) -> dict[str, Any]:
        return {
            "proposed_content": self.proposed_content,
            "diff": self.diff,
            "current_lines": self.current_lines,
            "max_lines": self.max_lines,
            "pinned_entries": self.pinned_entries,
            "max_pinned_entries": self.max_pinned_entries,
            "pinned_tokens": self.pinned_tokens,
            "max_pinned_tokens": self.max_pinned_tokens,
        }


class MemoryCapacityError(ValueError):
    """Raised when writing or appending a memory entry would exceed entry, token, or line limits
    without silently dropping or truncating `user_pinned` entries."""

    def __init__(
        self,
        *,
        slug: str,
        current_lines: int,
        required_lines: int,
        max_lines: int,
        reason: str = "max_lines",
        pinned_entries: int = 0,
        max_pinned_entries: int | None = None,
        pinned_tokens: int = 0,
        max_pinned_tokens: int | None = None,
        merge_diff: MergeDiff | None = None,
    ) -> None:
        self.slug = slug
        self.current_lines = current_lines
        self.required_lines = required_lines
        self.max_lines = max_lines
        self.reason = reason
        self.pinned_entries = pinned_entries
        self.max_pinned_entries = max_pinned_entries
        self.pinned_tokens = pinned_tokens
        self.max_pinned_tokens = max_pinned_tokens
        self.merge_diff = merge_diff
        if reason == "pinned_entries" and max_pinned_entries is not None:
            msg = (
                f"记忆文件 {slug} 的 user_pinned 条目数已超限"
                f"（当前/写入后 {pinned_entries} 条，上限 {max_pinned_entries} 条）"
            )
        elif reason == "pinned_tokens" and max_pinned_tokens is not None:
            msg = (
                f"记忆文件 {slug} 的 user_pinned token 数已超限"
                f"（当前/写入后 {pinned_tokens} tokens，上限 {max_pinned_tokens} tokens）"
            )
        else:
            msg = (
                f"记忆文件 {slug} 已达行数上限"
                f"（当前 {current_lines} 行，写入后需 {required_lines} 行，上限 {max_lines} 行）"
            )
        super().__init__(msg)


@dataclass(frozen=True)
class AppendMemoryResult:
    content: str
    changed: bool
    already_present: bool

_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
_CJK_RE = re.compile(r"[\u4e00-\u9fff\u3000-\u303f\uff00-\uffef]")


def normalize_slug(raw: str) -> str:
    """Validate/normalize a topic slug or 'MEMORY' for the root index file."""
    cleaned = raw.strip()
    if cleaned == "MEMORY":
        return "MEMORY"
    lowered = re.sub(r"[^a-z0-9_-]+", "-", cleaned.lower()).strip("-_")
    if not lowered or not _SLUG_RE.match(lowered):
        raise ValueError(f"非法的记忆主题标识：{raw!r}")
    return lowered[:64]


def content_sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def estimate_tokens(text: str) -> int:
    """Fast deterministic CJK-aware token estimate (1 CJK char ≈ 1 token, ASCII ≈ 4 chars/token)."""
    if not text:
        return 0
    cjk = len(_CJK_RE.findall(text))
    other = len(text) - cjk
    return cjk + (other + 3) // 4


@dataclass(frozen=True)
class ParsedMemoryDoc:
    raw: str
    pinned_blocks: tuple[str, ...]
    auto_blocks: tuple[str, ...]
    outside_auto: str
    has_pinned_markers: bool
    has_auto_markers: bool
    malformed: bool


def _scan_regions(text: str) -> tuple[tuple[str, ...], tuple[str, ...], bool, bool, bool]:
    """Scan all region markers in order and detect unclosed, stray, nested, overlapping, or
    partial/non-canonical markers.
    Returns (pinned_blocks, auto_blocks, has_pinned_markers, has_auto_markers, malformed)."""
    pinned_blocks: list[str] = []
    auto_blocks: list[str] = []
    has_pinned = False
    has_auto = False
    malformed = False
    open_kind: str | None = None
    open_content_start = 0

    for m in _REGION_MARKER_LIKE_RE.finditer(text):
        tok = m.group(0)
        if tok == PINNED_START:
            has_pinned = True
            if open_kind is not None:
                malformed = True
            else:
                open_kind = "pinned"
                open_content_start = m.end()
        elif tok == PINNED_END:
            has_pinned = True
            if open_kind == "pinned":
                pinned_blocks.append(text[open_content_start:m.start()])
                open_kind = None
            else:
                malformed = True
        elif tok == AUTO_START:
            has_auto = True
            if open_kind is not None:
                malformed = True
            else:
                open_kind = "auto"
                open_content_start = m.end()
        elif tok == AUTO_END:
            has_auto = True
            if open_kind == "auto":
                auto_blocks.append(text[open_content_start:m.start()])
                open_kind = None
            else:
                malformed = True
        else:
            malformed = True
            lower = tok.lower()
            if "user_pinned" in lower:
                has_pinned = True
            if "auto_dreamed" in lower:
                has_auto = True

    if open_kind is not None:
        malformed = True

    return tuple(pinned_blocks), tuple(auto_blocks), has_pinned, has_auto, malformed


def _strip_regions(text: str, start_tok: str, end_tok: str) -> str:
    """Return everything outside `start_tok...end_tok` pairs."""
    out: list[str] = []
    pos = 0
    while True:
        s = text.find(start_tok, pos)
        if s == -1:
            out.append(text[pos:])
            break
        e = text.find(end_tok, s + len(start_tok))
        if e == -1:
            out.append(text[pos:])
            break
        out.append(text[pos:s])
        pos = e + len(end_tok)
    return "".join(out)


def _strip_auto_regions(text: str) -> str:
    """Return everything outside `<!-- auto_dreamed:start -->...<!-- auto_dreamed:end -->`."""
    return _strip_regions(text, AUTO_START, AUTO_END)


def parse_memory_doc(content: str) -> ParsedMemoryDoc:
    text = content.replace("\r\n", "\n")
    pinned, auto, has_pin, has_auto, malformed = _scan_regions(text)
    return ParsedMemoryDoc(
        raw=text,
        pinned_blocks=pinned,
        auto_blocks=auto,
        outside_auto=_strip_auto_regions(text),
        has_pinned_markers=has_pin,
        has_auto_markers=has_auto,
        malformed=malformed,
    )


def render_memory_doc(title: str, *, user_pinned: str = "", auto_dreamed: str = "") -> str:
    """Render a canonical MEMORY.md / topic.md document with explicit protected regions."""
    pin_body = user_pinned.replace("\r\n", "\n").strip("\n")
    auto_body = auto_dreamed.replace("\r\n", "\n").strip("\n")
    parts = [f"# {title.strip() or '记忆'}", ""]
    parts.append(PINNED_START)
    if pin_body:
        parts.append(pin_body)
    parts.append(PINNED_END)
    parts.append("")
    parts.append(AUTO_START)
    if auto_body:
        parts.append(auto_body)
    parts.append(AUTO_END)
    return "\n".join(parts) + "\n"


def guard_write(
    *,
    existing: str | None,
    candidate: str,
    actor: MemoryActor,
    slug: str | None = None,
    max_lines: int | None = None,
) -> str:
    """Validate that `actor` is allowed to write `candidate` over `existing`.

    For `actor == "autodream"`:
    - Candidate must not have malformed markers.
    - Every `user_pinned` block present in `existing` MUST remain byte-for-byte identical in
      `candidate`.
    - All text outside `auto_dreamed` regions in `existing` (including user text whose markers
      were manually removed!) MUST remain verbatim intact.
    - When `slug` or `max_lines` is supplied, total line count may not exceed budget (unless
      existing content already exceeded it and candidate does not increase lines).

    For `actor == "user"` when `slug` is supplied:
    - Enforces `MEMORY.md` (`<=30` pinned entries / `<=800` pinned tokens / `<=200` lines) and
      `topic.md` (`<=150` lines). Compresses `auto_dreamed` first when possible; raises
      `MemoryCapacityError` with a structured `merge_diff` when `user_pinned` itself exceeds limits.
    """
    norm_cand = candidate.replace("\r\n", "\n")
    if actor == "user":
        if slug is not None:
            return enforce_memory_limits(norm_cand, slug=slug, max_lines=max_lines, compress_auto=True)
        return norm_cand
    if actor != "autodream":
        return norm_cand

    cand = parse_memory_doc(norm_cand)
    if cand.malformed:
        raise PinnedRegionProtectedError(
            "AutoDream 写入包含损坏、嵌套或残缺的记忆区域标记，已拒绝；"
            "请仅使用配对的 <!-- user_pinned:start -->...<!-- user_pinned:end --> "
            "与 <!-- auto_dreamed:start -->...<!-- auto_dreamed:end --> 标记"
        )

    if existing is None:
        if len(cand.pinned_blocks) > 1 or len(cand.auto_blocks) > 1:
            raise PinnedRegionProtectedError("AutoDream 新建记忆文件时禁止包含重复的区域标记")
        if any(b.strip() for b in cand.pinned_blocks):
            raise PinnedRegionProtectedError("AutoDream 不能新建包含 user_pinned 内容的区域")
        outside_without_pinned = _strip_regions(cand.outside_auto, PINNED_START, PINNED_END)
        non_blank = [ln.strip() for ln in outside_without_pinned.splitlines() if ln.strip()]
        if len(non_blank) > 1 or any(not ln.startswith("#") for ln in non_blank):
            raise PinnedRegionProtectedError(
                "AutoDream 新建记忆文件时 auto_dreamed 区域之外仅允许标题与空白，禁止写入其他正文"
            )
    else:
        old = parse_memory_doc(existing)
        if old.malformed:
            raise PinnedRegionProtectedError(
                "原记忆文件区域标记不完整或存在嵌套/残缺标记，AutoDream 已拒绝自动写入以保护用户原文；"
                "请在记忆设置或 Vault 文件中手动修复配对的区域标记后重试"
            )

        if len(cand.auto_blocks) > max(1, len(old.auto_blocks)):
            raise PinnedRegionProtectedError("AutoDream 禁止新增重复的 auto_dreamed 区域标记")

        if old.has_pinned_markers and (not cand.has_pinned_markers or cand.pinned_blocks != old.pinned_blocks):
            raise PinnedRegionProtectedError("AutoDream 禁止修改、删除或重排 user_pinned 锁定区域")

        # Even if user manually deleted markers or file had no text outside auto_dreamed,
        # protect all non-auto_dreamed text verbatim!
        if cand.outside_auto.strip() != old.outside_auto.strip():
            raise PinnedRegionProtectedError("AutoDream 只能更新 auto_dreamed 区域，禁止改动用户正文或锁定内容")

    if slug is not None or max_lines is not None:
        eff_slug = slug or "MEMORY"
        budget = max_lines if max_lines is not None else max_lines_for(eff_slug)
        cand_lines = len(norm_cand.splitlines())
        existing_lines = len(existing.replace("\r\n", "\n").splitlines()) if existing is not None else 0
        if cand_lines > budget and cand_lines > existing_lines:
            md = build_merge_diff(norm_cand, slug=eff_slug, max_lines=budget)
            raise MemoryCapacityError(
                slug=eff_slug,
                current_lines=existing_lines,
                required_lines=cand_lines,
                max_lines=budget,
                reason="max_lines",
                pinned_entries=md.pinned_entries,
                max_pinned_entries=md.max_pinned_entries,
                pinned_tokens=md.pinned_tokens,
                max_pinned_tokens=md.max_pinned_tokens,
                merge_diff=md,
            )

    return norm_cand


def apply_autodream_patch(
    existing: str | None,
    *,
    title: str,
    new_auto_dreamed: str,
    max_lines: int = MAX_MEMORY_LINES,
) -> str:
    """Safely update ONLY the `auto_dreamed` block while keeping `user_pinned` / user text verbatim.
    If the total line count would exceed `max_lines`, trims ONLY `auto_dreamed` lines (never
    `user_pinned`)."""
    if _contains_region_marker(new_auto_dreamed):
        raise PinnedRegionProtectedError(
            "AutoDream 写入内容不能包含记忆区域控制标记（含残缺或嵌套标记），已拒绝"
        )

    auto_lines = [ln for ln in new_auto_dreamed.replace("\r\n", "\n").splitlines()]
    while auto_lines and not auto_lines[0].strip():
        auto_lines.pop(0)
    while auto_lines and not auto_lines[-1].strip():
        auto_lines.pop()

    if existing is None:
        if _contains_region_marker(title) or "\n" in title or "\r" in title:
            raise PinnedRegionProtectedError(
                "AutoDream 新建记忆文件的标题不能包含换行或区域控制标记，已拒绝"
            )
        header_overhead = 7  # title + blank + pinned start/end + blank + auto start/end
        room = max(0, max_lines - header_overhead)
        trimmed_auto = "\n".join(auto_lines[:room])
        cand = render_memory_doc(title, user_pinned="", auto_dreamed=trimmed_auto)
        return guard_write(existing=None, candidate=cand, actor="autodream")

    old = parse_memory_doc(existing)
    if old.malformed:
        raise PinnedRegionProtectedError(
            "原记忆文件区域标记不完整或存在嵌套/残缺标记，AutoDream 已拒绝自动写入以保护用户原文；"
            "请在记忆设置或 Vault 文件中手动修复配对的区域标记后重试"
        )
    if len(old.auto_blocks) > 1:
        raise PinnedRegionProtectedError(
            "原记忆文件包含多个 auto_dreamed 区块，AutoDream 已拒绝自动写入以保护文件结构；"
            "请在记忆设置或 Vault 文件中手动合并为单个 <!-- auto_dreamed:start -->...<!-- auto_dreamed:end --> 区块后重试"
        )

    empty_auto = f"{AUTO_START}\n{AUTO_END}"
    if old.has_auto_markers:
        s = old.raw.find(AUTO_START)
        e = old.raw.find(AUTO_END, s + len(AUTO_START))
        skeleton = old.raw[:s] + empty_auto + old.raw[e + len(AUTO_END):]
    else:
        base = old.raw.rstrip("\n")
        skeleton = (base + "\n\n" + empty_auto + "\n") if base else (empty_auto + "\n")

    room = max(0, max_lines - len(skeleton.splitlines()))
    trimmed_auto = "\n".join(auto_lines[:room])
    auto_block = f"{AUTO_START}\n{trimmed_auto}\n{AUTO_END}" if trimmed_auto else empty_auto

    if old.has_auto_markers:
        cand = old.raw[:s] + auto_block + old.raw[e + len(AUTO_END):]
    else:
        cand = (base + "\n\n" + auto_block + "\n") if base else (auto_block + "\n")

    return guard_write(existing=existing, candidate=cand, actor="autodream")


def format_memory_entry(content: str) -> str:
    """Format a user-supplied memory statement into a canonical Markdown list item."""
    cleaned = content.replace("\r\n", "\n").replace("\r", "\n").strip()
    if not cleaned:
        raise ValueError("记住的内容不能为空")
    if _contains_region_marker(cleaned):
        raise ValueError("记住的内容不能包含记忆区域控制标记")
    raw_lines = [ln.strip() for ln in cleaned.splitlines() if ln.strip()]
    if len(raw_lines) == 1:
        return f"- {raw_lines[0]}"
    return "\n".join([f"- {raw_lines[0]}", *(f"  {ln}" for ln in raw_lines[1:])])


def _block_contains_entry(block: str, entry: str) -> bool:
    entry_lines = [
        strip_entry_provenance(ln).strip()
        for ln in entry.replace("\r\n", "\n").splitlines()
        if strip_entry_provenance(ln).strip()
    ]
    if not entry_lines:
        return False
    block_lines = [strip_entry_provenance(ln).strip() for ln in block.replace("\r\n", "\n").splitlines()]
    n = len(entry_lines)
    if n == 1:
        return entry_lines[0] in block_lines
    for i in range(len(block_lines) - n + 1):
        if block_lines[i : i + n] == entry_lines:
            return True
    return False


def _remove_entry_from_block(block: str, entry: str) -> tuple[str, bool]:
    entry_lines = [
        strip_entry_provenance(ln).strip()
        for ln in entry.replace("\r\n", "\n").splitlines()
        if strip_entry_provenance(ln).strip()
    ]
    if not entry_lines:
        return block, False
    raw_lines = block.replace("\r\n", "\n").strip("\n").splitlines()
    n = len(entry_lines)
    out: list[str] = []
    removed = False
    i = 0
    while i < len(raw_lines):
        if (
            i + n <= len(raw_lines)
            and [strip_entry_provenance(ln).strip() for ln in raw_lines[i : i + n]] == entry_lines
        ):
            removed = True
            i += n
            continue
        out.append(raw_lines[i])
        i += 1
    return "\n".join(out), removed


def _remove_entry_from_auto_regions(text: str, entry: str) -> str:
    out: list[str] = []
    pos = 0
    while True:
        s = text.find(AUTO_START, pos)
        if s == -1:
            out.append(text[pos:])
            break
        e = text.find(AUTO_END, s + len(AUTO_START))
        if e == -1:
            out.append(text[pos:])
            break
        out.append(text[pos:s])
        body = text[s + len(AUTO_START) : e]
        updated, removed = _remove_entry_from_block(body, entry)
        if removed:
            block = f"{AUTO_START}\n{updated}\n{AUTO_END}" if updated else f"{AUTO_START}\n{AUTO_END}"
            out.append(block)
        else:
            out.append(text[s : e + len(AUTO_END)])
        pos = e + len(AUTO_END)
    return "".join(out)


def entry_present_in_doc(content: str, entry: str, *, require_pinned: bool = False) -> bool:
    """Verify that `entry` is present in `content`.

    When `require_pinned=True`, verifies presence in `user_pinned` / unguarded user text outside
    `auto_dreamed`. Otherwise verifies presence in either `user_pinned` or `auto_dreamed`.
    """
    doc = parse_memory_doc(content)
    if doc.malformed:
        return False
    in_pinned = _block_contains_entry(doc.outside_auto, entry)
    if require_pinned:
        return in_pinned
    if in_pinned:
        return True
    return any(_block_contains_entry(b, entry) for b in doc.auto_blocks)


def append_memory_entry(
    existing: str | None,
    *,
    slug: str,
    title: str,
    entry: str,
    pin: bool,
    max_lines: int | None = None,
) -> AppendMemoryResult:
    """Append `entry` to `existing` without ever silently dropping the new entry or deleting
    existing entries.

    - Preserves `user_pinned` / unguarded user text verbatim (never truncates or reorders).
    - Detects duplicates cleanly (returns `changed=False, already_present=True` without failing
      even when the document is at/over capacity).
    - Promotes an existing `auto_dreamed` entry into `user_pinned` when `pin=True`.
    - Raises `MemoryCapacityError` if appending would exceed `max_lines` (default `max_lines_for(slug)`).
    - Raises `PinnedRegionProtectedError` if `existing` has malformed region markers.
    """
    budget = max_lines if max_lines is not None else max_lines_for(slug)
    norm_entry = entry.replace("\r\n", "\n").replace("\r", "\n").strip("\n")
    if not norm_entry.strip():
        raise ValueError("记住的内容不能为空")
    if _contains_region_marker(norm_entry):
        raise ValueError("记住的内容不能包含记忆区域控制标记")

    if existing is None:
        cand = render_memory_doc(
            title,
            user_pinned=norm_entry if pin else "",
            auto_dreamed="" if pin else norm_entry,
        )
        if pin:
            checked = enforce_memory_limits(
                cand,
                slug=slug,
                max_lines=budget,
                compress_auto=True,
                current_lines_override=0,
            )
            return AppendMemoryResult(content=checked, changed=True, already_present=False)
        req_lines = len(cand.splitlines())
        if req_lines > budget:
            md = build_merge_diff(cand, slug=slug, max_lines=budget)
            raise MemoryCapacityError(
                slug=slug,
                current_lines=0,
                required_lines=req_lines,
                max_lines=budget,
                reason="max_lines",
                pinned_entries=md.pinned_entries,
                max_pinned_entries=md.max_pinned_entries,
                pinned_tokens=md.pinned_tokens,
                max_pinned_tokens=md.max_pinned_tokens,
                merge_diff=md,
            )
        return AppendMemoryResult(content=cand, changed=True, already_present=False)

    doc = parse_memory_doc(existing)
    if doc.malformed:
        raise PinnedRegionProtectedError(
            "原记忆文件区域标记不完整或存在嵌套/残缺标记，已拒绝修改以保护用户原文；"
            "请在记忆设置或 Vault 文件中手动修复配对的区域标记后重试"
        )

    cur_lines = len(doc.raw.splitlines())
    in_pinned = _block_contains_entry(doc.outside_auto, norm_entry)
    in_auto = any(_block_contains_entry(b, norm_entry) for b in doc.auto_blocks)

    if in_pinned or (not pin and in_auto):
        return AppendMemoryResult(content=doc.raw, changed=False, already_present=True)

    if pin:
        working = _remove_entry_from_auto_regions(doc.raw, norm_entry) if (in_auto and doc.has_auto_markers) else doc.raw
        wdoc = parse_memory_doc(working)
        if wdoc.has_pinned_markers:
            existing_pin = wdoc.pinned_blocks[0].strip("\n")
            updated_pin = f"{existing_pin}\n{norm_entry}" if existing_pin else norm_entry
            s = wdoc.raw.find(PINNED_START)
            e = wdoc.raw.find(PINNED_END, s + len(PINNED_START))
            cand = wdoc.raw[: s + len(PINNED_START)] + "\n" + updated_pin + "\n" + wdoc.raw[e:]
        elif wdoc.has_auto_markers:
            s = wdoc.raw.find(AUTO_START)
            before = wdoc.raw[:s].rstrip("\n")
            after = wdoc.raw[s:]
            cand = f"{before}\n{norm_entry}\n\n{after}" if before else f"{norm_entry}\n\n{after}"
        else:
            base = wdoc.raw.rstrip("\n")
            cand = f"{base}\n{norm_entry}\n" if base else f"{norm_entry}\n"

        checked = enforce_memory_limits(
            cand,
            slug=slug,
            max_lines=budget,
            compress_auto=True,
            current_lines_override=cur_lines,
        )
        return AppendMemoryResult(content=checked, changed=True, already_present=False)

    if doc.has_auto_markers:
        s = doc.raw.find(AUTO_START)
        e = doc.raw.find(AUTO_END, s + len(AUTO_START))
        existing_auto = doc.auto_blocks[0].strip("\n")
        updated_auto = f"{existing_auto}\n{norm_entry}" if existing_auto else norm_entry
        auto_block = f"{AUTO_START}\n{updated_auto}\n{AUTO_END}"
        cand = doc.raw[:s] + auto_block + doc.raw[e + len(AUTO_END) :]
    else:
        base = doc.raw.rstrip("\n")
        auto_block = f"{AUTO_START}\n{norm_entry}\n{AUTO_END}"
        cand = f"{base}\n\n{auto_block}\n" if base else f"{auto_block}\n"

    checked = guard_write(existing=existing, candidate=cand, actor="autodream")
    req_lines = len(checked.splitlines())
    if req_lines > budget:
        md = build_merge_diff(checked, slug=slug, max_lines=budget)
        raise MemoryCapacityError(
            slug=slug,
            current_lines=cur_lines,
            required_lines=req_lines,
            max_lines=budget,
            reason="max_lines",
            pinned_entries=md.pinned_entries,
            max_pinned_entries=md.max_pinned_entries,
            pinned_tokens=md.pinned_tokens,
            max_pinned_tokens=md.max_pinned_tokens,
            merge_diff=md,
        )
    return AppendMemoryResult(content=checked, changed=True, already_present=False)


@dataclass(frozen=True)
class InjectionView:
    text: str
    item_count: int
    token_estimate: int
    pinned_over_budget: bool
    uninjected_notice: str
    merge_diff: str


def _extract_items(block: str) -> list[str]:
    out: list[str] = []
    for ln in block.splitlines():
        s = ln.strip()
        if not s or s.startswith("<!--"):
            continue
        cleaned = strip_entry_provenance(s).strip()
        if cleaned:
            out.append(cleaned)
    return out


def _extract_pinned_items(doc: ParsedMemoryDoc) -> list[str]:
    pinned_items: list[str] = []
    if doc.has_pinned_markers:
        for b in doc.pinned_blocks:
            pinned_items.extend(_extract_items(b))
    else:
        for ln in doc.outside_auto.splitlines():
            s = ln.strip()
            if not s or s.startswith(("#", "<!--")):
                continue
            cleaned = strip_entry_provenance(s).strip()
            if cleaned:
                pinned_items.append(cleaned)
    return pinned_items


def pinned_lines(content: str) -> list[str]:
    """What he asked to be remembered in this file, a line each, without list marks and provenance."""
    return [re.sub(r"^\s*(?:[-*+]|\d+[.)])\s+", "", i) for i in _extract_pinned_items(parse_memory_doc(content))]


def _norm_item_key(item: str) -> str:
    clean = strip_entry_provenance(item).strip()
    clean = re.sub(r"^\s*(?:[-*+]|\d+[.)])\s+", "", clean)
    return re.sub(r"\s+", " ", clean).casefold()


def _dedup_items(items: list[str]) -> list[str]:
    """Deduplicate exact normalized items while preserving order."""
    seen: set[str] = set()
    out: list[str] = []
    for it in items:
        key = _norm_item_key(it)
        if not key or key in seen:
            continue
        seen.add(key)
        out.append(it)
    return out


def _compress_auto_dreamed_to_fit(content: str, *, max_lines: int) -> tuple[str, bool]:
    """Compress/trim ONLY `auto_dreamed` regions so the document fits within `max_lines`.
    Never modifies `user_pinned` or text outside `auto_dreamed`."""
    norm = content.replace("\r\n", "\n")
    lines = norm.splitlines()
    if len(lines) <= max_lines:
        return norm, True
    doc = parse_memory_doc(norm)
    if doc.malformed or not doc.has_auto_markers:
        return norm, False

    excess = len(lines) - max_lines

    # Replace auto blocks from last to first, deduplicating then trimming tail lines until excess <= 0.
    spans: list[tuple[int, int]] = []
    pos = 0
    while True:
        s = doc.raw.find(AUTO_START, pos)
        if s == -1:
            break
        e = doc.raw.find(AUTO_END, s + len(AUTO_START))
        if e == -1:
            break
        spans.append((s, e))
        pos = e + len(AUTO_END)

    if not spans:
        return norm, False

    block_bodies: list[list[str]] = []
    for s, e in spans:
        raw_body = doc.raw[s + len(AUTO_START) : e]
        body_lines = [ln for ln in raw_body.strip("\n").splitlines() if ln.strip()]
        block_bodies.append(body_lines)

    # First pass: deduplicate identical lines inside auto_dreamed blocks
    for i, b_lines in enumerate(block_bodies):
        if excess <= 0:
            break
        deduped = _dedup_items(b_lines)
        saved = len(b_lines) - len(deduped)
        if saved > 0:
            block_bodies[i] = deduped
            excess -= saved

    # Second pass: trim excess lines from the end of auto_dreamed blocks (from last block backwards)
    for i in range(len(block_bodies) - 1, -1, -1):
        if excess <= 0:
            break
        b_lines = block_bodies[i]
        if not b_lines:
            continue
        drop = min(len(b_lines), excess)
        block_bodies[i] = b_lines[: len(b_lines) - drop]
        excess -= drop

    out_parts: list[str] = []
    cursor = 0
    for (s, e), b_lines in zip(spans, block_bodies):
        out_parts.append(doc.raw[cursor:s])
        if b_lines:
            out_parts.append(f"{AUTO_START}\n" + "\n".join(b_lines) + f"\n{AUTO_END}")
        else:
            out_parts.append(f"{AUTO_START}\n{AUTO_END}")
        cursor = e + len(AUTO_END)
    out_parts.append(doc.raw[cursor:])
    rebuilt = "".join(out_parts)
    if len(rebuilt.splitlines()) <= max_lines:
        return rebuilt, True
    return norm, False


def _replace_pinned_region(content: str, new_pinned_lines: list[str], *, title_fallback: str) -> str:
    doc = parse_memory_doc(content)
    body = "\n".join(new_pinned_lines)
    if doc.has_pinned_markers and not doc.malformed:
        s = doc.raw.find(PINNED_START)
        e = doc.raw.find(PINNED_END, s + len(PINNED_START))
        inner = f"\n{body}\n" if body else "\n"
        rebuilt = doc.raw[: s + len(PINNED_START)] + inner + doc.raw[e:]
        # If there were extra pinned blocks, clear them in the proposed merged version
        second = rebuilt.find(PINNED_START, s + len(PINNED_START) + len(inner) + len(PINNED_END))
        while second != -1:
            e2 = rebuilt.find(PINNED_END, second + len(PINNED_START))
            if e2 == -1:
                break
            rebuilt = rebuilt[: second + len(PINNED_START)] + "\n" + rebuilt[e2:]
            second = rebuilt.find(PINNED_START, second + len(PINNED_START) + 1 + len(PINNED_END))
        return rebuilt
    auto_lines: list[str] = []
    for b in doc.auto_blocks:
        auto_lines.extend(_extract_items(b))
    title = title_fallback
    for ln in doc.raw.splitlines():
        if ln.strip().startswith("# "):
            title = ln.strip()[2:].strip() or title_fallback
            break
    return render_memory_doc(title, user_pinned=body, auto_dreamed="\n".join(auto_lines))


def build_merge_diff(
    content: str,
    *,
    slug: str = "MEMORY",
    max_lines: int | None = None,
    max_items: int = MAX_INJECT_ITEMS,
    max_tokens: int = MAX_INJECT_TOKENS,
) -> MergeDiff:
    """Construct a non-destructive deduplication / compaction merge suggestion and unified diff
    when a memory document exceeds entry, token, or line caps."""
    norm = content.replace("\r\n", "\n")
    budget_lines = max_lines if max_lines is not None else max_lines_for(slug)
    is_global = slug == "MEMORY"
    max_pinned_entries = max_items if is_global else None
    max_pinned_tokens = max_tokens if is_global else None

    doc = parse_memory_doc(norm)
    pinned_items = _extract_pinned_items(doc)
    pinned_tokens = sum(estimate_tokens(it) for it in pinned_items)
    cur_lines = len(norm.splitlines())

    # 1. Deduplicate pinned items and select within budgets
    deduped_pinned = _dedup_items(pinned_items)
    selected_pinned: list[str] = []
    used_tokens = 0
    # Leave room for heading + region markers (~7 lines)
    max_pinned_lines = max(1, budget_lines - 7)
    for item in deduped_pinned:
        tok = estimate_tokens(item)
        if is_global:
            if len(selected_pinned) >= max_items:
                break
            if used_tokens + tok > max_tokens:
                continue
        if len(selected_pinned) >= max_pinned_lines:
            break
        selected_pinned.append(item)
        used_tokens += tok

    if is_global and not selected_pinned and deduped_pinned:
        # Single oversized entry: suggest a truncated preview within token budget without mutating original
        first = deduped_pinned[0]
        clipped = first[: max(20, max_tokens // 2)].rstrip() + "…"
        selected_pinned = [clipped]

    proposed = _replace_pinned_region(
        norm,
        selected_pinned,
        title_fallback="全局记忆" if is_global else slug,
    )
    proposed, ok_lines = _compress_auto_dreamed_to_fit(proposed, max_lines=budget_lines)
    if not ok_lines:
        # Trim proposed lines strictly to budget_lines as a valid suggestion
        prop_lines = proposed.splitlines()
        proposed = "\n".join(prop_lines[:budget_lines]) + "\n"

    diff_text = "".join(
        difflib.unified_diff(
            norm.splitlines(keepends=True),
            proposed.splitlines(keepends=True),
            fromfile=f"{slug}(当前)",
            tofile=f"{slug}(建议合并)",
        )
    )
    if not diff_text:
        # Ensure non-empty suggestion diff whenever limits were violated
        diff_text = (
            f"--- {slug}(当前)\n"
            f"+++ {slug}(建议合并)\n"
            f"@@ -1,1 +1,1 @@\n"
            f"- (超出限制：共 {cur_lines} 行 / {len(pinned_items)} 条 / {pinned_tokens} tokens)\n"
            f"+ (请精简合并至 <= {budget_lines} 行"
            + (f" / <= {max_items} 条 / <= {max_tokens} tokens" if is_global else "")
            + ")\n"
        )

    return MergeDiff(
        proposed_content=proposed,
        diff=diff_text,
        current_lines=cur_lines,
        max_lines=budget_lines,
        pinned_entries=len(pinned_items),
        max_pinned_entries=max_pinned_entries,
        pinned_tokens=pinned_tokens,
        max_pinned_tokens=max_pinned_tokens,
    )


def enforce_memory_limits(
    content: str,
    *,
    slug: str,
    max_lines: int | None = None,
    max_items: int = MAX_INJECT_ITEMS,
    max_tokens: int = MAX_INJECT_TOKENS,
    compress_auto: bool = True,
    current_lines_override: int | None = None,
) -> str:
    """Enforce MEMORY.md (<=30 pinned entries / <=800 pinned tokens / <=200 lines) and
    topic.md (<=150 lines). Compresses `auto_dreamed` first when possible; never silently
    truncates `user_pinned` — raises `MemoryCapacityError` with a structured `merge_diff`."""
    norm = content.replace("\r\n", "\n")
    budget_lines = max_lines if max_lines is not None else max_lines_for(slug)
    is_global = slug == "MEMORY"
    doc = parse_memory_doc(norm)
    pinned_items = _extract_pinned_items(doc)
    pinned_tokens = sum(estimate_tokens(it) for it in pinned_items)
    req_lines = len(norm.splitlines())
    cur_lines = req_lines if current_lines_override is None else current_lines_override

    if is_global and len(pinned_items) > max_items:
        md = build_merge_diff(norm, slug=slug, max_lines=budget_lines, max_items=max_items, max_tokens=max_tokens)
        raise MemoryCapacityError(
            slug=slug,
            current_lines=cur_lines,
            required_lines=req_lines,
            max_lines=budget_lines,
            reason="pinned_entries",
            pinned_entries=len(pinned_items),
            max_pinned_entries=max_items,
            pinned_tokens=pinned_tokens,
            max_pinned_tokens=max_tokens,
            merge_diff=md,
        )

    if is_global and pinned_tokens > max_tokens:
        md = build_merge_diff(norm, slug=slug, max_lines=budget_lines, max_items=max_items, max_tokens=max_tokens)
        raise MemoryCapacityError(
            slug=slug,
            current_lines=cur_lines,
            required_lines=req_lines,
            max_lines=budget_lines,
            reason="pinned_tokens",
            pinned_entries=len(pinned_items),
            max_pinned_entries=max_items,
            pinned_tokens=pinned_tokens,
            max_pinned_tokens=max_tokens,
            merge_diff=md,
        )

    if req_lines > budget_lines:
        if compress_auto:
            compressed, ok = _compress_auto_dreamed_to_fit(norm, max_lines=budget_lines)
            if ok:
                return compressed
        md = build_merge_diff(norm, slug=slug, max_lines=budget_lines, max_items=max_items, max_tokens=max_tokens)
        raise MemoryCapacityError(
            slug=slug,
            current_lines=cur_lines,
            required_lines=req_lines,
            max_lines=budget_lines,
            reason="max_lines",
            pinned_entries=len(pinned_items),
            max_pinned_entries=max_items if is_global else None,
            pinned_tokens=pinned_tokens,
            max_pinned_tokens=max_tokens if is_global else None,
            merge_diff=md,
        )

    return norm


def prepare_injection(
    content: str,
    *,
    max_items: int = MAX_INJECT_ITEMS,
    max_tokens: int = MAX_INJECT_TOKENS,
    max_lines: int = MAX_MEMORY_LINES,
) -> InjectionView:
    """Build the bounded prompt-injection slice from a memory file without ever mutating the file.

    Priority: `user_pinned` items first (or unguarded user text), then `auto_dreamed`.
    When `user_pinned` alone exceeds `max_items` or `max_tokens` (or the file exceeds `max_lines`),
    the uninjected/over-budget range is explicitly flagged via `uninjected_notice` and a real
    non-destructive `merge_diff` suggestion is generated rather than silently truncating the file.
    """
    doc = parse_memory_doc(content)
    pinned_items = _extract_pinned_items(doc)

    auto_items: list[str] = []
    for b in doc.auto_blocks:
        auto_items.extend(_extract_items(b))

    selected: list[str] = []
    used_tokens = 0
    pinned_dropped: list[str] = []

    for item in pinned_items:
        tok = estimate_tokens(item)
        if len(selected) < max_items and used_tokens + tok <= max_tokens:
            selected.append(item)
            used_tokens += tok
        else:
            pinned_dropped.append(item)

    if not pinned_dropped:
        for item in auto_items:
            tok = estimate_tokens(item)
            if len(selected) < max_items and used_tokens + tok <= max_tokens:
                selected.append(item)
                used_tokens += tok
            else:
                break

    total_lines = len(content.splitlines())
    over_lines = total_lines > max_lines
    pinned_over = bool(pinned_dropped) or (over_lines and bool(pinned_items))
    notice = ""
    merge_diff = ""
    if pinned_dropped:
        notice = (
            f"用户锁定记忆超出单次注入上限（{max_items} 条 / {max_tokens} tokens），"
            f"已有 {len(pinned_dropped)} 条未注入；原文件未做任何截断，请确认是否合并精简。"
        )
        old_lines = [f"{ln}\n" for ln in pinned_items]
        suggested = [f"{ln}\n" for ln in selected]
        merge_diff = "".join(
            difflib.unified_diff(old_lines, suggested, fromfile="user_pinned(原文)", tofile="user_pinned(建议合并)")
        )
    elif over_lines:
        notice = (
            f"记忆文件超出 {max_lines} 行上限（当前 {total_lines} 行）；"
            f"原文件未做任何截断，请确认是否合并精简。"
        )
        md = build_merge_diff(
            content,
            slug="MEMORY" if max_lines == MAX_MEMORY_LINES else "topic",
            max_lines=max_lines,
            max_items=max_items,
            max_tokens=max_tokens,
        )
        merge_diff = md.diff

    return InjectionView(
        text="\n".join(selected),
        item_count=len(selected),
        token_estimate=used_tokens,
        pinned_over_budget=pinned_over,
        uninjected_notice=notice,
        merge_diff=merge_diff,
    )


def max_lines_for(slug: str) -> int:
    return MAX_MEMORY_LINES if slug == "MEMORY" else MAX_TOPIC_LINES
