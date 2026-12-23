"""Adding a material (资料): one file / URL / pasted text is stored, deduplicated by content (the
same bytes again are the same source), its use recorded, and its `ImportJob` started. The
`/wiki/sources` upload and the assistant's add_source both go through `add_source`; each turns
the refusals below into its own answer (an HTTP status, `ImportFailed`)."""

import hashlib
import mimetypes
from collections.abc import Callable, Mapping
from typing import IO, Protocol

from psycopg_pool import ConnectionPool

from evowiki.clock import Clock
from evowiki.sources import config, store
from evowiki.sources import uses as material_uses
from evowiki.sources.arxiv import arxiv_pdf_url, arxiv_title
from evowiki.sources.fetch_url import Fetcher
from evowiki.sources.images import check_image
from evowiki.sources.importer import ImportJob, image_pages_of
from evowiki.sources.models import SourceKind, SourceRow
from evowiki.sources.parse import detect_kind, fetch_and_parse, parse_text
from evowiki.sources.parse_pdf import check_pdf, pdf_title
from evowiki.sources.parsed import ParseError
from evowiki.sources.runs import SourceRuns
from evowiki.sources.titles import clean_title
from evowiki.store.locks import user_writer
from evowiki.store.users import UnknownUser, get_user

MSG_ONE_INPUT = "文件、网址、文字三选一"
UNTITLED = "未命名资料"
_MIME_BY_KIND = {"pdf": "application/pdf", "md": "text/markdown", "text": "text/plain"}


class Upload(Protocol):
    """An uploaded file (Starlette's `UploadFile` is one)."""

    filename: str | None
    file: IO[bytes]


class AddRefused(Exception):
    """The material cannot be added. `detail`: what the learner is told (a Chinese text, or the
    `{code, params, message}` payload of `TooLarge`)."""

    def __init__(self, detail: str | dict):
        super().__init__(str(detail))
        self.detail = detail


class NotOneInput(AddRefused):
    """Not exactly one of file / URL / text."""


class TooLarge(AddRefused):
    """Over the upload cap (`config.max_bytes`)."""


class UnsupportedFile(AddRefused):
    """A file of a kind no parser reads."""


class Unreadable(AddRefused):
    """The file, page or text could not be read (a `ParseError`; for a URL: it could not be
    fetched)."""


