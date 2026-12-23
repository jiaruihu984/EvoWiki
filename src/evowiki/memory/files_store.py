"""Canonical storage for G5 Markdown memory files (`MEMORY.md` + `topics/<slug>.md`),
per-user monotonic `forget_generation`, `PreparedCompact` cache, and AutoDream run state.

Both `InMemoryMemoryFileStore` and `PgMemoryFileStore` enforce identical invariants:
- `guard_write` code-level `user_pinned` protection on every write.
- Optimistic concurrency via `expected_version` (`StateConflict` on mismatch).
- `actor="autodream"` refuses deleting any file that carries `user_pinned` / unguarded user text.
- `forget_generation` bumps monotonically on forget / suppression events so prepared compactions,
  epoch snapshots, and AutoDream runs immediately detect and discard stale/post-forget outputs.
"""

from __future__ import annotations

import re
import threading
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Protocol

from psycopg.types.json import Jsonb
from psycopg_pool import ConnectionPool

from evowiki.contracts.memory import (
    MemoryActor,
    MemoryFile,
    MemoryFileKind,
    MemoryFileReader,
    PinnedRegionProtectedError,
    PreparedCompact,
)
from evowiki.memory.markdown import (
    AUTO_END,
    AUTO_START,
    MemoryCapacityError,
    append_memory_entry,
    content_sha256,
    guard_write,
    normalize_slug,
    parse_memory_doc,
    strip_entry_provenance,
)
from evowiki.store.db import StateConflict, fetch_all, fetch_one
from evowiki.store.locks import xact_lock


@dataclass(frozen=True)
class StagedMemoryOp:
    """One staged AutoDream file mutation to apply atomically inside `commit_autodream`."""

    op: str  # "write" | "delete"
    slug: str
    base_version: int
    kind: MemoryFileKind = "topic"
    title: str = ""
    content: str = ""


@dataclass(frozen=True)
class AutoDreamCommitResult:
    """Outcome of atomic AutoDream commit (files + watermark + run_id + forget_gen)."""

    status: str  # "ok" | "aborted_forget_race" | "stale_run" | "version_conflict"
    files_written: tuple[str, ...] = ()
    files_deleted: tuple[str, ...] = ()
    reason: str = ""


@dataclass(frozen=True)
class AutoDreamState:
    user_id: str
    last_run_at: datetime | None = None
    watermark_seq: int = 0
    watermark_at: datetime | None = None
    watermark_session_id: str = ""
    running_run_id: str | None = None
    running_started_at: datetime | None = None
    last_status: str = "idle"
    last_error: str = ""


class MemoryFileStore(MemoryFileReader, Protocol):
    def get(self, user_id: str, slug: str) -> MemoryFile | None: ...
    def list_files(self, user_id: str, *, kind: MemoryFileKind | None = None) -> list[MemoryFile]: ...
    def render_snapshot(
        self,
        user_id: str,
        *,
        topic_slug: str | None = None,
        include_priority: bool = True,
    ) -> str: ...
    def match_topic_slug(self, user_id: str, candidates: Sequence[str]) -> str | None: ...
    def put(
        self,
        user_id: str,
        slug: str,
        content: str,
        *,
        kind: MemoryFileKind,
        title: str = "",
        actor: MemoryActor = "user",
        expected_version: int | None = None,
        expected_forget_gen: int | None = None,
        now: datetime | None = None,
    ) -> MemoryFile: ...
    def delete(
        self, user_id: str, slug: str, *, actor: MemoryActor, expected: MemoryFile | None = None,
    ) -> bool: ...
    def forget_generation(self, user_id: str) -> int: ...
    def get_prepared_compact(self, session_id: str) -> PreparedCompact | None: ...
    def can_prepare_compact(self, user_id: str, session_id: str, generation: int) -> bool: ...
    def save_prepared_compact(self, item: PreparedCompact) -> None: ...
    def delete_prepared_compact(self, session_id: str) -> None: ...
    def get_autodream_state(self, user_id: str) -> AutoDreamState: ...
    def try_claim_autodream(self, user_id: str, run_id: str, *, now: datetime, stale_after_s: int = 900) -> bool: ...
    def finish_autodream(
        self,
        user_id: str,
        run_id: str,
        *,
        status: str,
        now: datetime,
        new_watermark_seq: int | None = None,
        new_watermark_at: datetime | None = None,
        new_watermark_session_id: str | None = None,
        error: str = "",
    ) -> bool: ...
    def commit_autodream(
        self,
        user_id: str,
        run_id: str,
        *,
        expected_forget_gen: int,
        ops: Sequence[StagedMemoryOp],
        now: datetime,
        new_watermark_seq: int,
        new_watermark_at: datetime | None,
        new_watermark_session_id: str | None = None,
    ) -> AutoDreamCommitResult: ...


_SCRUB_SPLIT = re.compile(r"[\s,，。！？!?；;：:()（）\[\]【】\"'“”‘’]+")
_CJK_RUN_RE = re.compile(r"[\u4e00-\u9fff]+")
_SID_TAG_LINE_RE = re.compile(r"<!--\s*sid:([A-Za-z0-9_.:-]+)\s*-->")


def _cjk_ngrams(text: str, n: int) -> set[str]:
    out: set[str] = set()
    for run in _CJK_RUN_RE.findall(text):
        if len(run) >= n:
            for i in range(len(run) - n + 1):
                out.add(run[i : i + n])
    return out


def _term_matches_line(term_low: str, term_tokens: tuple[str, ...], term_bi: set[str], term_tri: set[str],
                       line_low: str, line_bi: set[str], line_tri: set[str]) -> bool:
    if len(term_low) >= 2 and term_low in line_low:
        return True
    if any(tok in line_low for tok in term_tokens):
        return True
    if not line_bi or not term_bi:
        return False
    shared_tri = term_tri & line_tri if (term_tri and line_tri) else set()
    shared_bi = term_bi & line_bi
    if len(shared_tri) >= 2:
        return True
    if len(shared_tri) >= 1 and (len(term_tri) == 1 or len(shared_bi) >= 3):
        return True
    if len(shared_bi) >= 3 and len(shared_bi) / min(len(term_bi), len(line_bi)) >= 0.30:
        return True
    return 2 <= len(term_bi) <= 4 and len(shared_bi) >= 2 and len(shared_bi) / len(term_bi) >= 0.50


