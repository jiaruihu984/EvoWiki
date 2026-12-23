"""Lossless 6-column legacy profile migration to canonical `MEMORY.md` + `topics/`.

Data-ownership map (three-way separation):
  1. `我是谁` (WHO)        -> `MEMORY.md` (`user_pinned`)       | owner: Markdown memory
  2. `想学什么` (WANT)     -> `MEMORY.md` (`user_pinned`)       | owner: Markdown memory
  3. `怎么学比较好` (HOW)  -> TeachingSpec / Rules (mirrored read-only summary in `MEMORY.md` if user-typed)
  4. `学到哪了` (WHERE)    -> Derived progress view (not stored in memory)
  5. `已经会的` (KNOWN)    -> Authoritative K state (NEVER mutated by Markdown edits)
  6. `还不会的` (GAPS)     -> Derived K view (not stored in memory)
  * Unknown / custom headings -> Preserved verbatim in `unknown_sections` for explicit user confirmation.

Earlier accounts are taken in at startup (`migrate_existing_users`); a legacy note found in a vault
is previewed first and taken in on his confirmation. A MEMORY.md changed since the preview ends in
`conflict`, both sides kept; a second run changes nothing; forgotten words never come back.
"""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Literal

from psycopg.types.json import Jsonb
from psycopg_pool import ConnectionPool

from evowiki.contracts.memory import MemoryFile, PinnedRegionProtectedError
from evowiki.goals.profile_note import (
    EN_HEADINGS,
    GAPS,
    HOW,
    KNOWN,
    SECTIONS,
    WANT,
    WHERE,
    WHO,
    Profile,
    owned_lines,
)
from evowiki.memory.files_store import MemoryFileStore
from evowiki.memory.markdown import (
    PINNED_END,
    PINNED_START,
    append_memory_entry,
    content_sha256,
    parse_memory_doc,
    render_memory_doc,
)
from evowiki.store.db import StateConflict, fetch_all, fetch_one
from evowiki.wikiapp.state import WikiState

log = logging.getLogger(__name__)

OwnershipKind = Literal["memory_pinned", "teaching_spec", "derived_progress", "authoritative_k", "derived_k"]

LEGACY_SECTION_OWNERSHIP: Mapping[str, OwnershipKind] = {
    WHO: "memory_pinned",
    WANT: "memory_pinned",
    HOW: "teaching_spec",
    WHERE: "derived_progress",
    KNOWN: "authoritative_k",
    GAPS: "derived_k",
}

_ALL_KNOWN_HEADINGS = frozenset({*SECTIONS, *EN_HEADINGS.values()})
_HEADING_RE = re.compile(r"^##\s+(.+?)\s*#*\s*$")
_DERIVED_REF_RE = re.compile(r"^<!--evowiki:derived\s+[a-f0-9]{16}\s+[a-f0-9]{16}-->$")
_BULLET_PREFIX_RE = re.compile(r"^\s*(?:[-*+]|\d+[.)])\s+(?:\[[ xX]\]\s+)?")
_FALLBACK_HEADINGS: tuple[str, ...] = ("自定义分组", "未命名分组", "其他", "分组")
_FALLBACK_TITLES: tuple[str, ...] = ("全局记忆", "记忆", "Memory", "M")


@dataclass(frozen=True)
class UnknownSection:
    heading: str
    lines: tuple[str, ...]


@dataclass(frozen=True)
class MigrationPreview:
    user_id: str
    vault_id: str
    source_version: str
    target_baseline_sha: str
    mapped_pinned_lines: tuple[str, ...]
    unknown_sections: tuple[UnknownSection, ...]
    skipped_derived_sections: tuple[str, ...]
    conflicts: tuple[str, ...]
    candidate_content: str
    candidate_sha256: str
    parity_ok: bool
    target_file: MemoryFile | None = field(repr=False)


@dataclass(frozen=True)
class MigrationResult:
    status: Literal["completed", "already_completed", "conflict"]
    user_id: str
    vault_id: str
    memory_sha256: str
    conflicts: tuple[str, ...] = ()
    unknown_sections: tuple[UnknownSection, ...] = ()


