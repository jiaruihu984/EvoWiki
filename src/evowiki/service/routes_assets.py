"""Wiki assets."""

import re
from math import isfinite

from fastapi import APIRouter, BackgroundTasks, HTTPException, Response

from evowiki.deep.evoui import stored_form
from evowiki.deep.store import PgAssetStore, sha256
from evowiki.service.deps import Services
from evowiki.service.http_common import llm_flow
from evowiki.service.routes_wiki_common import (
    Svc,
    User,
    _tick,
)
from evowiki.sources import store as source_store
from evowiki.sources.citation_preview import crop_passage
from evowiki.sources.parsed import ParseError
from evowiki.wikiapp.block_progress import PgProgressStore
from evowiki.wikiapp.block_results import block_progress, block_results
from evowiki.wikiapp.block_visibility import guard_asset_read, guard_asset_write
from evowiki.wikiapp.events import PageRecord
from evowiki.wikiapp.views import (
    file_out,
)
from evowiki.wikiapp.wiki_schemas import (
    AssetGeneratedIn,
    AssetGeneratedOut,
    BlockProgressOut,
    BlockResultsIn,
    BlockResultsOut,
    FileOut,
    PageOut,
    PageSourceOut,
)

files_router = APIRouter()
citations_router = APIRouter()
assets_router = APIRouter()


@files_router.get("/files")
def get_files(svc: Svc, uid: User) -> list[FileOut]:
    """Every page of the user, as its file needs it (title, folder, parent_name, trashed,
    organized): the plugin's one read to move / rename / trash its files. Only reads: it does not
    open a page, call a model, curate or start a write."""
    from evowiki.service import routes_wiki as wiki

    state = wiki.PgRepo(svc.pool).load(uid).state
    return [file_out(state, state.pages[pid]) for pid in state.page_order]


def _with_sources(svc: Services, uid: str, out: PageOut, record: PageRecord) -> PageOut:
    """`out` with the materials the page was written from (`PageOut.sources`: what its citation
    marks point at), read from the library; unchanged for a page written without materials."""
    from evowiki.service import routes_wiki as wiki

    if not record.sources and not record.cite_issues:
        return out
    with svc.pool.connection() as conn:
        sources = []
        for s in record.sources:
            row = source_store.get_source(conn, uid, s.source_id)
            if row is not None:
                sources.append(PageSourceOut(id=s.source_id, title=s.title, current_title=row.title,
                                             kind=row.kind, origin=row.origin, deleted=row.deleted_at is not None,
                                             page_offset=s.page_offset))
    sections = [s.model_copy(update={"citations": wiki.citation_groups(
        record, s.id, user_id=uid, sources=sources)}) for s in out.sections]
    return out.model_copy(update={"sources": sources, "sections": sections})


@citations_router.get("/pages/{page_id}/sections/{section_id}/citations/{citation_id}/passages/{i}/image")
def get_citation_image(page_id: str, section_id: str, citation_id: str, i: int,
                       svc: Svc, uid: User) -> Response:
    from evowiki.service import routes_wiki as wiki

    record = wiki.PgRepo(svc.pool).load(uid).state.pages.get(page_id)
    if record is None:
        raise HTTPException(404, "未找到该引用")
    group = next((g for g in wiki.citation_groups(record, section_id, user_id=uid)
                  if g.id == citation_id), None)
    if group is None or not 0 <= i < len(group.passages):
        raise HTTPException(404, "未找到该引用")
    issues = [x for x in record.cite_issues if x.kind == "verified"
              and x.section_id == section_id and x.mark == group.mark and x.source_id]
    if i >= len(issues):
        raise HTTPException(422, "无法读取原件")
    issue = issues[i]
    with svc.pool.connection() as conn:
        row = source_store.get_source(conn, uid, issue.source_id)
        if row is None or row.deleted_at is not None:
            raise HTTPException(410, "资料已删除")
        stored = source_store.get_file(conn, uid, issue.source_id)
    if stored is None or row.kind != "pdf":
        raise HTTPException(422, "无法读取原件")
    loc = issue.locator

    try:
        page, bbox = loc["page"], loc["bbox"]
        if (type(page) is not int or page < 1 or not isinstance(bbox, (list, tuple))
                or len(bbox) != 4 or not all(type(x) in (int, float) and isfinite(x) for x in bbox)):
            raise ValueError("Invalid passage locator")
        png = crop_passage(stored[0], page, tuple(bbox))
    except (ParseError, KeyError, TypeError, ValueError, OverflowError, OSError) as exc:
        raise HTTPException(422, "无法读取原件") from exc
    return Response(png, media_type="image/png", headers={"Cache-Control": "private, no-store"})