def _prepare_scrub_terms(terms: Sequence[str]) -> list[tuple[str, tuple[str, ...], set[str], set[str]]]:
    prepared: list[tuple[str, tuple[str, ...], set[str], set[str]]] = []
    seen: set[str] = set()
    for raw in terms:
        t = strip_entry_provenance(raw or "").strip().casefold()
        if not t or t in seen:
            continue
        seen.add(t)
        toks = tuple(dict.fromkeys(tok for tok in _SCRUB_SPLIT.split(t) if len(tok) >= 4))
        prepared.append((t, toks, _cjk_ngrams(t, 2), _cjk_ngrams(t, 3)))
    return prepared


def _line_has_session_tag(line: str, session_id: str | None) -> bool:
    if not session_id or "<!--" not in line:
        return False
    return session_id in _SID_TAG_LINE_RE.findall(line)


def _scrub_auto_block(content: str, terms: Sequence[str], *, session_id: str | None = None) -> tuple[str, bool]:
    """Remove lines containing any forgotten term, Chinese n-gram paraphrase, salient token (>=4 chars),
    or matching `session_id` provenance tag ONLY inside all `auto_dreamed` regions, leaving
    `user_pinned` and other user sections untouched."""
    prepared = _prepare_scrub_terms(terms)
    if not prepared and not session_id:
        return content, False
    doc = parse_memory_doc(content)
    if not doc.has_auto_markers or doc.malformed:
        return content, False

    def _matches(ln: str) -> bool:
        if _line_has_session_tag(ln, session_id):
            return True
        if not prepared:
            return False
        ln_low = strip_entry_provenance(ln).casefold()
        ln_bi = _cjk_ngrams(ln_low, 2)
        ln_tri = _cjk_ngrams(ln_low, 3)
        return any(
            _term_matches_line(t, toks, t_bi, t_tri, ln_low, ln_bi, ln_tri)
            for t, toks, t_bi, t_tri in prepared
        )

    out: list[str] = []
    pos = 0
    changed = False
    while True:
        s = doc.raw.find(AUTO_START, pos)
        if s == -1:
            out.append(doc.raw[pos:])
            break
        e = doc.raw.find(AUTO_END, s + len(AUTO_START))
        if e == -1:
            out.append(doc.raw[pos:])
            break
        out.append(doc.raw[pos : s + len(AUTO_START)])
        body = doc.raw[s + len(AUTO_START) : e]
        lines = body.splitlines()
        kept = [ln for ln in lines if not _matches(ln)]
        if len(kept) == len(lines):
            out.append(body)
        else:
            changed = True
            new_body = "\n" + "\n".join(kept).strip("\n") + "\n" if any(k.strip() for k in kept) else "\n"
            out.append(new_body)
        out.append(AUTO_END)
        pos = e + len(AUTO_END)
    if not changed:
        return content, False
    return "".join(out), True


def _scrub_session_originated_lines(
    content: str,
    *,
    session_id: str | None = None,
    memory_deltas: Sequence[str] = (),
) -> tuple[str, bool]:
    """Erase entries in `content` (including inside `user_pinned`) that originated specifically
    from a forgotten session: either tagged with `<!-- sid:<session_id> -->` or matching a
    recorded `memory_delta` entry from that deleted session. Manually written entries and entries
    from other sessions remain byte-for-byte intact."""
    if not session_id and not memory_deltas:
        return content, False
    delta_entries: list[list[str]] = []
    for raw in memory_deltas:
        norm_lines = [
            strip_entry_provenance(ln).strip()
            for ln in (raw or "").replace("\r\n", "\n").splitlines()
            if strip_entry_provenance(ln).strip()
        ]
        if norm_lines and norm_lines not in delta_entries:
            delta_entries.append(norm_lines)

    raw_lines = content.replace("\r\n", "\n").splitlines(keepends=True)
    out: list[str] = []
    changed = False
    i = 0
    while i < len(raw_lines):
        ln = raw_lines[i]
        if _line_has_session_tag(ln, session_id):
            changed = True
            i += 1
            # Also skip indented continuation lines belonging to this multi-line bullet entry
            while i < len(raw_lines) and raw_lines[i].startswith("  ") and not raw_lines[i].lstrip().startswith("<!--"):
                i += 1
            continue
        matched_delta = 0
        for d_lines in delta_entries:
            n = len(d_lines)
            if i + n <= len(raw_lines) and [
                strip_entry_provenance(raw_lines[i + k]).strip() for k in range(n)
            ] == d_lines:
                matched_delta = n
                break
        if matched_delta:
            changed = True
            i += matched_delta
            continue
        out.append(ln)
        i += 1
    if not changed:
        return content, False
    return "".join(out), True


def _scrub_memory_doc(
    content: str,
    terms: Sequence[str],
    *,
    session_id: str | None = None,
    memory_deltas: Sequence[str] = (),
) -> tuple[str, bool]:
    """Scrub `auto_dreamed` regions by terms/n-grams/session tag, and also erase entries
    originating from `session_id` / `memory_deltas` so deleted sessions leave zero residue."""
    updated, ch1 = _scrub_auto_block(content, terms, session_id=session_id)
    updated2, ch2 = _scrub_session_originated_lines(
        updated,
        session_id=session_id,
        memory_deltas=memory_deltas,
    )
    return updated2, (ch1 or ch2)


def _assert_deletable(existing: MemoryFile, actor: MemoryActor) -> None:
    if actor != "autodream":
        return
    if existing.slug == "MEMORY":
        raise PinnedRegionProtectedError("AutoDream 不能删除 MEMORY.md 主索引文件")
    doc = parse_memory_doc(existing.content)
    if doc.malformed:
        raise PinnedRegionProtectedError(
            "原主题记忆区域标记异常，AutoDream 已拒绝删除以保护用户原文；"
            "请在记忆设置或 Vault 文件中手动修复或清理后重试"
        )
    if any(b.strip() for b in doc.pinned_blocks) or doc.outside_auto.strip().lstrip("#").strip():
        # Has user_pinned or unguarded user text beyond a bare heading
        non_heading = [
            ln for ln in doc.outside_auto.splitlines()
            if ln.strip() and not ln.strip().startswith("#") and not ln.strip().startswith("<!--")
        ]
        if any(b.strip() for b in doc.pinned_blocks) or non_heading:
            raise PinnedRegionProtectedError("主题文件包含用户锁定或手写内容，AutoDream 禁止删除")


