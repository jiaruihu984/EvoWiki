"""/wiki/sources: upload (file / url / pasted text), list, detail, import progress (SSE), the
original, uses, rename, delete, retry. Every query is scoped to the caller; another user's
source is a 404. User-facing details are Chinese.

Import runs (`sources.importer`): an upload whose only use is `ask` (a chat attachment) is read
in mode "ask"; anything else in mode "full". A retry and the first learning use of an ask-only
source bump the source's run generation and start the next run (`sources.uses.next_run` /
`start_next`, which retries a run that cannot start durably); what earlier runs read or
summarized is reused, not paid again.
Every upload ends with the 30-day sweep of chat attachments nobody kept (Q7)."""

import logging
import unicodedata
from collections.abc import Iterator
from dataclasses import asdict
from typing import Annotated, get_args
from urllib.parse import quote

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query, Request, Response
from fastapi.sse import EventSourceResponse
from pydantic import BaseModel, Field, field_validator
from pydantic_core import PydanticCustomError
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import UploadFile
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.formparsers import MultiPartException

from evowiki.service.deps import Services, get_services
from evowiki.service.routes_users import registered_user
from evowiki.service.routes_wiki import Events, item_events
from evowiki.service.source_schemas import (
    SectionEditIn,
    SourceDetail,
    SourceOut,
    SourcePatchIn,
    SourcePreview,
    UseIn,
    UseOut,
    source_detail,
    source_out,
)
from evowiki.sources import config, store
from evowiki.sources import uses as material_uses
from evowiki.sources.add_source import (
    AddRefused,
    TooLarge,
    UnsupportedFile,
    add_source,
    too_large_detail,
)
from evowiki.sources.cleanup import sweep_ask_attachments
from evowiki.sources.fetch_url import Fetcher
from evowiki.sources.importer import ImportJob
from evowiki.sources.models import SourceRow, Use
from evowiki.sources.parse import default_fetcher
from evowiki.sources.runs import (
    MSG_INTERRUPTED,
    MSG_LAYOUT_INTERRUPTED,
    MSG_RUN_IN_PROGRESS,
    MSG_STATUS_UNKNOWN,
    run_state,
)
from evowiki.sources.search import diagnose_search
from evowiki.sources.titles import TITLE_MAX, clean_title
from evowiki.store.locks import user_writer
from evowiki.wikiapp import source_events
from evowiki.wikiapp.exam_view import exam_summary

Svc = Annotated[Services, Depends(get_services)]
User = Annotated[str, Depends(registered_user)]
router = APIRouter(prefix="/wiki")

MSG_NOT_FOUND = "未找到该资料"
MSG_BAD_FORM = "无法读取上传的内容，请重新添加"
MSG_BAD_USE = "不支持该用途"
MSG_STILL_READING = "资料正在读取，请读取完成后再修改目录"
MSG_NO_SECTION = "目录中不存在该节"
MSG_NO_RETRY = "该资料无需重试"
_FORM_OVERHEAD = 1 << 20      # multipart framing and the small fields, on top of the cap
log = logging.getLogger(__name__)
_EXT_BY_MIME = {
    "application/pdf": ".pdf", "text/markdown": ".md", "text/plain": ".txt",
    "image/png": ".png", "image/jpeg": ".jpg", "image/webp": ".webp",
    "text/html": ".html", "application/json": ".json",
    "application/vnd.openxmlformats-officedocument.presentationml.presentation": ".pptx",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document": ".docx",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet": ".xlsx"}


def get_fetcher(request: Request) -> Fetcher:
    """The URL fetcher: `app.state.source_fetcher` when set (tests), else the guarded real one."""
    return getattr(request.app.state, "source_fetcher", None) or default_fetcher()


def _too_big() -> HTTPException:
    return HTTPException(413, too_large_detail())


def _live(conn, uid: str, source_id: str) -> SourceRow:
    row = store.get_source(conn, uid, source_id)
    if row is None or row.deleted_at is not None:
        raise HTTPException(404, MSG_NOT_FOUND)
    return row


