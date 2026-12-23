"""/assistant/memory/*: G5 Markdown memory migration, manual AutoDream, and file listing."""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from evowiki.contracts.memory import MemoryFile, MemoryFileKind
from evowiki.goals.profile_note import Profile
from evowiki.memory.files_store import AutoDreamState, MemoryFileStore
from evowiki.memory.markdown import MemoryCapacityError, content_sha256, normalize_slug
from evowiki.memory.migration import (
    execute_migration,
    get_migration_record,
    has_legacy_profile_data,
    initialize_new_user_memory,
    is_user_migrated,
    preview_migration,
)
from evowiki.memory.store import PgMemoryStore
from evowiki.profile.store import PgProfileStore
from evowiki.service.deps import Services, get_services
from evowiki.service.routes_users import registered_user
from evowiki.store.db import StateConflict

router = APIRouter(prefix="/assistant/memory")
Svc = Annotated[Services, Depends(get_services)]
User = Annotated[str, Depends(registered_user)]

_VAULT_ID_PATTERN = r"^[A-Za-z0-9_.-]{1,64}$"


class UnknownSectionOut(BaseModel):
    model_config = ConfigDict(frozen=True)

    heading: str
    lines: tuple[str, ...]


class MemoryMigrationPreviewOut(BaseModel):
    model_config = ConfigDict(frozen=True)

    user_id: str
    vault_id: str
    migrated: bool
    migration_status: str
    has_legacy_data: bool
    uses_autodream: bool
    source_version: str
    target_baseline_sha: str
    mapped_pinned_lines: tuple[str, ...]
    unknown_sections: tuple[UnknownSectionOut, ...]
    skipped_derived_sections: tuple[str, ...]
    conflicts: tuple[str, ...]
    candidate_content: str
    candidate_sha256: str
    parity_ok: bool


class MemoryMigrationExecuteIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    vault_id: str = Field(default="default", pattern=_VAULT_ID_PATTERN)
    legacy_markdown: str | None = Field(default=None, max_length=200_000)
    expected_baseline_sha: str | None = Field(default=None, max_length=128)
    mode: Literal["auto", "migrate", "initialize_new_user"] = "auto"


class MemoryMigrationResultOut(BaseModel):
    model_config = ConfigDict(frozen=True)

    status: Literal["completed", "already_completed", "conflict"]
    user_id: str
    vault_id: str
    migrated: bool
    memory_sha256: str
    conflicts: tuple[str, ...] = ()
    unknown_sections: tuple[UnknownSectionOut, ...] = ()


class AutoDreamStateOut(BaseModel):
    model_config = ConfigDict(frozen=True)

    last_run_at: datetime | None = None
    watermark_seq: int = 0
    watermark_at: datetime | None = None
    watermark_session_id: str = ""
    last_status: str = "idle"
    running: bool = False


class AutoDreamTriggerOut(BaseModel):
    model_config = ConfigDict(frozen=True)

    status: str
    run_id: str = ""
    reason: str = ""
    sessions_scanned: int = 0
    files_written: tuple[str, ...] = ()
    files_deleted: tuple[str, ...] = ()
    tool_calls: int = 0
    watermark_seq: int = 0
    watermark_at: datetime | None = None
    watermark_session_id: str = ""


class MemoryFileOut(BaseModel):
    model_config = ConfigDict(frozen=True)

    slug: str
    kind: MemoryFileKind
    title: str
    version: int
    sha256: str
    updated_by: str
    updated_at: datetime
    content: str | None = None


class MemoryFilePutIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    content: str = Field(max_length=200_000)
    expected_version: int = Field(ge=0, strict=True, description="Use 0 to create or the last synchronized version to update.")
    title: str | None = Field(default=None, max_length=120)
    force: bool = False


class MemoryFilesOut(BaseModel):
    model_config = ConfigDict(frozen=True)

    migrated: bool
    autodream: AutoDreamStateOut
    files: tuple[MemoryFileOut, ...]