class _MemoryFileReaderMixin:
    """Shared read-only snapshot rendering and topic slug matching for memory file stores."""

    def render_snapshot(
        self: Any,
        user_id: str,
        *,
        topic_slug: str | None = None,
        include_priority: bool = True,
    ) -> str:
        from evowiki.memory.ports import render_memory_snapshot

        return render_memory_snapshot(
            self,
            user_id,
            topic_slug=topic_slug,
            include_priority=include_priority,
        )

    def match_topic_slug(
        self: Any,
        user_id: str,
        candidates: Sequence[str],
    ) -> str | None:
        topics = self.list_files(user_id, kind="topic")
        if not topics:
            return None
        norm_cands: list[str] = []
        raw_cands: list[str] = []
        for raw in candidates:
            cleaned = (raw or "").strip()
            if not cleaned:
                continue
            raw_cands.append(cleaned.casefold())
            try:
                norm_cands.append(normalize_slug(cleaned))
            except ValueError:
                pass
        for t in topics:
            if t.slug in norm_cands:
                return t.slug
        for t in topics:
            title_cf = (t.title or "").strip().casefold()
            slug_cf = t.slug.casefold()
            for rc in raw_cands:
                if rc and (
                    rc == slug_cf
                    or (title_cf and (rc == title_cf or title_cf in rc or rc in title_cf))
                ):
                    return t.slug
        return None