def _reconcile_out[T: SourceOut](svc: Services, uid: str, row: SourceRow, out: T) -> T:
    """When a live row has no recorded `end`, distinguish active vs terminated vs unknown so the
    UI exposes retry for terminated or never-submitted jobs, never on active or unknown runs."""
    if row.deleted_at is not None or row.status == "failed" or (row.status != "reading" and "end" in row.progress):
        return out
    state = run_state(uid, row.source_id, row.run_gen, runs=svc.sources)
    if state in ("terminated", "missing"):
        note = (MSG_LAYOUT_INTERRUPTED if row.status in ("ready", "partial") and row.text_first
                else MSG_INTERRUPTED)
        return out.model_copy(update={"can_retry": True, "note": out.note or note})
    if state == "unknown":
        return out.model_copy(update={"can_retry": False, "note": out.note or MSG_STATUS_UNKNOWN})
    return out


@router.post("/sources", response_model=SourceOut, status_code=201)
async def post_source(request: Request, response: Response, svc: Svc, uid: User,
                      fetcher: Annotated[Fetcher, Depends(get_fetcher)]) -> SourceOut:
    """multipart: one of `file` / `url` / `text`; optional title, origin, use, goal_id, page_id,
    session_id. The form is parsed here (not by FastAPI) so pasted text may be as large as the
    cap instead of Starlette's 1 MB field limit."""
    cap = config.max_bytes()
    declared = request.headers.get("content-length", "")
    if declared.isdigit() and int(declared) > cap + _FORM_OVERHEAD:
        raise _too_big()                        # refuse before the body is read
    try:
        form = await request.form(max_part_size=cap + 1, max_files=1)
    except (MultiPartException, StarletteHTTPException) as e:
        # Starlette turns a parser refusal into HTTPException(400, "... exceeded maximum size")
        detail = str(getattr(e, "detail", e))
        if "exceeded maximum size" in detail:
            raise _too_big() from e
        raise HTTPException(422, MSG_BAD_FORM) from e
    try:
        fields = {k: v for k, v in form.items() if isinstance(v, str)}
        file = next((v for v in form.values() if isinstance(v, UploadFile)), None)
        if file is not None and not file.filename:
            file = None
        use = fields.get("use") or None
        if use is not None and use not in get_args(Use):
            raise HTTPException(422, MSG_BAD_USE)
        row, created = await run_in_threadpool(_import, svc, uid, fetcher, file, fields, use)
    finally:
        await form.close()
    try:                         # Q7: never in the way of the upload itself
        await run_in_threadpool(sweep_ask_attachments, svc.pool, svc.sources, svc.clock())
    except Exception:
        log.exception("the chat attachment cleanup after an upload failed")
    response.status_code = 201 if created else 200
    with svc.pool.connection() as conn:
        return _reconcile_out(svc, uid, row, source_out(row, store.uses_of(conn, uid, row.source_id)))


def _import(svc: Services, uid: str, fetcher: Fetcher, file: UploadFile | None,
            fields: dict[str, str], use: str | None) -> tuple[SourceRow, bool]:
    """`add_source` with its refusals as HTTP errors (`routes_revise` imports through it too)."""
    try:
        row, created = add_source(svc.pool, svc.sources, uid, fetcher=fetcher, upload=file,
                                  fields=fields, use=use, clock=svc.clock, new_id=svc.new_id,
                                  source_added=source_events.source_added)
    except TooLarge as e:
        raise HTTPException(413, e.detail) from e
    except UnsupportedFile as e:
        raise HTTPException(415, e.detail) from e
    except AddRefused as e:
        raise HTTPException(422, e.detail) from e
    except material_uses.RunNotStarted as e:
        raise HTTPException(503, e.detail) from e
    # same-content re-upload without a use on a usable source whose layout/import run ended
    # with error or was confirmed terminated resumes layout while preserving the existing source.
    if not created and use is None and row.status in ("ready", "partial"):
        rerun: ImportJob | None = None
        with user_writer(svc.pool, uid) as tx:
            cur = store.get_source(tx.conn, uid, row.source_id)
            if cur is not None and cur.deleted_at is None and cur.status in ("ready", "partial"):
                end = cur.progress.get("end")
                interrupted = (end == "error" or (
                    end is None
                    and run_state(uid, cur.source_id, cur.run_gen, runs=svc.sources) == "terminated"))
                if interrupted:
                    rerun = material_uses.next_run(tx.conn, uid, cur, mode="full")
        if rerun is not None:
            _start_next(svc, rerun)
            with svc.pool.connection() as conn:
                row = store.get_source(conn, uid, row.source_id) or row
    return row, created