@assets_router.post("/assets/generated")
def asset_generated(body: AssetGeneratedIn, svc: Svc, uid: User) -> AssetGeneratedOut:
    """Whether EvoWiki wrote this content for this user: its hash against what the server stored. A marker in a note
    proves nothing, and a copy of the same content is the same content. The plugin asks before it runs an `app` block
    (kind evoui: any JSON form of the block) or an `embedded-html` file (kind html: the file as it is)."""
    store = PgAssetStore(svc.pool)
    text = body.text.replace("\r\n", "\n").strip()
    ref = re.fullmatch(r"```evoui\nasset:[ \t]*([\w.-]+)\n```", text)
    if not ref:
        ref = re.fullmatch(
            r"```embedded-html\ntype: embedded-html\nid: [\w.-]+\nsrc: assets/([\w.-]+)\.html\n"
            r"title: [^\n]*\nheight: [0-9]+\n```", text)
    if ref:
        asset = store.get(uid, ref[1])
        if asset is None or asset.meta.kind not in ("html", "evoui"):
            return AssetGeneratedOut(generated=False)
        return AssetGeneratedOut(generated=store.generated(uid, asset.meta.kind, sha256(asset.html)))
    form = stored_form(body.text) if body.kind == "evoui" else body.text
    return AssetGeneratedOut(generated=form is not None and store.generated(uid, body.kind, sha256(form)))


@assets_router.post("/assets/{asset_id}/results")
def post_block_results(asset_id: str, body: BlockResultsIn, svc: Svc, uid: User,
                       tasks: BackgroundTasks) -> BlockResultsOut:
    """What the reader did in an EvoUI block (evoui.js `results()` / onQuizResult / onEvent /
    progress()): quiz answers and item events are graded against the stored block; those with a
    known `cell` become quiz evidence in K (the K-change pass runs on the block's page); a resent
    event is reported `duplicate`; progress is stored when its revision is newer. 404 unknown
    asset, 422 not an evoui asset / no such node, item, question or option, 409 the same events
    are being recorded by a concurrent post. Works without a gateway."""
    from evowiki.service import routes_wiki as wiki

    with llm_flow():
        with svc.pool.connection() as conn, conn.transaction():
            guard_asset_write(conn, uid, asset_id)
        out = block_results(wiki.PgRepo(svc.pool), PgAssetStore(svc.pool), wiki._optional_gateway(svc, uid),
                            uid, asset_id, body, now=svc.clock(), new_id=svc.new_id,
                            progress=PgProgressStore(svc.pool))
    _tick(tasks, svc, uid)
    return out


@assets_router.get("/assets/{asset_id}/progress")
def get_block_progress(asset_id: str, svc: Svc, uid: User) -> BlockProgressOut:
    """The reader's stored progress in an EvoUI block (evoui.js `opts.progress`): {revision, data},
    {revision: 0, data: null} when none. 404 unknown asset, 422 not an evoui asset."""
    with llm_flow():
        with svc.pool.connection() as conn, conn.transaction():
            guard_asset_read(conn, uid, asset_id)
        return block_progress(PgAssetStore(svc.pool), PgProgressStore(svc.pool), uid, asset_id)


router = APIRouter()
router.include_router(files_router, prefix="/wiki")