def _check_visibility(svc: Services, files: MemoryFileStore, uid: str, expected: int | None = None) -> int:
    """Hide unstructured files until erasure finishes, including reads spanning a commit."""
    if getattr(svc, "pool", None) is not None:
        hidden = PgMemoryStore(svc.pool).hidden(uid)
        if hidden.paused or hidden.unbounded:
            raise HTTPException(status_code=409, detail="Memory erasure in progress.")
    generation = files.forget_generation(uid)
    if expected is not None and generation != expected:
        raise HTTPException(status_code=409, detail="Memory changed during read. Retry.")
    return generation


def _file_out(rec: MemoryFile, *, include_content: bool = True) -> MemoryFileOut:
    return MemoryFileOut(
        slug=rec.slug,
        kind=rec.kind,
        title=rec.title,
        version=rec.version,
        sha256=rec.sha256,
        updated_by=rec.updated_by,
        updated_at=rec.updated_at,
        content=rec.content if include_content else None,
    )


def _autodream_state_out(st: AutoDreamState) -> AutoDreamStateOut:
    return AutoDreamStateOut(
        last_run_at=st.last_run_at,
        watermark_seq=st.watermark_seq,
        watermark_at=st.watermark_at,
        watermark_session_id=st.watermark_session_id,
        last_status=st.last_status,
        running=bool(st.running_run_id),
    )


@router.get("/migration", response_model=MemoryMigrationPreviewOut)
def get_memory_migration(
    svc: Svc,
    uid: User,
    vault_id: Annotated[str, Query(pattern=_VAULT_ID_PATTERN)] = "default",
) -> MemoryMigrationPreviewOut:
    """Dry-run preview and current migration status for `uid` (zero writes)."""
    files = svc.memory_files
    generation = _check_visibility(svc, files, uid)
    migrated = is_user_migrated(svc.pool, uid) if getattr(svc, "pool", None) is not None else False
    local = vault_id.startswith("local-md-")
    profile = Profile() if local and migrated else PgProfileStore(svc.pool, svc.clock).get(uid)
    forgotten = PgMemoryStore(svc.pool).forgotten_words(uid)
    prev = preview_migration(
        user_id=uid,
        vault_id=vault_id,
        profile=profile,
        memory_store=files,
        forgotten_terms=forgotten,
    )
    row = get_migration_record(svc.pool, uid, vault_id=vault_id) if getattr(svc, "pool", None) is not None else None
    status = str(row["status"]) if row is not None else ("completed" if migrated and not local else "not_started")
    _check_visibility(svc, files, uid, generation)
    return MemoryMigrationPreviewOut(
        user_id=uid,
        vault_id=vault_id,
        migrated=migrated,
        migration_status=status,
        has_legacy_data=has_legacy_profile_data(profile),
        uses_autodream=migrated,
        source_version=prev.source_version,
        target_baseline_sha=prev.target_baseline_sha,
        mapped_pinned_lines=prev.mapped_pinned_lines,
        unknown_sections=tuple(UnknownSectionOut(heading=u.heading, lines=u.lines) for u in prev.unknown_sections),
        skipped_derived_sections=prev.skipped_derived_sections,
        conflicts=prev.conflicts,
        candidate_content=prev.candidate_content,
        candidate_sha256=prev.candidate_sha256,
        parity_ok=prev.parity_ok,
    )