@router.get("/sources", response_model=list[SourceOut])
def list_sources(svc: Svc, uid: User) -> list[SourceOut]:
    """参数 → 资料: a chat attachment nobody kept (only ever used to ask) stays in its
    conversation (C4); it is listed once it has another use."""
    with svc.pool.connection() as conn:
        uses = store.uses_of_all(conn, uid)
        rows = [(r, uses.get(r.source_id, [])) for r in store.list_sources(conn, uid)]
    return [_reconcile_out(svc, uid, r, source_out(r, u))
            for r, u in rows if not material_uses.ask_only(u, origin=r.origin)]


class SourceSearchIn(BaseModel):
    query: str = Field(min_length=1, max_length=2000, pattern=r"\S")
    source_ids: list[str] | None = Field(default=None, max_length=500)
    k: int = Field(default=8, ge=1, le=30)


class SourceSearchHit(BaseModel):
    chunk_id: str
    source_id: str
    section_id: str
    page: int | None
    text: str
    score: float


class SourceSearchDiagnostics(BaseModel):
    cache_hit: bool
    source_count: int
    chunk_count: int
    vector_hits: int
    lexical_hits: int
    elapsed_ms: float
    embedder_id: str
    model_version: str
    dim: int


class SourceSearchOut(BaseModel):
    hits: list[SourceSearchHit]
    diagnostics: SourceSearchDiagnostics


@router.post("/sources/search", response_model=SourceSearchOut)
def search_materials(body: SourceSearchIn, svc: Svc, uid: User) -> SourceSearchOut:
    """Search the caller's material and expose retrieval coverage and cache diagnostics."""
    result = diagnose_search(svc.pool, uid, body.query, embedder=svc.material_embedder,
                             source_ids=body.source_ids, k=body.k)
    return SourceSearchOut.model_validate(asdict(result))


@router.get("/sources/{source_id}", response_model=SourceDetail)
def get_source(source_id: str, svc: Svc, uid: User) -> SourceDetail:
    with svc.pool.connection() as conn:
        row = _live(conn, uid, source_id)
        secs = store.sections(conn, uid, source_id)
        uses = store.uses_of(conn, uid, source_id)
        exam = exam_summary(conn, uid, source_id)
    return _reconcile_out(svc, uid, row, source_detail(row, uses, secs, exam))


@router.get("/sources/{source_id}/preview")
def preview_source(source_id: str, svc: Svc, uid: User,
                   offset: Annotated[int, Query(ge=0, le=10_000_000)] = 0) -> SourcePreview:
    limit = 10
    with svc.pool.connection() as conn:
        _live(conn, uid, source_id)
        rows = store.preview_chunks(conn, uid, source_id, offset, limit + 1)
    return SourcePreview(chunks=rows[:limit], next_offset=offset + limit if len(rows) > limit else None)


def _invalid_title(title: str) -> bool:
    return (len(title) > TITLE_MAX or not clean_title(title)
            or any(unicodedata.category(c) in ("Cc", "Cf") for c in title))


class RenameSourceIn(SourcePatchIn):
    @field_validator("title", mode="before")
    @classmethod
    def validate_raw_title(cls, value):
        # The shared schema strips whitespace (including tabs and newlines).
        if isinstance(value, str):
            if any(unicodedata.category(c) in ("Cc", "Cf") for c in value):
                raise ValueError(f"资料名须为 1 至 {TITLE_MAX} 个字符，不能含控制字符。")
            if not clean_title(value):
                raise PydanticCustomError("source_title_empty", "A material name cannot be empty.")
            if len(value) > TITLE_MAX:
                raise PydanticCustomError(
                    "source_title_too_long",
                    "A material name can contain at most {limit} characters.",
                    {"limit": TITLE_MAX},
                )
        return value