def _is_forgotten(text: str, forgotten_terms: Sequence[str]) -> bool:
    if not text or not forgotten_terms:
        return False
    low = text.replace("\r\n", "\n").casefold()
    for term in forgotten_terms:
        if not term:
            continue
        needle = term.replace("\r\n", "\n").strip().casefold()
        if needle and needle in low:
            return True
    return False


def _pick_safe_fallback_heading(forgotten_terms: Sequence[str]) -> str:
    for cand in _FALLBACK_HEADINGS:
        if not _is_forgotten(cand, forgotten_terms):
            return cand
    return ""


def _pick_safe_title(forgotten_terms: Sequence[str]) -> str:
    for cand in _FALLBACK_TITLES:
        if not _is_forgotten(cand, forgotten_terms):
            return cand
    return "记忆"


def _strip_frontmatter(text: str) -> str:
    norm = text.replace("\r\n", "\n")
    if norm.startswith("---\n"):
        end = norm.find("\n---", 4)
        if end >= 0:
            return norm[end + 4 :]
    return norm


def _clean_profile_line(raw: str) -> str:
    return " ".join(_BULLET_PREFIX_RE.sub("", raw).split())


def _section_lines(profile: Profile, legacy_markdown: str | None, section: str) -> tuple[str, ...]:
    """Extract user-written section lines from both
    `profile.owned[section]` and `legacy_markdown` (excluding system-derived lines marked with
    `<!--evowiki:derived ...-->`)."""
    out: list[str] = []
    for ln in profile.owned.get(section, ()):
        clean = " ".join(ln.split())
        if clean and clean not in out:
            out.append(clean)
    if not legacy_markdown:
        return tuple(out)
    body = _strip_frontmatter(legacy_markdown)
    in_section = False
    fence: str | None = None
    skip_next_derived = False
    for raw in body.splitlines():
        marker = raw.lstrip()[:3]
        if marker in ("```", "~~~"):
            if fence is None:
                fence = marker
            elif fence == marker:
                fence = None
            continue
        if fence is None:
            m = _HEADING_RE.match(raw.strip())
            if m:
                in_section = m.group(1).strip() in (section, EN_HEADINGS[section])
                skip_next_derived = False
                continue
        if not in_section:
            continue
        stripped = raw.strip()
        if not stripped:
            continue
        if _DERIVED_REF_RE.fullmatch(stripped):
            skip_next_derived = True
            continue
        if stripped.startswith("<!--") and stripped.endswith("-->"):
            continue
        if fence is None and stripped.startswith("#"):
            continue
        clean = _clean_profile_line(raw)
        if skip_next_derived:
            skip_next_derived = False
            continue
        if clean and clean not in out:
            out.append(clean)
    return tuple(out)


def _extract_pre_heading_lines(
    legacy_markdown: str | None,
    forgotten_terms: Sequence[str],
) -> tuple[str, ...]:
    """Extract user-written free text appearing BEFORE the first `##` heading so it is never
    silently dropped during migration (maps to `我是谁` / `user_pinned`)."""
    if not legacy_markdown:
        return ()
    body = _strip_frontmatter(legacy_markdown)
    out: list[str] = []
    fence: str | None = None
    for raw in body.splitlines():
        marker = raw.lstrip()[:3]
        if marker in ("```", "~~~"):
            if fence is None:
                fence = marker
            elif fence == marker:
                fence = None
            continue
        if fence is None and _HEADING_RE.match(raw.strip()):
            break
        stripped = raw.strip()
        if not stripped:
            continue
        if stripped.startswith("<!--") and stripped.endswith("-->"):
            continue
        if fence is None and stripped.startswith("#"):
            continue
        clean = _clean_profile_line(raw)
        if not clean or _is_forgotten(raw, forgotten_terms) or _is_forgotten(clean, forgotten_terms):
            continue
        if clean not in out:
            out.append(clean)
    return tuple(out)