@router.post(
    "/migration",
    response_model=MemoryMigrationResultOut,
    responses={409: {"model": MemoryMigrationResultOut}},
)
def post_memory_migration(
    svc: Svc,
    uid: User,
    body: MemoryMigrationExecuteIn | None = None,
) -> MemoryMigrationResultOut | JSONResponse:
    """Execute lossless, idempotent migration (or new-user initialization) for `uid`."""
    req = body or MemoryMigrationExecuteIn()
    files = svc.memory_files
    generation = _check_visibility(svc, files, uid)
    profile = PgProfileStore(svc.pool, svc.clock).get(uid)
    forgotten = PgMemoryStore(svc.pool).forgotten_words(uid)
    now = svc.clock()
    pool = getattr(svc, "pool", None)

    # Each explicitly confirmed local source has its own receipt, independent of new-user setup.
    if req.vault_id.startswith("local-md-"):
        if (not req.legacy_markdown or req.mode != "migrate" or req.expected_baseline_sha is None
                or req.vault_id != "local-md-" + content_sha256(req.legacy_markdown)[:48]):
            raise HTTPException(status_code=422, detail="Invalid legacy import or missing preview.")
        if pool is not None and is_user_migrated(pool, uid):
            profile = Profile()  # Never re-import server profile entries the user has since removed.
            receipt = get_migration_record(pool, uid, vault_id=req.vault_id)
            if receipt and receipt["status"] == "completed":
                current = files.get(uid, "MEMORY")
                _check_visibility(svc, files, uid, generation)
                return MemoryMigrationResultOut(
                    status="already_completed", user_id=uid, vault_id=req.vault_id,
                    migrated=True, memory_sha256=current.sha256 if current else "",
                    conflicts=(), unknown_sections=(),
                )
    has_legacy = has_legacy_profile_data(profile, legacy_markdown=req.legacy_markdown)
    if req.mode == "initialize_new_user" or (
        req.mode == "auto" and not has_legacy and req.expected_baseline_sha is None
    ):
        res = initialize_new_user_memory(
            user_id=uid,
            memory_store=files,
            profile=profile,
            legacy_markdown=req.legacy_markdown,
            vault_id=req.vault_id,
            pool=pool,
            now=now,
        )
    else:
        res = execute_migration(
            user_id=uid,
            vault_id=req.vault_id,
            profile=profile,
            memory_store=files,
            legacy_markdown=req.legacy_markdown,
            forgotten_terms=forgotten,
            expected_baseline_sha=req.expected_baseline_sha,
            expected_forget_gen=generation,
            pool=pool,
            now=now,
        )

    _check_visibility(svc, files, uid, generation)
    migrated = is_user_migrated(pool, uid) if pool is not None else res.status in ("completed", "already_completed")
    out = MemoryMigrationResultOut(
        status=res.status,
        user_id=res.user_id,
        vault_id=res.vault_id,
        migrated=migrated,
        memory_sha256=res.memory_sha256,
        conflicts=res.conflicts,
        unknown_sections=tuple(UnknownSectionOut(heading=u.heading, lines=u.lines) for u in res.unknown_sections),
    )
    if res.status == "conflict":
        return JSONResponse(status_code=409, content=out.model_dump(mode="json"))
    return out


@router.post("/autodream", response_model=AutoDreamTriggerOut)
def post_memory_autodream(svc: Svc, uid: User) -> AutoDreamTriggerOut:
    """Manually trigger one bounded, forget-safe AutoDream consolidation pass for `uid`."""
    assistant = svc.assistant
    if assistant is None:
        raise HTTPException(status_code=503, detail="请切换模型重试")
    out = assistant.run_autodream(uid, manual=True)
    if out is None:
        raise HTTPException(status_code=503, detail="AutoDream is unavailable.")
    st = svc.memory_files.get_autodream_state(uid)
    return AutoDreamTriggerOut(
        status=out.status,
        run_id=out.run_id,
        reason=out.reason,
        sessions_scanned=out.sessions_scanned,
        files_written=tuple(out.files_written),
        files_deleted=tuple(out.files_deleted),
        tool_calls=out.tool_calls,
        watermark_seq=st.watermark_seq,
        watermark_at=st.watermark_at,
        watermark_session_id=st.watermark_session_id,
    )


@router.get("/files", response_model=MemoryFilesOut)
def list_memory_files(
    svc: Svc,
    uid: User,
    kind: MemoryFileKind | None = None,
    slug: str | None = None,
    include_content: bool = True,
) -> MemoryFilesOut:
    """List or view canonical `MEMORY.md` and `topics/<slug>.md` files for `uid`."""
    files = svc.memory_files
    generation = _check_visibility(svc, files, uid)
    if slug is not None:
        raw = slug.strip()
        try:
            norm = "MEMORY" if raw.upper() == "MEMORY" else normalize_slug(raw)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail="Invalid memory file slug.") from exc
        rec = files.get(uid, norm)
        if rec is None:
            raise HTTPException(status_code=404, detail="Memory file not found.")
        rows = [rec]
    else:
        rows = files.list_files(uid, kind=kind)
    migrated = is_user_migrated(svc.pool, uid) if getattr(svc, "pool", None) is not None else False
    st = files.get_autodream_state(uid)
    _check_visibility(svc, files, uid, generation)
    return MemoryFilesOut(
        migrated=migrated,
        autodream=_autodream_state_out(st),
        files=tuple(_file_out(r, include_content=include_content) for r in rows),
    )