def _source_changed(tx, svc: Services, source_id: str, *, deleted: bool) -> None:
    from evowiki.store.wiki import append_wiki_events
    from evowiki.wikiapp.events import UsageAdded, UsageRecord
    from evowiki.wikiapp.page_changes import SOURCE_DELETED, SOURCE_RENAMED

    action = SOURCE_DELETED if deleted else SOURCE_RENAMED
    event = UsageAdded(record=UsageRecord(action=action, text=source_id))
    append_wiki_events(tx, [(svc.new_id("wev"), svc.clock(), event.type, event.model_dump(mode="json"))])


@router.patch("/sources/{source_id}", response_model=SourceOut)
def patch_source(source_id: str, body: RenameSourceIn, svc: Svc, uid: User) -> SourceOut:
    with user_writer(svc.pool, uid) as tx:
        _live(tx.conn, uid, source_id)
        if body.title is not None:
            if _invalid_title(body.title):
                raise HTTPException(422, f"资料名须为 1 至 {TITLE_MAX} 个字符，不能含控制字符。")
            store.rename(tx.conn, uid, source_id, clean_title(body.title))
            _source_changed(tx, svc, source_id, deleted=False)
        if body.origin is not None:
            store.set_origin(tx.conn, uid, source_id, body.origin)
        row = _live(tx.conn, uid, source_id)
        uses = store.uses_of(tx.conn, uid, source_id)
    return source_out(row, uses)


@router.patch("/sources/{source_id}/sections", response_model=SourceDetail)
def patch_sections(source_id: str, body: list[SectionEditIn], svc: Svc,
                   uid: User, background: BackgroundTasks) -> SourceDetail:
    """Rename / relevel the material's sections (its 目录). Structure only: nothing is re-cut."""
    with user_writer(svc.pool, uid) as tx:
        row = _live(tx.conn, uid, source_id)
        if row.status not in ("ready", "partial"):
            raise HTTPException(409, MSG_STILL_READING)
        try:
            changed = store.edit_sections(tx.conn, uid, source_id,
                                          [(e.id, e.title, e.depth) for e in body])
        except KeyError as e:
            raise HTTPException(422, MSG_NO_SECTION) from e
        secs = store.sections(tx.conn, uid, source_id)
        uses = store.uses_of(tx.conn, uid, source_id)
        exam = exam_summary(tx.conn, uid, source_id)
    if changed:
        from evowiki.retrieval.embed import PassageEmbedder
        from evowiki.sources.reembed import reembed_source

        if isinstance(svc.material_embedder, PassageEmbedder):
            background.add_task(reembed_source, svc.pool, uid, source_id,
                                svc.material_embedder, gen=row.run_gen)
    return _reconcile_out(svc, uid, row, source_detail(row, uses, secs, exam))


def _progress_events(source_id: str, svc: Svc, uid: User) -> Iterator[Events]:
    with svc.pool.connection() as conn:
        _live(conn, uid, source_id)
    yield from item_events(svc.sources.follow(uid, source_id))


@router.get("/sources/{source_id}/progress", response_class=EventSourceResponse)
def get_progress(events: Annotated[Events, Depends(_progress_events)]) -> Events:
    """SSE (SOURCE_EVENTS): the source's import run, replayed and followed to its end; 404 for a
    source that is not the caller's (or deleted) before the stream opens."""
    yield from events


@router.get("/sources/{source_id}/file")
def get_file(source_id: str, svc: Svc, uid: User) -> Response:
    with svc.pool.connection() as conn:
        row = _live(conn, uid, source_id)
        got = store.get_file(conn, uid, source_id)
    if got is None:
        raise HTTPException(404, MSG_NOT_FOUND)
    data, mime = got
    bare = mime.split(";")[0].strip().lower()
    ext = _EXT_BY_MIME.get(bare, "")
    name = row.title if not ext or row.title.lower().endswith(ext) else row.title + ext
    # A fetched page is someone else's html: never render it inline from the API origin.
    disposition = "attachment" if "html" in bare or "xml" in bare else "inline"
    return Response(data, media_type=mime, headers={
        "Content-Disposition": f"{disposition}; filename*=UTF-8''" + quote(name, safe=""),
        "X-Content-Type-Options": "nosniff"})


