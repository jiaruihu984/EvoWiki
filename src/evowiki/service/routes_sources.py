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
from collections.abc import Iterator
from dataclasses import asdict
from typing import Annotated, get_args
from urllib.parse import quote

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query, Request, Response
from fastapi.sse import EventSourceResponse
from pydantic import BaseModel, Field
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import UploadFile
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.formparsers import MultiPartException

from evowiki.service.deps import Services, current_user, get_services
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
    UNTITLED,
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
from evowiki.sources.search import diagnose_search
from evowiki.sources.titles import clean_title
from evowiki.store.locks import user_writer
from evowiki.wikiapp import source_events
from evowiki.wikiapp.exam_view import exam_summary

Svc = Annotated[Services, Depends(get_services)]
User = Annotated[str, Depends(current_user)]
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
        return source_out(row, store.uses_of(conn, uid, row.source_id))


def _import(svc: Services, uid: str, fetcher: Fetcher, file: UploadFile | None,
            fields: dict[str, str], use: str | None) -> tuple[SourceRow, bool]:
    """`add_source` with its refusals as HTTP errors (`routes_revise` imports through it too)."""
    try:
        return add_source(svc.pool, svc.sources, uid, fetcher=fetcher, upload=file,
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


@router.get("/sources", response_model=list[SourceOut])
def list_sources(svc: Svc, uid: User) -> list[SourceOut]:
    """参数 → 资料: a chat attachment nobody kept (only ever used to ask) stays in its
    conversation (spec §7 C4); it is listed once it has another use."""
    with svc.pool.connection() as conn:
        uses = store.uses_of_all(conn, uid)
        rows = [(r, uses.get(r.source_id, [])) for r in store.list_sources(conn, uid)]
    return [source_out(r, u) for r, u in rows if not material_uses.ask_only(u)]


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
    return source_detail(row, uses, secs, exam)


@router.get("/sources/{source_id}/preview")
def preview_source(source_id: str, svc: Svc, uid: User,
                   offset: Annotated[int, Query(ge=0)] = 0) -> SourcePreview:
    limit = 10
    with svc.pool.connection() as conn:
        _live(conn, uid, source_id)
        rows = store.preview_chunks(conn, uid, source_id, offset, limit + 1)
    return SourcePreview(chunks=rows[:limit], next_offset=offset + limit if len(rows) > limit else None)


@router.patch("/sources/{source_id}", response_model=SourceOut)
def patch_source(source_id: str, body: SourcePatchIn, svc: Svc, uid: User) -> SourceOut:
    with user_writer(svc.pool, uid) as tx:
        _live(tx.conn, uid, source_id)
        if body.title is not None:
            store.rename(tx.conn, uid, source_id, clean_title(body.title) or UNTITLED)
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
    return source_detail(row, uses, secs, exam)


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
    """A failed import, or one that ended with an error after the source became usable (402,
    spending cap, a late crash), runs again as the next generation; anything else is a 409.
    The sections stay unless that run ended at its toc (`sources.uses.keeps_sections`)."""
    with user_writer(svc.pool, uid) as tx:
        row = _live(tx.conn, uid, source_id)
        late = row.status in ("ready", "partial") and row.progress.get("end") == "error"
        if row.status != "failed" and not late and not _run_gone(uid, row):
            raise HTTPException(409, MSG_NO_RETRY)
        ask = material_uses.ask_only(store.uses_of(tx.conn, uid, source_id))
        mode = "ask" if ask else "full"
        job = material_uses.next_run(tx.conn, uid, row, mode=mode)
    _start_next(svc, job)
    return _out(svc, uid, source_id)


def _run_gone(uid: str, row) -> bool:
    """A source still `reading` whose run is no longer queued or running (it crashed past its
    retries, or an upgrade cancelled it): nothing will finish it, so 重试 may start the next one."""
    if row.status != "reading":
        return False
    from evowiki.agent import dbos_app
    if not dbos_app.launched():
        return False
    from evowiki.sources.runs import workflow_id
    status = dbos_app.workflow_status(workflow_id(uid, row.source_id, row.run_gen))
    return status not in ("PENDING", "ENQUEUED")


def _start_next(svc: Services, job: ImportJob) -> None:
    try:
        material_uses.start_next(svc.pool, svc.sources, job)
    except material_uses.RunNotStarted as e:
        raise HTTPException(503, e.detail) from e


def _out(svc: Services, uid: str, source_id: str) -> SourceOut:
    with svc.pool.connection() as conn:     # an inline run has progressed already
        row = _live(conn, uid, source_id)
        return source_out(row, store.uses_of(conn, uid, source_id))


@router.delete("/sources/{source_id}", status_code=204)
def delete_source(source_id: str, svc: Svc, uid: User) -> Response:
    with svc.pool.connection() as conn:
        _live(conn, uid, source_id)
    svc.sources.cancel(uid, source_id)
    with user_writer(svc.pool, uid) as tx:
        if not store.soft_delete(tx.conn, uid, source_id, svc.clock()):
            raise HTTPException(404, MSG_NOT_FOUND)
    return Response(status_code=204)