def _extract_unknown_sections(legacy_markdown: str | None, forgotten_terms: Sequence[str]) -> tuple[UnknownSection, ...]:
    if not legacy_markdown:
        return ()
    out: list[UnknownSection] = []
    cur_heading: str | None = None
    cur_lines: list[str] = []

    def flush() -> None:
        if cur_heading is not None and cur_lines:
            out.append(UnknownSection(heading=cur_heading, lines=tuple(cur_lines)))

    for raw in legacy_markdown.replace("\r\n", "\n").splitlines():
        m = _HEADING_RE.match(raw.strip())
        if m:
            flush()
            h = m.group(1).strip()
            if h in _ALL_KNOWN_HEADINGS:
                cur_heading = None
            elif _is_forgotten(h, forgotten_terms):
                cur_heading = _pick_safe_fallback_heading(forgotten_terms)
            else:
                cur_heading = h
            cur_lines = []
            continue
        if cur_heading is not None:
            s = raw.strip()
            if not s or s.startswith("<!--"):
                continue
            body = s.lstrip("-* ").strip()
            if not body or _is_forgotten(s, forgotten_terms) or _is_forgotten(body, forgotten_terms):
                continue
            if _is_forgotten(f"{cur_heading}\n{s}", forgotten_terms) or _is_forgotten(
                f"{cur_heading} {s}", forgotten_terms
            ):
                fallback_h = _pick_safe_fallback_heading(forgotten_terms)
                if _is_forgotten(f"{fallback_h}\n{s}", forgotten_terms) or _is_forgotten(
                    f"{fallback_h} {s}", forgotten_terms
                ):
                    continue
                cur_heading = fallback_h
            if _is_forgotten("\n".join((cur_heading, *cur_lines, s)), forgotten_terms):
                continue
            cur_lines.append(s)
    flush()
    return tuple(out)


def _format_owned_item(label: str, clean: str, forgotten_terms: Sequence[str]) -> str | None:
    if not clean or _is_forgotten(clean, forgotten_terms):
        return None
    for cand in (f"- [{label}] {clean}", f"- {clean}"):
        if not _is_forgotten(cand, forgotten_terms):
            return cand
    return None


def _format_unknown_item(
    heading: str,
    raw_line: str,
    forgotten_terms: Sequence[str],
) -> tuple[str, str] | None:
    """Return `(safe_heading, formatted_item)` or None if line must be suppressed."""
    body = raw_line.lstrip("-* ").strip()
    if not body or _is_forgotten(raw_line, forgotten_terms) or _is_forgotten(body, forgotten_terms):
        return None
    fallback = _pick_safe_fallback_heading(forgotten_terms)
    candidates: list[tuple[str, str]] = []
    if heading and not _is_forgotten(heading, forgotten_terms):
        candidates.append((heading, f"- [待确认·{heading}] {body}"))
    if fallback and fallback != heading:
        candidates.append((fallback, f"- [待确认·{fallback}] {body}"))
    candidates.append((fallback, f"- [待确认] {body}"))
    candidates.append((fallback, f"- {body}"))
    for safe_h, cand in candidates:
        if not _is_forgotten(cand, forgotten_terms) and not _is_forgotten(safe_h, forgotten_terms):
            return safe_h, cand
    return None


def _source_version(profile: Profile, legacy_markdown: str | None) -> str:
    payload = json.dumps(
        {
            "version": profile.version,
            "owned": {k: list(v) for k, v in sorted(profile.owned.items())},
            "md_sha": content_sha256(legacy_markdown) if legacy_markdown else "",
        },
        ensure_ascii=False,
        sort_keys=True,
    )
    return content_sha256(payload)[:24]