@router.post("/sources/{source_id}/uses", response_model=UseOut, status_code=201)
def post_use(source_id: str, body: UseIn, svc: Svc, uid: User) -> UseOut:
    """Records the use (`auto`: the material decides; 409 while it has no sections yet); a
    learning use starts a full import (summaries, every page read) when none is done yet: the
    first one of a chat attachment, or one after a full run that could not start or ended with
    an error. See `sources.uses.needs_full_run`."""
    try:
        added = material_uses.apply_use(svc.pool, svc.sources, uid, source_id, body.use,
                                        svc.clock(), source_events.source_added,
                                        goal_id=body.goal_id, page_id=body.page_id,
                                        session_id=body.session_id)
    except (material_uses.StillReading, material_uses.ReadFailed) as e:
        raise HTTPException(409, e.detail) from e
    except material_uses.RunNotStarted as e:
        raise HTTPException(503, e.detail) from e
    except LookupError as e:
        raise HTTPException(404, MSG_NOT_FOUND) from e
    return UseOut(id=added.use_id, created_at=added.created_at, use=added.use,
                  goal_id=body.goal_id, page_id=body.page_id, session_id=body.session_id)


@router.post("/sources/{source_id}/retry", response_model=SourceOut, status_code=202)
def retry_source(source_id: str, svc: Svc, uid: User) -> SourceOut:
    """A failed import, one that ended with an error after the source became usable (402,
    spending cap, a late crash), or one whose active run was confirmed terminated (including
    text-first layout interruption while `ready`) runs again while preserving the original; an
    actively running `ready`/`partial` layout attaches to the existing run without starting a
    duplicate; transient status query failures fail closed with 503."""
    job: ImportJob | None = None
    attached: SourceOut | None = None
    with user_writer(svc.pool, uid) as tx:
        row = _live(tx.conn, uid, source_id)
        uses = store.uses_of(tx.conn, uid, source_id)
        ask = material_uses.ask_only(uses, origin=row.origin)
        mode = "ask" if ask else "full"
        layout_now = bool(ask and row.text_first)
        late = row.status in ("ready", "partial") and row.progress.get("end") == "error"
        if row.status == "failed" or late:
            job = material_uses.next_run(tx.conn, uid, row, mode=mode, layout_now=layout_now)
        elif row.status == "reading" or "end" not in row.progress:
            state = run_state(uid, row.source_id, row.run_gen, runs=svc.sources)
            if state == "unknown":
                raise HTTPException(503, MSG_STATUS_UNKNOWN)
            if state == "active":
                if row.status == "reading":
                    raise HTTPException(409, MSG_RUN_IN_PROGRESS)
                attached = source_out(row, uses).model_copy(
                    update={"can_retry": False, "note": MSG_RUN_IN_PROGRESS})
            elif state == "terminated":
                job = material_uses.next_run(tx.conn, uid, row, mode=mode, layout_now=layout_now)
            else:
                # "missing": current run_gen was never submitted; start that exact gen idempotently
                # without bumping run_gen so double-clicks never launch a duplicate generation.
                job = ImportJob(user_id=uid, source_id=row.source_id, gen=row.run_gen, mode=mode,
                                keep_sections=row.run_gen > 0, layout_now=layout_now)
        else:
            raise HTTPException(409, MSG_NO_RETRY)
    if attached is not None:
        return attached
    assert job is not None
    _start_next(svc, job)
    return _out(svc, uid, source_id)


def _start_next(svc: Services, job: ImportJob) -> None:
    try:
        material_uses.start_next(svc.pool, svc.sources, job)
    except material_uses.RunNotStarted as e:
        raise HTTPException(503, e.detail) from e


def _out(svc: Services, uid: str, source_id: str) -> SourceOut:
    with svc.pool.connection() as conn:     # an inline run has progressed already
        row = _live(conn, uid, source_id)
        return _reconcile_out(svc, uid, row, source_out(row, store.uses_of(conn, uid, source_id)))


@router.delete("/sources/{source_id}", status_code=204)
def delete_source(source_id: str, svc: Svc, uid: User) -> Response:
    with svc.pool.connection() as conn:
        _live(conn, uid, source_id)
    svc.sources.cancel(uid, source_id)
    with user_writer(svc.pool, uid) as tx:
        if not store.soft_delete(tx.conn, uid, source_id, svc.clock()):
            raise HTTPException(404, MSG_NOT_FOUND)
        _source_changed(tx, svc, source_id, deleted=True)
    return Response(status_code=204)