class InMemoryMemoryFileStore(_MemoryFileReaderMixin):
    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._files: dict[tuple[str, str], MemoryFile] = {}
        self._forget_gen: dict[str, int] = {}
        self._compacts: dict[str, PreparedCompact] = {}
        self._dreams: dict[str, AutoDreamState] = {}

    def get(self, user_id: str, slug: str) -> MemoryFile | None:
        norm = normalize_slug(slug)
        with self._lock:
            return self._files.get((user_id, norm))

    def list_files(self, user_id: str, *, kind: MemoryFileKind | None = None) -> list[MemoryFile]:
        with self._lock:
            out = [f for (u, _), f in self._files.items() if u == user_id and (kind is None or f.kind == kind)]
        out.sort(key=lambda f: (0 if f.slug == "MEMORY" else 1, f.slug))
        return out

    def put(
        self,
        user_id: str,
        slug: str,
        content: str,
        *,
        kind: MemoryFileKind,
        title: str = "",
        actor: MemoryActor = "user",
        expected_version: int | None = None,
        expected_forget_gen: int | None = None,
        now: datetime | None = None,
    ) -> MemoryFile:
        norm_slug = normalize_slug(slug)
        ts = now or datetime.now(UTC)
        with self._lock:
            if expected_forget_gen is not None and self._forget_gen.get(user_id, 0) != expected_forget_gen:
                raise StateConflict("Memory forget generation changed")
            cur = self._files.get((user_id, norm_slug))
            if expected_version is not None:
                cur_v = cur.version if cur is not None else 0
                if cur_v != expected_version:
                    raise StateConflict(f"memory_file {norm_slug} version mismatch: expected {expected_version}, got {cur_v}")
            checked = guard_write(
                existing=cur.content if cur else None,
                candidate=content,
                actor=actor,
                slug=norm_slug,
            )
            rec = MemoryFile(
                user_id=user_id,
                slug=norm_slug,
                kind=kind,
                title=title or (cur.title if cur else norm_slug),
                content=checked,
                version=(cur.version + 1) if cur else 1,
                sha256=content_sha256(checked),
                updated_by=actor,
                updated_at=ts,
            )
            self._files[(user_id, norm_slug)] = rec
            return rec

    def delete(
        self, user_id: str, slug: str, *, actor: MemoryActor, expected: MemoryFile | None = None,
    ) -> bool:
        norm_slug = normalize_slug(slug)
        with self._lock:
            cur = self._files.get((user_id, norm_slug))
            if cur is None:
                return False
            if expected is not None and cur != expected:
                return False
            _assert_deletable(cur, actor)
            del self._files[(user_id, norm_slug)]
            return True

    def forget_generation(self, user_id: str) -> int:
        with self._lock:
            return self._forget_gen.get(user_id, 0)

    def bump_forget_generation(self, user_id: str, *, now: datetime | None = None) -> int:
        with self._lock:
            nxt = self._forget_gen.get(user_id, 0) + 1
            self._forget_gen[user_id] = nxt
            # Drop any prepared compaction for this user immediately
            for sid in [k for k, v in self._compacts.items() if v.user_id == user_id]:
                del self._compacts[sid]
            return nxt

    def scrub_auto_dreamed(
        self,
        user_id: str,
        terms: Sequence[str],
        *,
        session_id: str | None = None,
        memory_deltas: Sequence[str] = (),
        now: datetime | None = None,
    ) -> int:
        ts = now or datetime.now(UTC)
        touched = 0
        with self._lock:
            for (u, slug), rec in list(self._files.items()):
                if u != user_id:
                    continue
                updated, changed = _scrub_memory_doc(
                    rec.content,
                    terms,
                    session_id=session_id,
                    memory_deltas=memory_deltas,
                )
                if changed:
                    self._files[(u, slug)] = rec.model_copy(
                        update={
                            "content": updated,
                            "version": rec.version + 1,
                            "sha256": content_sha256(updated),
                            "updated_by": "forget",
                            "updated_at": ts,
                        }
                    )
                    touched += 1
        return touched

    def get_prepared_compact(self, session_id: str) -> PreparedCompact | None:
        with self._lock:
            return self._compacts.get(session_id)

    def can_prepare_compact(self, user_id: str, session_id: str, generation: int) -> bool:
        return self.forget_generation(user_id) == generation

    def save_prepared_compact(self, item: PreparedCompact) -> None:
        with self._lock:
            if self._forget_gen.get(item.user_id, 0) != item.forget_generation:
                return
            self._compacts[item.session_id] = item

    def delete_prepared_compact(self, session_id: str) -> None:
        with self._lock:
            self._compacts.pop(session_id, None)

    def get_autodream_state(self, user_id: str) -> AutoDreamState:
        with self._lock:
            return self._dreams.get(user_id, AutoDreamState(user_id=user_id))

    def try_claim_autodream(self, user_id: str, run_id: str, *, now: datetime, stale_after_s: int = 900) -> bool:
        with self._lock:
            st = self._dreams.get(user_id, AutoDreamState(user_id=user_id))
            if (
                st.running_run_id
                and st.running_started_at is not None
                and (now - st.running_started_at).total_seconds() < stale_after_s
            ):
                return False
            self._dreams[user_id] = AutoDreamState(
                user_id=user_id,
                last_run_at=st.last_run_at,
                watermark_seq=st.watermark_seq,
                watermark_at=st.watermark_at,
                watermark_session_id=st.watermark_session_id,
                running_run_id=run_id,
                running_started_at=now,
                last_status="running",
                last_error="",
            )
            return True

    def finish_autodream(
        self,
        user_id: str,
        run_id: str,
        *,
        status: str,
        now: datetime,
        new_watermark_seq: int | None = None,
        new_watermark_at: datetime | None = None,
        new_watermark_session_id: str | None = None,
        error: str = "",
    ) -> bool:
        with self._lock:
            st = self._dreams.get(user_id, AutoDreamState(user_id=user_id))
            if st.running_run_id != run_id:
                return False
            self._dreams[user_id] = AutoDreamState(
                user_id=user_id,
                last_run_at=now if status == "ok" else st.last_run_at,
                watermark_seq=new_watermark_seq if new_watermark_seq is not None else st.watermark_seq,
                watermark_at=new_watermark_at if new_watermark_at is not None else st.watermark_at,
                watermark_session_id=(
                    new_watermark_session_id if new_watermark_session_id is not None else st.watermark_session_id
                ),
                running_run_id=None,
                running_started_at=None,
                last_status=status,
                last_error=error[:500],
            )
            return True

    def commit_autodream(
        self,
        user_id: str,
        run_id: str,
        *,
        expected_forget_gen: int,
        ops: Sequence[StagedMemoryOp],
        now: datetime,
        new_watermark_seq: int,
        new_watermark_at: datetime | None,
        new_watermark_session_id: str | None = None,
    ) -> AutoDreamCommitResult:
        with self._lock:
            st = self._dreams.get(user_id, AutoDreamState(user_id=user_id))
            if st.running_run_id != run_id:
                return AutoDreamCommitResult(status="stale_run", reason="stale_run_id")
            if self._forget_gen.get(user_id, 0) != expected_forget_gen:
                self._dreams[user_id] = AutoDreamState(
                    user_id=user_id,
                    last_run_at=st.last_run_at,
                    watermark_seq=st.watermark_seq,
                    watermark_at=st.watermark_at,
                    watermark_session_id=st.watermark_session_id,
                    running_run_id=None,
                    running_started_at=None,
                    last_status="aborted_forget_race",
                    last_error="forget_generation_changed",
                )
                return AutoDreamCommitResult(status="aborted_forget_race", reason="forget_generation_changed")

            # Prepare all file mutations before mutating self._files so any conflict is atomic.
            staged_files = dict(self._files)
            written: list[str] = []
            deleted: list[str] = []
            for op in ops:
                norm_slug = normalize_slug(op.slug)
                cur = staged_files.get((user_id, norm_slug))
                cur_v = cur.version if cur is not None else 0
                if cur_v != op.base_version:
                    self._dreams[user_id] = AutoDreamState(
                        user_id=user_id,
                        last_run_at=st.last_run_at,
                        watermark_seq=st.watermark_seq,
                        watermark_at=st.watermark_at,
                        watermark_session_id=st.watermark_session_id,
                        running_run_id=None,
                        running_started_at=None,
                        last_status="failed",
                        last_error=f"memory_file {norm_slug} version mismatch: expected {op.base_version}, got {cur_v}",
                    )
                    return AutoDreamCommitResult(
                        status="version_conflict",
                        reason=f"memory_file {norm_slug} version mismatch: expected {op.base_version}, got {cur_v}",
                    )
                if op.op == "write":
                    checked = guard_write(
                        existing=cur.content if cur else None,
                        candidate=op.content,
                        actor="autodream",
                        slug=norm_slug,
                    )
                    rec = MemoryFile(
                        user_id=user_id,
                        slug=norm_slug,
                        kind=op.kind,
                        title=op.title or (cur.title if cur else norm_slug),
                        content=checked,
                        version=(cur.version + 1) if cur else 1,
                        sha256=content_sha256(checked),
                        updated_by="autodream",
                        updated_at=now,
                    )
                    staged_files[(user_id, norm_slug)] = rec
                    if norm_slug not in written:
                        written.append(norm_slug)
                elif op.op == "delete":
                    if cur is None:
                        continue
                    _assert_deletable(cur, "autodream")
                    del staged_files[(user_id, norm_slug)]
                    if norm_slug not in deleted:
                        deleted.append(norm_slug)

            self._files = staged_files
            self._dreams[user_id] = AutoDreamState(
                user_id=user_id,
                last_run_at=now,
                watermark_seq=new_watermark_seq,
                watermark_at=new_watermark_at if new_watermark_at is not None else st.watermark_at,
                watermark_session_id=(
                    new_watermark_session_id if new_watermark_session_id is not None else st.watermark_session_id
                ),
                running_run_id=None,
                running_started_at=None,
                last_status="ok",
                last_error="",
            )
            return AutoDreamCommitResult(
                status="ok",
                files_written=tuple(written),
                files_deleted=tuple(deleted),
            )


def _row_to_file(row: dict[str, Any]) -> MemoryFile:
    return MemoryFile(
        user_id=row["user_id"],
        slug=row["slug"],
        kind=row["kind"],
        title=row["title"],
        content=row["content"],
        version=int(row["version"]),
        sha256=row["sha256"],
        updated_by=row["updated_by"],
        updated_at=row["updated_at"],
    )


def _forget_conflict(conn: Any, user_id: str, expected: int) -> str | None:
    """Called under the same per-user transaction lock as forget requests."""
    if fetch_one(conn, "select 1 from forget_request where user_id = %s and state <> 'committed' limit 1", (user_id,)):
        return "forget_in_progress"
    row = fetch_one(conn, "select gen from memory_forget_gen where user_id = %s", (user_id,))
    if (int(row["gen"]) if row else 0) != expected:
        return "forget_generation_changed"
    return None