def preview_migration(
    *,
    user_id: str,
    vault_id: str,
    profile: Profile,
    memory_store: MemoryFileStore,
    legacy_markdown: str | None = None,
    forgotten_terms: Sequence[str] = (),
) -> MigrationPreview:
    """Dry-run preview: computes exact 6-column mapping, preserves unknown headings, filters
    forgotten terms, detects path/baseline conflicts, and verifies parity without writing."""
    src_ver = _source_version(profile, legacy_markdown)
    existing = memory_store.get(user_id, "MEMORY")
    baseline_sha = existing.sha256 if existing is not None else ""
    conflicts: list[str] = []

    pinned_entries: list[tuple[str, str | None, int | None, str | None]] = []
    # Tuple fields: (formatted_item, owned_clean_or_None, unknown_idx_or_None, unknown_raw_line_or_None)
    seen: set[str] = set()
    for sec, label in ((WHO, "关于我"), (WANT, "学习方向")):
        for ln in _section_lines(profile, legacy_markdown, sec):
            clean = ln.strip()
            item = _format_owned_item(label, clean, forgotten_terms)
            if item is None:
                continue
            if item not in seen:
                seen.add(item)
                pinned_entries.append((item, clean, None, None))

    for clean in _extract_pre_heading_lines(legacy_markdown, forgotten_terms):
        item = _format_owned_item("关于我", clean, forgotten_terms)
        if item is None:
            continue
        if item not in seen:
            seen.add(item)
            pinned_entries.append((item, clean, None, None))

    for clean in _section_lines(profile, legacy_markdown, HOW):
        item = _format_owned_item("学习偏好", clean, forgotten_terms)
        if item is None:
            continue
        if item not in seen:
            seen.add(item)
            pinned_entries.append((item, clean, None, None))

    raw_unknown = _extract_unknown_sections(legacy_markdown, forgotten_terms)
    unknown_headings: list[str] = []
    unknown_kept_lines: list[list[str]] = []
    for u in raw_unknown:
        sec_idx = len(unknown_headings)
        sec_heading = u.heading
        unknown_headings.append(sec_heading)
        unknown_kept_lines.append([])
        for ln in u.lines:
            formatted = _format_unknown_item(sec_heading, ln, forgotten_terms)
            if formatted is None:
                continue
            safe_h, item = formatted
            if safe_h != sec_heading:
                sec_heading = safe_h
                unknown_headings[sec_idx] = safe_h
            if item not in seen:
                seen.add(item)
                pinned_entries.append((item, None, sec_idx, ln))

    title = _pick_safe_title(forgotten_terms)
    safe_pinned: list[str] = []
    expected_owned: list[str] = []
    for item, owned_clean, u_idx, u_raw_line in pinned_entries:
        if forgotten_terms:
            trial_doc = render_memory_doc(
                title,
                user_pinned="\n".join((*safe_pinned, item)),
                auto_dreamed="",
            )
            if _is_forgotten(trial_doc, forgotten_terms):
                continue
        safe_pinned.append(item)
        if owned_clean is not None:
            expected_owned.append(owned_clean)
        if u_idx is not None and u_raw_line is not None:
            unknown_kept_lines[u_idx].append(u_raw_line)

    final_unknown: list[UnknownSection] = []
    for heading, lines in zip(unknown_headings, unknown_kept_lines):
        if not lines:
            continue
        safe_h = _pick_safe_fallback_heading(forgotten_terms) if _is_forgotten(heading, forgotten_terms) else heading
        kept_lines_list: list[str] = []
        for ln in lines:
            if _is_forgotten(ln, forgotten_terms):
                continue
            if _is_forgotten("\n".join((safe_h, *kept_lines_list, ln)), forgotten_terms):
                continue
            kept_lines_list.append(ln)
        if kept_lines_list:
            final_unknown.append(UnknownSection(heading=safe_h, lines=tuple(kept_lines_list)))

    candidate = render_memory_doc(
        title,
        user_pinned="\n".join(safe_pinned),
        auto_dreamed="",
    )
    merged = existing.content if existing is not None else None
    if merged is not None and merged != candidate:
        # A confirmed SHA authorizes migration, never replacement of independent entries.
        if existing is not None and existing.updated_by == "migration" and _is_forgotten(merged, forgotten_terms):
            merged = "".join(line for line in merged.splitlines(keepends=True)
                             if not _is_forgotten(line, forgotten_terms))
        try:
            doc = parse_memory_doc(merged)
            if not doc.has_pinned_markers and not doc.malformed:
                merged += f"\n{PINNED_START}\n{PINNED_END}\n"
            for entry in safe_pinned:
                merged = append_memory_entry(
                    merged, slug="MEMORY", title=title, entry=entry, pin=True,
                ).content
        except (ValueError, PinnedRegionProtectedError):
            conflicts.append("现有记忆格式异常或容量不足，无法无损合并，已保留原文件")
        else:
            if _is_forgotten(merged, forgotten_terms):
                conflicts.append("现有记忆含遗忘内容，请先完成清理再迁移")
            else:
                candidate = merged
    cand_sha = content_sha256(candidate)

    # Parity check: every non-forgotten owned WHO/WANT line appears in candidate pinned block
    parsed = parse_memory_doc(candidate)
    pinned_text = "\n".join(parsed.pinned_blocks)
    parity_ok = all(clean in pinned_text for clean in expected_owned)

    return MigrationPreview(
        user_id=user_id,
        vault_id=vault_id,
        source_version=src_ver,
        target_baseline_sha=baseline_sha,
        mapped_pinned_lines=tuple(safe_pinned),
        unknown_sections=tuple(final_unknown),
        skipped_derived_sections=(WHERE, KNOWN, GAPS),
        conflicts=tuple(conflicts),
        candidate_content=candidate,
        candidate_sha256=cand_sha,
        parity_ok=parity_ok,
        target_file=existing,
    )