@router.get("/files/{slug}", response_model=MemoryFileOut)
def get_memory_file(slug: str, svc: Svc, uid: User) -> MemoryFileOut:
    """Read one canonical Markdown memory file (`MEMORY` or topic slug) for `uid`."""
    raw = slug.strip()
    try:
        norm = "MEMORY" if raw.upper() == "MEMORY" else normalize_slug(raw)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail="Invalid memory file slug.") from exc
    files = svc.memory_files
    generation = _check_visibility(svc, files, uid)
    rec = files.get(uid, norm)
    _check_visibility(svc, files, uid, generation)
    if rec is None:
        raise HTTPException(status_code=404, detail="Memory file not found.")
    return _file_out(rec, include_content=True)


def _infer_title(norm: str, content: str, explicit_title: str | None, existing: MemoryFile | None) -> str:
    if explicit_title is not None and explicit_title.strip():
        return explicit_title.strip()
    if existing is not None and existing.title:
        return existing.title
    for ln in content.replace("\r\n", "\n").splitlines():
        s = ln.strip()
        if s.startswith("# "):
            heading = s[2:].strip()
            if heading:
                return heading[:120]
    return "全局记忆" if norm == "MEMORY" else norm


@router.put(
    "/files/{slug}",
    response_model=MemoryFileOut,
    responses={409: {"description": "Version conflict or memory limit exceeded with merge_diff."}},
)
def put_memory_file(
    slug: str,
    body: MemoryFilePutIn,
    svc: Svc,
    uid: User,
) -> MemoryFileOut | JSONResponse:
    """Create or update `MEMORY` or `topics/<slug>.md` with optimistic concurrency and C05
    capacity guards (`user_pinned` is never silently truncated; returns structured `merge_diff`)."""
    raw = slug.strip()
    try:
        norm = "MEMORY" if raw.upper() == "MEMORY" else normalize_slug(raw)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail="Invalid memory file slug.") from exc

    files = svc.memory_files
    generation = _check_visibility(svc, files, uid)

    def conflict(**payload: object) -> JSONResponse:
        # Erasure can start without changing the generation until commit. Recheck
        # visibility after assembling any conflict that can contain memory text.
        response = JSONResponse(status_code=409, content=payload)
        _check_visibility(svc, files, uid, generation)
        return response

    def version_conflict(current: MemoryFile | None) -> JSONResponse:
        return conflict(
            code="version_conflict",
            detail="Memory file was modified concurrently.",
            current=_file_out(current, include_content=True).model_dump(mode="json") if current is not None else None,
        )

    existing = files.get(uid, norm)
    cur_v = existing.version if existing is not None else 0
    if cur_v != body.expected_version:
        return version_conflict(existing)

    kind: MemoryFileKind = "index" if norm == "MEMORY" else "topic"
    title = _infer_title(norm, body.content, body.title, existing)
    try:
        rec = files.put(
            uid,
            norm,
            body.content,
            kind=kind,
            title=title,
            actor="user",
            expected_version=body.expected_version,
            expected_forget_gen=generation,
            now=svc.clock(),
        )
    except MemoryCapacityError as exc:
        return conflict(
            code="memory_limit_exceeded",
            detail=str(exc),
            reason=exc.reason,
            merge_diff=exc.merge_diff.to_dict() if exc.merge_diff is not None else None,
        )
    except StateConflict:
        return version_conflict(files.get(uid, norm))

    _check_visibility(svc, files, uid, generation)
    return _file_out(rec, include_content=True)