def too_large_detail() -> dict:
    return {"code": "upload_too_large", "params": {"limit": config.max_bytes() // 1024 // 1024},
            "message": "The file is too large. The limit is {limit} MB."}


def mime_of(kind: SourceKind, filename: str) -> str:
    return _MIME_BY_KIND.get(kind) or mimetypes.guess_type(filename)[0] or "application/octet-stream"


def file_stem(name: str) -> str:
    base = name.replace("\\", "/").rsplit("/", 1)[-1]
    dot = base.rfind(".")
    return (base[:dot] if dot > 0 else base).strip() or UNTITLED


def add_source(pool: ConnectionPool, runs: SourceRuns, uid: str, *, fetcher: Fetcher,
               upload: Upload | None, fields: Mapping[str, str], use: str | None,
               clock: Clock, new_id: Callable[[str], str], source_added: Callable[..., str],
               named_by: str = "given") -> tuple[SourceRow, bool]:
    """(the source, whether it is new). `fields`: url / text (one of them, or `upload`), title,
    origin, goal_id, page_id, session_id. `named_by`: what a `title` field counts as, "document"
    when the assistant chose it. Raises UnknownUser, an `AddRefused`, or RunNotStarted (the
    source's run could not start)."""
    with pool.connection() as conn:
        if get_user(conn, uid) is None:
            raise UnknownUser(f"unknown user {uid}")
    url, text = fields.get("url"), fields.get("text")
    title = (fields.get("title") or "").strip() or None
    origin = fields.get("origin") or None
    if (upload is not None) + bool(url) + bool(text) != 1:
        raise NotOneInput(MSG_ONE_INPUT)
    cap = config.max_bytes()
    sha = None
    try:
        if upload is not None:
            data = upload.file.read(cap + 1)
            if len(data) > cap:
                raise TooLarge(too_large_detail())
            filename = upload.filename or ""
            try:
                kind = detect_kind(filename, data)
            except ParseError as e:
                raise UnsupportedFile(str(e)) from e
            if kind == "image":
                check_image(data)
            own = None
            if kind == "pdf":
                sha = hashlib.sha256(data).hexdigest()
                with pool.connection() as conn:
                    duplicate = store.find_by_sha(conn, uid, sha)
                if duplicate is None:
                    check_pdf(data)
                    if title is None:
                        own = pdf_title(data)
                else:
                    own = duplicate.title
            mime, name, src_origin = mime_of(kind, filename), title or own or file_stem(filename), origin
            title_source = named_by if title else "document" if own else "fallback"
        elif url:
            url = arxiv_pdf_url(url)
            doc, data, mime = fetch_and_parse(url, fetcher)
            own = (title is None and doc.kind == "pdf" and pdf_title(data)) or None
            if title is None and own is None:
                own = arxiv_title(url, fetcher)
            # a fetched PDF is a PDF to the learner too; `origin` says where it came from
            kind = "pdf" if doc.kind == "pdf" else "url"
            name, src_origin = title or own or doc.title, url.strip()
            title_source = (named_by if title
                            else "document" if own or doc.kind != "pdf" else "fallback")
        else:
            data = (text or "").encode("utf-8")
            if len(data) > cap:
                raise TooLarge(too_large_detail())
            doc = parse_text(text or "", title_hint=title)
            kind, mime, name, src_origin = "text", "text/plain", title or doc.title, origin
            title_source = named_by if title else "document"
    except ParseError as e:
        raise Unreadable(str(e)) from e
    sha = sha or hashlib.sha256(data).hexdigest()
    now = clock()
    created = False
    rerun: ImportJob | None = None
    pictured = None
    if kind == "pptx" or (kind == "pdf" and upload is None):
        # the same file again: its picture check may be newer than the row (read outside the lock)
        with pool.connection() as conn:
            if store.find_by_sha(conn, uid, sha) is not None:
                pictured = image_pages_of(kind, data)
    with user_writer(pool, uid) as tx:
        row = store.find_by_sha(tx.conn, uid, sha)
        before = [] if row is None else store.uses_of(tx.conn, uid, row.source_id)
        if row is None:
            row = SourceRow(source_id=new_id("src"), user_id=uid, kind=kind,
                            title=clean_title(name) or UNTITLED, sha256=sha, bytes=len(data),
                            pages=None, status="reading", error=None, unreadable_pages=(),
                            toc_mode=None, progress={}, origin="chat_temp" if use == "ask" and not origin else src_origin, created_at=now,
                            updated_at=now, deleted_at=None, title_source=title_source)
            store.insert_source(tx.conn, row, data, mime)
            created = True
        if pictured is not None and not created:
            store.set_text_first(tx.conn, uid, row.source_id, text_first=row.text_first,
                                 imprecise_pages=list(row.imprecise_pages), image_pages=pictured)
        if use is None and not created and material_uses.ask_only(before, origin=row.origin):
            # a chat attachment added again without a use (参数 → 资料): kept now, like a plain
            # add (listed, matched, imported in full) instead of staying ask-only
            use = "supplement"
        if use is not None:
            source_added(tx.conn, uid, row.source_id, use, now,
                         goal_id=fields.get("goal_id") or None,
                         page_id=fields.get("page_id") or None,
                         session_id=fields.get("session_id") or None)
            if not created and material_uses.needs_full_run(row, before, use):
                rerun = material_uses.next_run(tx.conn, uid, row, mode="full")
    if rerun is not None:              # the same file again, now to learn from: read it all
        material_uses.start_next(pool, runs, rerun)
    if created:     # retried durably when it cannot start; never a "reading" row with no run
        material_uses.start_next(pool, runs, ImportJob(user_id=uid, source_id=row.source_id,
                                                       mode="ask" if use == "ask" else "full"))
    with pool.connection() as conn:     # an inline run has progressed already
        row = store.get_source(conn, uid, row.source_id) or row
    return row, created