def _read_pg_migration(
    pool: ConnectionPool | None,
    *,
    user_id: str,
    vault_id: str,
) -> dict[str, Any] | None:
    if pool is None:
        return None
    with pool.connection() as conn:
        return fetch_one(
            conn,
            """
            select status, source_version, target_baseline, marker_sha256, preview_json, updated_at
            from memory_migration
            where user_id = %s and vault_id = %s
            """,
            (user_id, vault_id),
        )


def _record_pg_migration(
    pool: ConnectionPool | None,
    *,
    user_id: str,
    vault_id: str,
    status: str,
    source_version: str,
    target_baseline: str,
    marker_sha256: str,
    preview_json: dict[str, Any],
    now: datetime,
) -> None:
    if pool is None:
        return
    with pool.connection() as conn, conn.transaction():
        conn.execute(
            """
            insert into memory_migration
              (user_id, vault_id, status, source_version, target_baseline, marker_sha256, preview_json, updated_at)
            values (%s, %s, %s, %s, %s, %s, %s, %s)
            on conflict (user_id, vault_id) do update set
              status = excluded.status,
              source_version = excluded.source_version,
              target_baseline = excluded.target_baseline,
              marker_sha256 = excluded.marker_sha256,
              preview_json = excluded.preview_json,
              updated_at = excluded.updated_at
            where not (memory_migration.status = 'completed' and excluded.status = 'conflict')
            """,
            (user_id, vault_id, status, source_version, target_baseline, marker_sha256, Jsonb(preview_json), now),
        )


def _finish_conflict(
    *,
    pool: ConnectionPool | None,
    user_id: str,
    vault_id: str,
    prev: MigrationPreview,
    conflicts: Sequence[str],
    observed_sha: str,
    now: datetime,
) -> MigrationResult:
    conflict_list = list(conflicts)
    _record_pg_migration(
        pool,
        user_id=user_id,
        vault_id=vault_id,
        status="conflict",
        source_version=prev.source_version,
        target_baseline=observed_sha,
        marker_sha256="",
        preview_json={"conflicts": conflict_list},
        now=now,
    )
    return MigrationResult(
        status="conflict",
        user_id=user_id,
        vault_id=vault_id,
        memory_sha256=observed_sha,
        conflicts=tuple(conflict_list),
        unknown_sections=prev.unknown_sections,
    )


def is_user_migrated(pool: ConnectionPool, user_id: str) -> bool:
    """True when `user_id` has a completed memory migration record in Postgres."""
    with pool.connection() as conn:
        row = fetch_one(
            conn,
            "select 1 as ok from memory_migration where user_id = %s and status = 'completed' limit 1",
            (user_id,),
        )
    return row is not None


def has_legacy_profile_data(
    profile: Profile,
    *,
    legacy_markdown: str | None = None,
) -> bool:
    """True when `profile` (or supplied `legacy_markdown`) carries legacy user-owned profile data
    (including WHO, WANT, HOW user-written lines, pre-heading free text, or custom headings)
    that must go through lossless migration rather than empty new-user initialization."""
    if any(owned_lines(profile).values()):
        return True
    if any(_section_lines(profile, legacy_markdown, sec) for sec in (WHO, WANT, HOW)):
        return True
    if _extract_pre_heading_lines(legacy_markdown, ()):
        return True
    return bool(_extract_unknown_sections(legacy_markdown, ()))