def bump_forget_generation_in(conn: Any, user_id: str, *, now: datetime | None = None) -> int:
    """Transaction-scoped helper for `ForgetService` / `MemoryForgetExecutor`: atomically bump
    `memory_forget_gen` and drop any pending `assistant_prepared_compact` for `user_id`."""
    xact_lock(conn, "memory:user:" + user_id)
    ts = now or datetime.now(UTC)
    row = fetch_one(
        conn,
        """
        insert into memory_forget_gen (user_id, gen, updated_at)
        values (%s, 1, %s)
        on conflict (user_id) do update
          set gen = memory_forget_gen.gen + 1, updated_at = excluded.updated_at
        returning gen
        """,
        (user_id, ts),
    )
    conn.execute("delete from assistant_prepared_compact where user_id = %s", (user_id,))
    return int(row["gen"]) if row else 1


def scrub_auto_dreamed_in(
    conn: Any,
    user_id: str,
    terms: Sequence[str],
    *,
    session_id: str | None = None,
    memory_deltas: Sequence[str] = (),
    now: datetime | None = None,
) -> int:
    """Transaction-scoped helper: scrub forgotten terms / Chinese paraphrases from `auto_dreamed`
    regions AND erase any entries originating from `session_id` / `memory_deltas`."""
    ts = now or datetime.now(UTC)
    rows = fetch_all(
        conn,
        "select user_id, slug, kind, title, content, version, sha256, updated_by, updated_at "
        "from memory_file where user_id = %s for update",
        (user_id,),
    )
    touched = 0
    for r in rows:
        updated, changed = _scrub_memory_doc(
            r["content"],
            terms,
            session_id=session_id,
            memory_deltas=memory_deltas,
        )
        if changed:
            _write_in(conn, user_id, r["slug"], updated, ts)
            touched += 1
    return touched


def auto_lines(content: str, words: Sequence[str]) -> list[str]:
    """The `auto_dreamed` lines `scrub_auto_dreamed_in` takes out for `words`."""
    after = _scrub_auto_block(content, words)[0]
    left = [ln for block in parse_memory_doc(after).auto_blocks for ln in block.splitlines()]
    out: list[str] = []
    for ln in (x for block in parse_memory_doc(content).auto_blocks for x in block.splitlines()):
        if ln in left:
            left.remove(ln)
        elif ln.strip():
            out.append(ln)
    return out


def named_lines(content: str, words: Sequence[str],
                only: Collection[str] | None = None) -> tuple[list[str], str]:
    """The entries of his own (outside `auto_dreamed`; a line with the indented lines under it)
    that name any of `words`, and the file without them. `only`: the `content_sha256` of the
    entries that may go (None: any)."""
    entries: list[tuple[bool, str]] = []         # (his own, text)
    auto = False
    for line in content.splitlines(keepends=True):
        text = line.strip()
        if text in (AUTO_START, AUTO_END):
            auto = text == AUTO_START
        own = not auto and bool(text) and not text.startswith(("#", "<!--"))
        if own and line[:1].isspace() and entries and entries[-1][0]:
            entries[-1] = (True, entries[-1][1] + line)
        else:
            entries.append((own, line))
    # the hidden 「<!-- sid:… -->」 tag is not his text: 「忘掉 ID」 must not match it
    named = [own and any(w.casefold() in strip_entry_provenance(text).casefold() for w in words)
             and (only is None or content_sha256(text.rstrip("\n")) in only) for own, text in entries]
    return ([text.rstrip("\n") for (_, text), hit in zip(entries, named, strict=True) if hit],
            "".join(text for (_, text), hit in zip(entries, named, strict=True) if not hit))


def take_named_lines_in(conn: Any, user_id: str, words: Sequence[str], *, now: datetime,
                        only: Collection[str] | None = None) -> list[dict]:
    """Remove `named_lines` and `auto_lines` from every memory file; `[{slug, text, auto?}]`, what
    `put_lines_back_in` takes."""
    out: list[dict] = []
    for r in fetch_all(conn, "select slug, content from memory_file where user_id = %s for update",
                       (user_id,)):
        auto = auto_lines(r["content"], words)
        taken, rest = named_lines(_scrub_auto_block(r["content"], words)[0], words, only)
        if taken or auto:
            _write_in(conn, user_id, r["slug"], rest, now)
            out += [{"slug": r["slug"], "text": t} for t in taken]
            out += [{"slug": r["slug"], "text": t, "auto": True} for t in auto]
    return out


def put_lines_back_in(conn: Any, user_id: str, lines: Sequence[Mapping[str, Any]], *,
                      now: datetime) -> None:
    """Undo of `take_named_lines_in`: into the region of the file each came from (of MEMORY.md when
    that file is gone); a line that is there again is not doubled. No room for a line of his own:
    MemoryCapacityError; an automatic one is left out then (it is derived)."""
    for x in lines:
        r = fetch_one(conn, "select slug, title, content from memory_file where user_id = %s "
                            "and slug = any(%s) order by slug = %s desc limit 1 for update",
                      (user_id, [x["slug"], "MEMORY"], x["slug"]))
        if r is not None:
            try:
                plan = append_memory_entry(r["content"], slug=r["slug"], title=r["title"],
                                           entry=x["text"], pin=not x.get("auto"))
            except MemoryCapacityError:
                if x.get("auto"):
                    continue
                raise
            _write_in(conn, user_id, r["slug"], plan.content, now)


def _write_in(conn: Any, user_id: str, slug: str, content: str, now: datetime) -> None:
    conn.execute("update memory_file set content = %s, version = version + 1, sha256 = %s, "
                 "updated_by = 'forget', updated_at = %s where user_id = %s and slug = %s",
                 (content, content_sha256(content), now, user_id, slug))


def rollback_autodream_watermark_in(
    conn: Any,
    user_id: str,
    deleted_session_id: str,
    *,
    now: datetime | None = None,
) -> bool:
    """Transaction-scoped helper: if `memory_autodream_state.watermark_session_id` points at
    `deleted_session_id`, roll it back to the immediately preceding remaining answered session
    (or clear it to '' / NULL if none remains)."""
    ts = now or datetime.now(UTC)
    st = fetch_one(
        conn,
        "select watermark_at, watermark_session_id from memory_autodream_state "
        "where user_id = %s for update",
        (user_id,),
    )
    if st is None or str(st["watermark_session_id"] or "") != deleted_session_id:
        return False
    wm_at = st["watermark_at"]
    prev = None
    if wm_at is not None:
        prev = fetch_one(
            conn,
            """
            select s.session_id, max(e.occurred_at) as last_at
            from assistant_session s
            join assistant_entry e on e.session_id = s.session_id
            where s.user_id = %s and s.session_id <> %s
            group by s.session_id
            having bool_or(e.type = 'assistant')
               and (max(e.occurred_at) < %s
                    or (max(e.occurred_at) = %s and s.session_id < %s))
            order by max(e.occurred_at) desc, s.session_id desc
            limit 1
            """,
            (user_id, deleted_session_id, wm_at, wm_at, deleted_session_id),
        )
    new_sid = str(prev["session_id"]) if prev is not None else ""
    new_at = prev["last_at"] if prev is not None else None
    conn.execute(
        """
        update memory_autodream_state
        set watermark_session_id = %s,
            watermark_at = %s,
            updated_at = %s
        where user_id = %s
        """,
        (new_sid, new_at, ts, user_id),
    )
    return True