def get_migration_record(
    pool: ConnectionPool,
    user_id: str,
    *,
    vault_id: str | None = None,
) -> dict[str, Any] | None:
    """Read the user's migration state row (specific `vault_id`, or the most recently updated row)."""
    with pool.connection() as conn:
        if vault_id is not None:
            return fetch_one(
                conn,
                """
                select user_id, vault_id, status, source_version, target_baseline,
                       marker_sha256, preview_json, updated_at
                from memory_migration
                where user_id = %s and vault_id = %s
                """,
                (user_id, vault_id),
            )
        return fetch_one(
            conn,
            """
            select user_id, vault_id, status, source_version, target_baseline,
                   marker_sha256, preview_json, updated_at
            from memory_migration
            where user_id = %s
            order by (status = 'completed') desc, updated_at desc
            limit 1
            """,
            (user_id,),
        )


def initialize_new_user_memory(
    *,
    user_id: str,
    memory_store: MemoryFileStore,
    profile: Profile | None = None,
    legacy_markdown: str | None = None,
    vault_id: str = "default",
    pool: ConnectionPool | None = None,
    now: datetime | None = None,
) -> MigrationResult:
    """Explicitly initialize canonical `MEMORY.md` + completed migration state for a new user who
    has NO legacy profile data to migrate.

    - Refuses with `status="conflict"` when legacy profile data is present so legacy users always
      go through the lossless recoverable migration flow (`execute_migration`).
    - Idempotent: if already migrated, returns `status="already_completed"`.
    - Preserves any existing `MEMORY.md` written earlier (e.g. via `remember`) without overwriting.
    """
    ts = now or datetime.now(UTC)
    if profile is not None and has_legacy_profile_data(profile, legacy_markdown=legacy_markdown):
        existing = memory_store.get(user_id, "MEMORY")
        return MigrationResult(
            status="conflict",
            user_id=user_id,
            vault_id=vault_id,
            memory_sha256=existing.sha256 if existing is not None else "",
            conflicts=("检测到旧版档案资料，请先执行完整迁移流程（execute_migration）",),
        )

    existing_db = memory_store.get(user_id, "MEMORY")
    if pool is not None and is_user_migrated(pool, user_id):
        return MigrationResult(
            status="already_completed",
            user_id=user_id,
            vault_id=vault_id,
            memory_sha256=existing_db.sha256 if existing_db is not None else "",
        )

    if existing_db is None:
        doc = render_memory_doc("全局记忆", user_pinned="", auto_dreamed="")
        try:
            written = memory_store.put(
                user_id,
                "MEMORY",
                doc,
                kind="index",
                title="全局记忆",
                actor="migration",
                expected_version=0,
                now=ts,
            )
        except StateConflict:
            written = memory_store.get(user_id, "MEMORY")
            if written is None:
                raise
    else:
        written = existing_db

    _record_pg_migration(
        pool,
        user_id=user_id,
        vault_id=vault_id,
        status="completed",
        source_version="new-user",
        target_baseline=existing_db.sha256 if existing_db is not None else "",
        marker_sha256=written.sha256,
        preview_json={"kind": "new_user_init", "pinned_count": 0},
        now=ts,
    )
    return MigrationResult(
        status="completed",
        user_id=user_id,
        vault_id=vault_id,
        memory_sha256=written.sha256,
    )