class PgMemoryFileStore(_MemoryFileReaderMixin):
    def __init__(self, pool: ConnectionPool) -> None:
        self._pool = pool

    def get(self, user_id: str, slug: str) -> MemoryFile | None:
        norm = normalize_slug(slug)
        with self._pool.connection() as conn:
            row = fetch_one(
                conn,
                "select user_id, slug, kind, title, content, version, sha256, updated_by, updated_at "
                "from memory_file where user_id = %s and slug = %s",
                (user_id, norm),
            )
        return _row_to_file(row) if row else None

    def list_files(self, user_id: str, *, kind: MemoryFileKind | None = None) -> list[MemoryFile]:
        with self._pool.connection() as conn:
            if kind is None:
                rows = fetch_all(
                    conn,
                    "select user_id, slug, kind, title, content, version, sha256, updated_by, updated_at "
                    "from memory_file where user_id = %s order by (slug <> 'MEMORY'), slug",
                    (user_id,),
                )
            else:
                rows = fetch_all(
                    conn,
                    "select user_id, slug, kind, title, content, version, sha256, updated_by, updated_at "
                    "from memory_file where user_id = %s and kind = %s order by (slug <> 'MEMORY'), slug",
                    (user_id, kind),
                )
        return [_row_to_file(r) for r in rows]

    def put(
        self,
        user_id: str,
        slug: str,
        content: str,
        *,
        kind: MemoryFileKind,
        title: str = "",
        actor: MemoryActor = "user",
        expected_version: int | None = None,
        expected_forget_gen: int | None = None,
        now: datetime | None = None,
    ) -> MemoryFile:
        norm_slug = normalize_slug(slug)
        ts = now or datetime.now(UTC)
        with self._pool.connection() as conn, conn.transaction():
            if expected_forget_gen is not None:
                xact_lock(conn, "memory:user:" + user_id)
                if _forget_conflict(conn, user_id, expected_forget_gen):
                    raise StateConflict("Memory erasure in progress or generation changed")
            cur_row = fetch_one(
                conn,
                "select user_id, slug, kind, title, content, version, sha256, updated_by, updated_at "
                "from memory_file where user_id = %s and slug = %s for update",
                (user_id, norm_slug),
            )
            cur = _row_to_file(cur_row) if cur_row else None
            if expected_version is not None:
                cur_v = cur.version if cur is not None else 0
                if cur_v != expected_version:
                    raise StateConflict(f"memory_file {norm_slug} version mismatch: expected {expected_version}, got {cur_v}")
            checked = guard_write(
                existing=cur.content if cur else None,
                candidate=content,
                actor=actor,
                slug=norm_slug,
            )
            sha = content_sha256(checked)
            new_title = title or (cur.title if cur else norm_slug)
            if cur is None:
                row = fetch_one(
                    conn,
                    """
                    insert into memory_file (user_id, slug, kind, title, content, version, sha256, updated_by, updated_at)
                    values (%s, %s, %s, %s, %s, 1, %s, %s, %s)
                    on conflict (user_id, slug) do nothing
                    returning user_id, slug, kind, title, content, version, sha256, updated_by, updated_at
                    """,
                    (user_id, norm_slug, kind, new_title, checked, sha, actor, ts),
                )
                if row is None:
                    if expected_version is not None:
                        raise StateConflict(
                            f"memory_file {norm_slug} version mismatch: expected {expected_version}, created concurrently"
                        )
                    cur_row = fetch_one(
                        conn,
                        "select user_id, slug, kind, title, content, version, sha256, updated_by, updated_at "
                        "from memory_file where user_id = %s and slug = %s for update",
                        (user_id, norm_slug),
                    )
                    if cur_row is None:
                        raise StateConflict(
                            f"memory_file {norm_slug} was concurrently removed during create; retry"
                        )
                    cur = _row_to_file(cur_row)
                    checked = guard_write(
                        existing=cur.content,
                        candidate=content,
                        actor=actor,
                        slug=norm_slug,
                    )
                    sha = content_sha256(checked)
                    new_title = title or cur.title
                    row = fetch_one(
                        conn,
                        """
                        update memory_file
                        set kind = %s, title = %s, content = %s, version = version + 1,
                            sha256 = %s, updated_by = %s, updated_at = %s
                        where user_id = %s and slug = %s
                        returning user_id, slug, kind, title, content, version, sha256, updated_by, updated_at
                        """,
                        (kind, new_title, checked, sha, actor, ts, user_id, norm_slug),
                    )
            else:
                row = fetch_one(
                    conn,
                    """
                    update memory_file
                    set kind = %s, title = %s, content = %s, version = version + 1,
                        sha256 = %s, updated_by = %s, updated_at = %s
                    where user_id = %s and slug = %s
                    returning user_id, slug, kind, title, content, version, sha256, updated_by, updated_at
                    """,
                    (kind, new_title, checked, sha, actor, ts, user_id, norm_slug),
                )
            assert row is not None
            return _row_to_file(row)

    def delete(
        self, user_id: str, slug: str, *, actor: MemoryActor, expected: MemoryFile | None = None,
    ) -> bool:
        norm_slug = normalize_slug(slug)
        with self._pool.connection() as conn, conn.transaction():
            row = fetch_one(
                conn,
                "select user_id, slug, kind, title, content, version, sha256, updated_by, updated_at "
                "from memory_file where user_id = %s and slug = %s for update",
                (user_id, norm_slug),
            )
            if row is None:
                return False
            cur = _row_to_file(row)
            if expected is not None and cur != expected:
                return False
            _assert_deletable(cur, actor)
            conn.execute("delete from memory_file where user_id = %s and slug = %s", (user_id, norm_slug))
            return True

    def visible_generation(self, user_id: str) -> int | None:
        """One SQL snapshot covers both unbounded and expanded pending erasures."""
        with self._pool.connection() as conn:
            row = fetch_one(conn, """
                select coalesce((select gen from memory_forget_gen where user_id = %s), 0) as gen
                where not exists (select 1 from forget_request
                                  where user_id = %s and state <> 'committed')
            """, (user_id, user_id))
        return int(row["gen"]) if row else None

    def forget_generation(self, user_id: str) -> int:
        with self._pool.connection() as conn:
            row = fetch_one(conn, "select gen from memory_forget_gen where user_id = %s", (user_id,))
        return int(row["gen"]) if row else 0

    def get_prepared_compact(self, session_id: str) -> PreparedCompact | None:
        with self._pool.connection() as conn:
            row = fetch_one(
                conn,
                "select user_id, session_id, old_epoch, up_to_message_id, session_version, "
                "forget_generation, payload, active_skills, created_at "
                "from assistant_prepared_compact where session_id = %s",
                (session_id,),
            )
        if not row:
            return None
        return PreparedCompact(
            user_id=row["user_id"],
            session_id=row["session_id"],
            old_epoch=int(row["old_epoch"]),
            up_to_message_id=row["up_to_message_id"],
            session_version=int(row["session_version"]),
            forget_generation=int(row["forget_generation"]),
            payload=dict(row["payload"] or {}),
            active_skills=tuple(row["active_skills"] or ()),
            created_at=row["created_at"],
        )

    @staticmethod
    def _can_prepare_in(conn: Any, user_id: str, session_id: str, generation: int) -> bool:
        return fetch_one(
            conn,
            """
            select 1 from assistant_session s
            left join memory_forget_gen g on g.user_id = s.user_id
            where s.user_id = %s and s.session_id = %s and coalesce(g.gen, 0) = %s
              and not exists (select 1 from forget_request r
                              where r.user_id = s.user_id and r.state <> 'committed')
            """,
            (user_id, session_id, generation),
        ) is not None

    def can_prepare_compact(self, user_id: str, session_id: str, generation: int) -> bool:
        with self._pool.connection() as conn:
            return self._can_prepare_in(conn, user_id, session_id, generation)

    def save_prepared_compact(self, item: PreparedCompact) -> None:
        with self._pool.connection() as conn, conn.transaction():
            # Serialize the final check and upsert with forget's generation bump and purge.
            xact_lock(conn, "memory:user:" + item.user_id)
            if not self._can_prepare_in(conn, item.user_id, item.session_id, item.forget_generation):
                return
            conn.execute(
                """
                insert into assistant_prepared_compact
                  (session_id, user_id, old_epoch, up_to_message_id, session_version,
                   forget_generation, payload, active_skills, created_at)
                values (%s, %s, %s, %s, %s, %s, %s, %s, %s)
                on conflict (session_id) do update set
                  user_id = excluded.user_id,
                  old_epoch = excluded.old_epoch,
                  up_to_message_id = excluded.up_to_message_id,
                  session_version = excluded.session_version,
                  forget_generation = excluded.forget_generation,
                  payload = excluded.payload,
                  active_skills = excluded.active_skills,
                  created_at = excluded.created_at
                """,
                (
                    item.session_id,
                    item.user_id,
                    item.old_epoch,
                    item.up_to_message_id,
                    item.session_version,
                    item.forget_generation,
                    Jsonb(item.payload),
                    Jsonb(list(item.active_skills)),
                    item.created_at,
                ),
            )

    def delete_prepared_compact(self, session_id: str) -> None:
        with self._pool.connection() as conn, conn.transaction():
            conn.execute("delete from assistant_prepared_compact where session_id = %s", (session_id,))

    def get_autodream_state(self, user_id: str) -> AutoDreamState:
        with self._pool.connection() as conn:
            row = fetch_one(
                conn,
                "select user_id, last_run_at, watermark_seq, watermark_at, watermark_session_id, "
                "running_run_id, running_started_at, last_status, last_error "
                "from memory_autodream_state where user_id = %s",
                (user_id,),
            )
        if not row:
            return AutoDreamState(user_id=user_id)
        return AutoDreamState(
            user_id=row["user_id"],
            last_run_at=row["last_run_at"],
            watermark_seq=int(row["watermark_seq"]),
            watermark_at=row["watermark_at"],
            watermark_session_id=str(row["watermark_session_id"] or ""),
            running_run_id=row["running_run_id"],
            running_started_at=row["running_started_at"],
            last_status=row["last_status"],
            last_error=row["last_error"],
        )

    def try_claim_autodream(self, user_id: str, run_id: str, *, now: datetime, stale_after_s: int = 900) -> bool:
        with self._pool.connection() as conn, conn.transaction():
            row = fetch_one(
                conn,
                "select running_run_id, running_started_at from memory_autodream_state "
                "where user_id = %s for update",
                (user_id,),
            )
            if row is None:
                inserted = fetch_one(
                    conn,
                    """
                    insert into memory_autodream_state
                      (user_id, running_run_id, running_started_at, last_status, last_error, updated_at)
                    values (%s, %s, %s, 'running', '', %s)
                    on conflict (user_id) do nothing
                    returning user_id
                    """,
                    (user_id, run_id, now, now),
                )
                if inserted is not None:
                    return True
                row = fetch_one(
                    conn,
                    "select running_run_id, running_started_at from memory_autodream_state "
                    "where user_id = %s for update",
                    (user_id,),
                )
                if row is None:
                    return False
            if (
                row["running_run_id"]
                and row["running_started_at"] is not None
                and (now - row["running_started_at"]).total_seconds() < stale_after_s
            ):
                return False
            conn.execute(
                """
                update memory_autodream_state
                set running_run_id = %s, running_started_at = %s, last_status = 'running',
                    last_error = '', updated_at = %s
                where user_id = %s
                """,
                (run_id, now, now, user_id),
            )
            return True

    def finish_autodream(
        self,
        user_id: str,
        run_id: str,
        *,
        status: str,
        now: datetime,
        new_watermark_seq: int | None = None,
        new_watermark_at: datetime | None = None,
        new_watermark_session_id: str | None = None,
        error: str = "",
    ) -> bool:
        with self._pool.connection() as conn, conn.transaction():
            row = fetch_one(
                conn,
                "select last_run_at, watermark_seq, watermark_at, watermark_session_id, running_run_id "
                "from memory_autodream_state where user_id = %s for update",
                (user_id,),
            )
            if row is None or row["running_run_id"] != run_id:
                return False
            updated = conn.execute(
                """
                update memory_autodream_state
                set last_run_at = %s,
                    watermark_seq = %s,
                    watermark_at = %s,
                    watermark_session_id = %s,
                    running_run_id = null,
                    running_started_at = null,
                    last_status = %s,
                    last_error = %s,
                    updated_at = %s
                where user_id = %s and running_run_id = %s
                """,
                (
                    now if status == "ok" else row["last_run_at"],
                    new_watermark_seq if new_watermark_seq is not None else int(row["watermark_seq"]),
                    new_watermark_at if new_watermark_at is not None else row["watermark_at"],
                    (
                        new_watermark_session_id
                        if new_watermark_session_id is not None
                        else str(row["watermark_session_id"] or "")
                    ),
                    status,
                    error[:500],
                    now,
                    user_id,
                    run_id,
                ),
            ).rowcount
            return updated > 0

    def commit_autodream(
        self,
        user_id: str,
        run_id: str,
        *,
        expected_forget_gen: int,
        ops: Sequence[StagedMemoryOp],
        now: datetime,
        new_watermark_seq: int,
        new_watermark_at: datetime | None,
        new_watermark_session_id: str | None = None,
    ) -> AutoDreamCommitResult:
        """Atomically verify forget lock/generation, run_id ownership, and file versions, then
        apply all staged AutoDream file ops and advance watermark in one DB transaction."""
        conflict_reason: str | None = None
        with self._pool.connection() as conn:
            try:
                with conn.transaction():
                    # Share the user's forget/memory advisory lock so forget and AutoDream
                    # commit strictly serialize in either order without holding DB locks during LLM calls.
                    xact_lock(conn, "memory:user:" + user_id)

                    st_row = fetch_one(
                        conn,
                        "select last_run_at, watermark_seq, watermark_at, watermark_session_id, running_run_id "
                        "from memory_autodream_state where user_id = %s for update",
                        (user_id,),
                    )
                    if st_row is None or st_row["running_run_id"] != run_id:
                        return AutoDreamCommitResult(status="stale_run", reason="stale_run_id")

                    reason = _forget_conflict(conn, user_id, expected_forget_gen)
                    if reason is not None:
                        conn.execute(
                            """
                            update memory_autodream_state
                            set running_run_id = null,
                                running_started_at = null,
                                last_status = 'aborted_forget_race',
                                last_error = %s,
                                updated_at = %s
                            where user_id = %s and running_run_id = %s
                            """,
                            (reason, now, user_id, run_id),
                        )
                        return AutoDreamCommitResult(status="aborted_forget_race", reason=reason)

                    written: list[str] = []
                    deleted: list[str] = []
                    for op in ops:
                        norm_slug = normalize_slug(op.slug)
                        cur_row = fetch_one(
                            conn,
                            "select user_id, slug, kind, title, content, version, sha256, updated_by, updated_at "
                            "from memory_file where user_id = %s and slug = %s for update",
                            (user_id, norm_slug),
                        )
                        cur = _row_to_file(cur_row) if cur_row else None
                        cur_v = cur.version if cur is not None else 0
                        if cur_v != op.base_version:
                            raise StateConflict(
                                f"memory_file {norm_slug} version mismatch: expected {op.base_version}, got {cur_v}"
                            )
                        if op.op == "write":
                            checked = guard_write(
                                existing=cur.content if cur else None,
                                candidate=op.content,
                                actor="autodream",
                                slug=norm_slug,
                            )
                            sha = content_sha256(checked)
                            new_title = op.title or (cur.title if cur else norm_slug)
                            if cur is None:
                                inserted = fetch_one(
                                    conn,
                                    """
                                    insert into memory_file
                                      (user_id, slug, kind, title, content, version, sha256, updated_by, updated_at)
                                    values (%s, %s, %s, %s, %s, 1, %s, 'autodream', %s)
                                    on conflict (user_id, slug) do nothing
                                    returning slug
                                    """,
                                    (user_id, norm_slug, op.kind, new_title, checked, sha, now),
                                )
                                if inserted is None:
                                    raise StateConflict(
                                        f"memory_file {norm_slug} created concurrently during autodream commit"
                                    )
                            else:
                                conn.execute(
                                    """
                                    update memory_file
                                    set kind = %s, title = %s, content = %s, version = version + 1,
                                        sha256 = %s, updated_by = 'autodream', updated_at = %s
                                    where user_id = %s and slug = %s
                                    """,
                                    (op.kind, new_title, checked, sha, now, user_id, norm_slug),
                                )
                            if norm_slug not in written:
                                written.append(norm_slug)
                        elif op.op == "delete":
                            if cur is None:
                                continue
                            _assert_deletable(cur, "autodream")
                            conn.execute(
                                "delete from memory_file where user_id = %s and slug = %s",
                                (user_id, norm_slug),
                            )
                            if norm_slug not in deleted:
                                deleted.append(norm_slug)

                    conn.execute(
                        """
                        update memory_autodream_state
                        set last_run_at = %s,
                            watermark_seq = %s,
                            watermark_at = %s,
                            watermark_session_id = %s,
                            running_run_id = null,
                            running_started_at = null,
                            last_status = 'ok',
                            last_error = '',
                            updated_at = %s
                        where user_id = %s and running_run_id = %s
                        """,
                        (
                            now,
                            new_watermark_seq,
                            new_watermark_at if new_watermark_at is not None else st_row["watermark_at"],
                            (
                                new_watermark_session_id
                                if new_watermark_session_id is not None
                                else str(st_row["watermark_session_id"] or "")
                            ),
                            now,
                            user_id,
                            run_id,
                        ),
                    )
                    return AutoDreamCommitResult(
                        status="ok",
                        files_written=tuple(written),
                        files_deleted=tuple(deleted),
                    )
            except StateConflict as exc:
                conflict_reason = str(exc)

        assert conflict_reason is not None
        self.finish_autodream(user_id, run_id, status="failed", now=now, error=conflict_reason)
        return AutoDreamCommitResult(status="version_conflict", reason=conflict_reason)