def execute_migration(
    *,
    user_id: str,
    vault_id: str,
    profile: Profile,
    memory_store: MemoryFileStore,
    legacy_markdown: str | None = None,
    forgotten_terms: Sequence[str] = (),
    expected_baseline_sha: str | None = None,
    expected_forget_gen: int | None = None,
    pool: ConnectionPool | None = None,
    now: datetime | None = None,
) -> MigrationResult:
    """Take the earlier profile into `MEMORY.md`: nothing of either side is lost.

    A second run changes nothing (`already_completed`). `expected_baseline_sha` names the
    MEMORY.md the caller has seen; one that differs, or an unseen one with other content, ends in
    `conflict` with the file as it was."""
    ts = now or datetime.now(UTC)
    prev = preview_migration(
        user_id=user_id, vault_id=vault_id, profile=profile, memory_store=memory_store,
        legacy_markdown=legacy_markdown, forgotten_terms=forgotten_terms)
    existing = prev.target_file      # the write is checked against the very file previewed
    row = _read_pg_migration(pool, user_id=user_id, vault_id=vault_id)
    recorded = (str(row.get("target_baseline") or "")
                if row is not None and row.get("status") == "completed" else "")

    def finish(status: Literal["completed", "already_completed"], sha: str, baseline: str) -> MigrationResult:
        _record_pg_migration(
            pool, user_id=user_id, vault_id=vault_id, status="completed",
            source_version=prev.source_version, target_baseline=baseline, marker_sha256=sha,
            preview_json={"pinned_count": len(prev.mapped_pinned_lines)}, now=ts)
        return MigrationResult(status=status, user_id=user_id, vault_id=vault_id,
                               memory_sha256=sha, unknown_sections=prev.unknown_sections)

    def conflict(reasons: Sequence[str], observed: str) -> MigrationResult:
        return _finish_conflict(pool=pool, user_id=user_id, vault_id=vault_id, prev=prev,
                                conflicts=reasons, observed_sha=observed, now=ts)

    if (existing is not None and existing.sha256 == prev.candidate_sha256
            and existing.updated_by == "migration"
            and expected_baseline_sha in (None, existing.sha256, recorded)):
        return finish("already_completed", existing.sha256, recorded)

    reasons = list(prev.conflicts)
    if expected_baseline_sha is not None and prev.target_baseline_sha != expected_baseline_sha:
        reasons.append("迁移执行前检测到目标基线已变化（存在外部编辑），已中止写入并保留双方内容")
    elif expected_baseline_sha is None and prev.target_baseline_sha not in ("", prev.candidate_sha256):
        reasons.append("已存在未迁移的 MEMORY.md，已保留原文件")
    if reasons:
        return conflict(reasons, prev.target_baseline_sha)
    try:
        written = memory_store.put(
            user_id, "MEMORY", prev.candidate_content, kind="index", title="全局记忆",
            actor="migration", expected_version=existing.version if existing is not None else 0,
            expected_forget_gen=expected_forget_gen, now=ts)
    except StateConflict:
        cur = memory_store.get(user_id, "MEMORY")
        return conflict(["迁移写入时检测到并发版本冲突，已中止写入并保留双方内容"],
                        cur.sha256 if cur is not None else prev.target_baseline_sha)
    return finish("completed", written.sha256, prev.target_baseline_sha)


def _with_said_rules(profile: Profile, state: WikiState) -> Profile:
    """The rules he set for teaching stand in 怎么学比较好; the profile row itself never held them."""
    from evowiki.wikiapp.guidelines import said_rules

    own = profile.owned.get(HOW, ())
    rules = tuple(r.text for r in said_rules(state) if r.text not in own)
    return profile.model_copy(update={"owned": {**profile.owned, HOW: (*own, *rules)}}) if rules else profile


def migrate_existing_users(pool: ConnectionPool, files: MemoryFileStore, now: datetime) -> None:
    """At startup: every account from before the memory files gets them, its profile taken in.
    One that is forgetting something, or fails, waits for the next start."""
    from evowiki.memory.store import PgMemoryStore
    from evowiki.profile.store import PgProfileStore
    from evowiki.wikiapp.repo import PgRepo

    with pool.connection() as conn:
        users = [r["user_id"] for r in fetch_all(conn, (
            "select u.user_id from app_user u where not exists (select from memory_migration m "
            "where m.user_id = u.user_id and m.status = 'completed') order by u.user_id"), ())]
    store = PgMemoryStore(pool)
    for uid in users:
        try:
            if store.hidden(uid).paused:
                continue
            profile = _with_said_rules(PgProfileStore(pool, lambda: now).get(uid), PgRepo(pool).load(uid).state)
            generation = files.forget_generation(uid)
            if not has_legacy_profile_data(profile):
                out = initialize_new_user_memory(user_id=uid, memory_store=files, pool=pool, now=now)
            else:
                current = files.get(uid, "MEMORY")
                out = execute_migration(
                    user_id=uid, vault_id="default", profile=profile, memory_store=files,
                    forgotten_terms=store.forgotten_words(uid),
                    expected_baseline_sha=current.sha256 if current is not None else "",
                    expected_forget_gen=generation, pool=pool, now=now)
            log.info("memory files of an earlier account: %s", out.status)
        except Exception:
            log.exception("could not take an earlier account into the memory files")
