"""Wiki paths."""

from collections.abc import Iterator
from contextlib import contextmanager
from typing import Annotated

from fastapi import APIRouter, Body

from evowiki.contracts.intake import IntakeError
from evowiki.goals.reading import ReadingRefused, refused_text
from evowiki.runtime.llm_calls import LLM_FAILED_DETAIL, LLMFailed
from evowiki.service.http_common import llm_flow
from evowiki.service.routes_graph import (
    _labels,
)
from evowiki.service.routes_wiki_common import (
    Svc,
    User,
    _complete_page,
    _progress_snapshot,
    _runs,
    _with_sections,
    log,
    planning_gateway,
)
from evowiki.sources.excerpts import MSG_SPAN_GONE, SpanGone
from evowiki.wikiapp import progress, review_first
from evowiki.wikiapp.llm import require
from evowiki.wikiapp.node_split import split_node
from evowiki.wikiapp.path_edits import edit_path, split_row, undo_split_row, want_node
from evowiki.wikiapp.paths import (
    ahead_pages,
    next_path_page,
    path_out,
    prefetch_out,
    replan,
)
from evowiki.wikiapp.reading import (
    add_unit_use,
    analyze_unit_with_source,
    start_unit_page,
)
from evowiki.wikiapp.reading_view import unit_out
from evowiki.wikiapp.repo import (
    WikiConflict,
)
from evowiki.wikiapp.source_view import read_source_info
from evowiki.wikiapp.wiki_schemas import (
    NodeActionOut,
    NodeWantIn,
    PathEditIn,
    PathEditOut,
    PathNextIn,
    PathNextOut,
    PathOut,
    PathPageDoneOut,
    ProgressOut,
    ReadingUnitOpenIn,
    ReadingUnitOpenOut,
    ReadingUnitOut,
    ReadingUseIn,
    ReviewFirstIn,
    SplitIn,
    SplitOut,
    SplitUndoIn,
)

reading_router = APIRouter()
paths_router = APIRouter()


# --- a 读懂 goal's units (wikiapp/reading.py) -------------------------------

@contextmanager
def _reading_refused() -> Iterator[None]:
    """A stability op or a unit step that cannot be done (ReadingRefused) is 409 with what to do."""
    try:
        yield
    except ReadingRefused as exc:
        raise WikiConflict(refused_text(exc)) from exc
    except SpanGone as exc:            # the detail names a section id: the log only
        log.warning("a reading unit's text is gone: %s", exc)
        raise LookupError(MSG_SPAN_GONE) from exc


@reading_router.post("/readings/{reading_id}/units/{unit_id}/open")
def post_open_unit(reading_id: str, unit_id: str, svc: Svc, uid: User,
                   body: ReadingUnitOpenIn | None = None) -> ReadingUnitOpenOut:
    """Enter a unit: 「看这一段」 when it is not analyzed yet (one call, its text read from the
    material, its teaches links in the same commit; 0 calls after that), then the unit with its
    teaches / uses and their K state; `start` also starts its reading page (no call; open it via
    POST /wiki/pages/{page_id}/organize). 404 unknown reading / unit / material, 409 skipped,
    502 an analysis unusable twice (nothing stored)."""
    from evowiki.service import routes_wiki as wiki

    repo = wiki.PgRepo(svc.pool)
    with llm_flow(), _reading_refused():
        snap = repo.load(uid)
        r = snap.state.readings.get(reading_id)
        needs_call = r is not None and any(u.unit_id == unit_id and not u.analyzed
                                           and not u.skipped for u in r.units)
        gw = planning_gateway(svc, uid)
        if needs_call:
            gw = require(gw)
        res = analyze_unit_with_source(repo, svc.pool, gw, uid, reading_id, unit_id,
                                       now=svc.clock(), new_id=svc.new_id)
        calls = res.calls
        if body is not None and body.start:
            res = start_unit_page(repo, uid, reading_id, unit_id, pool=svc.pool, now=svc.clock(),
                                  new_id=svc.new_id)
    snap = repo.load(uid)
    unit = next(u for u in res.reading.units if u.unit_id == unit_id)
    return ReadingUnitOpenOut(reading_id=reading_id, map_id=res.reading.map_id,
                              unit=unit_out(snap.state, snap.kview(svc.clock()), res.reading,
                                            unit, labels=_labels(svc, uid, snap.state,
                                                                 res.reading.map_id)),
                              page_id=res.page_id, path_id=res.path_id, llm_calls=calls)


@reading_router.post("/readings/{reading_id}/units/{unit_id}/uses")
def post_unit_use(reading_id: str, unit_id: str, body: ReadingUseIn, svc: Svc,
                  uid: User) -> ReadingUnitOut:
    """A prerequisite found while reading: it joins the unit's uses and the map's top level
    (no call). 409 not analyzed yet; 422 an unknown node or the unit's own point."""
    from evowiki.service import routes_wiki as wiki

    repo = wiki.PgRepo(svc.pool)
    with _reading_refused():
        res = add_unit_use(repo, uid, reading_id, unit_id, existing_id=body.existing_id,
                           name=body.name, summary=body.summary, atomic=body.atomic,
                           now=svc.clock(), new_id=svc.new_id)
    snap = repo.load(uid)
    return unit_out(snap.state, snap.kview(svc.clock()), res.reading, res.unit,
                    labels=_labels(svc, uid, snap.state, res.reading.map_id))


# ---- K1: learning paths, review ----

@paths_router.get("/paths/{path_id}")
def get_path(path_id: str, svc: Svc, uid: User) -> PathOut:
    from evowiki.service import routes_wiki as wiki

    with llm_flow():
        snap = wiki.PgRepo(svc.pool).load(uid)
        ahead = ahead_pages(svc.runs.store, uid, snap.state)
        rec = snap.state.paths.get(path_id)
        with svc.pool.connection() as conn:          # a database error fails the request
            info = read_source_info(conn, uid, snap.state)
        return path_out(snap.state, snap.k, path_id, svc.clock(), user_id=uid,
                        prefetch=prefetch_out(ahead, rec) if rec is not None else None,
                        ahead=ahead, section_labels=info.labels_by_node,
                        sources=info.goals.get(path_id, []), exam_counts=info.exam_counts,
                        runs=_runs(svc, uid, snap.state))


# ---- progress (usability reset item 1): the one answer to 「下一步」 ----

@paths_router.get("/progress")
def get_progress(svc: Svc, uid: User) -> ProgressOut:
    """Every goal's progress and today's next step (wikiapp.progress; 0 LLM calls). The plugin
    reads it again after any action that changes progress."""
    with llm_flow():
        snap, runs = _progress_snapshot(svc, uid)
        return progress.progress(snap.state, snap.kview(svc.clock()), runs)


@paths_router.post("/progress/review-first", status_code=204)
def post_review_first(body: ReviewFirstIn, svc: Svc, uid: User) -> None:
    """先复习 / 跳过 on 「建议先复习 X」: closes it. Changes no path and writes no page."""
    from evowiki.service import routes_wiki as wiki

    review_first.answer(wiki.PgRepo(svc.pool), uid, body.node_id, body.choice, now=svc.clock(),
                        new_id=svc.new_id)


@paths_router.post("/paths/{path_id}/next")
def post_path_next(path_id: str, svc: Svc, uid: User,
                   body: Annotated[PathNextIn | None, Body()] = None) -> PathNextOut:
    """0 LLM calls; then POST /wiki/pages/{page_id}/organize (it replays / attaches to the page
    when the Bot wrote it ahead: `prefetched`, nothing is written again). 409 when every page
    started."""
    from evowiki.service import routes_wiki as wiki

    with llm_flow():
        return next_path_page(wiki.PgRepo(svc.pool), uid, path_id, now=svc.clock(),
                              new_id=svc.new_id, runs=svc.runs.store,
                              key=body.key if body is not None else None)


@paths_router.post("/paths/{path_id}/pages/{index}/done")
def post_path_page_done(path_id: str, index: int, svc: Svc, uid: User) -> PathPageDoneOut:
    """「学完」 on page `index` (1-based): 404 no such path / page, 409 page not started."""
    from evowiki.service import routes_wiki as wiki

    with llm_flow():
        repo = wiki.PgRepo(svc.pool)
        snap = repo.load(uid)
        rec = snap.state.paths.get(path_id)
        if rec is None or not 1 <= index <= len(rec.page_ids):
            raise LookupError(f"没有这一页：{path_id} 第 {index} 页")
        page_id = rec.page_ids[index - 1]
        if page_id is None:
            raise WikiConflict("这一页还没开始", code="page_not_started",
                               public_message="This page has not been started.")
        done = _complete_page(svc, uid, page_id)
        return PathPageDoneOut(path=get_path(path_id, svc, uid), done=done)


@paths_router.post("/paths/{path_id}/edits")
def post_path_edit(path_id: str, body: Annotated[PathEditIn, Body()], svc: Svc,
                   uid: User) -> PathEditOut:
    """move / remove / add on the shown path (indices 0-based). 404 unknown path or node, 422 no
    such page. 0 LLM calls."""
    from evowiki.service import routes_wiki as wiki

    with llm_flow():
        return _with_sections(svc, uid, path_id, edit_path(
            wiki.PgRepo(svc.pool), uid, path_id, body, now=svc.clock(),
            new_id=svc.new_id))                       # (the path hook kicks the idle Bot)


@paths_router.post("/paths/{path_id}/rows/{page_key}/split")
def post_path_row_split(path_id: str, page_key: str, svc: Svc, uid: User) -> PathEditOut:
    """「拆成多页」: the row's node is split into finer nodes (the shared one-level split, source
    path_row; it may leave the node whole: `kept`, the path unchanged) and they take
    the row's place (a row of several nodes: one row per node, no model); `undo` in the answer
    undoes it. 404 unknown path, 422 a row without a node, 503 without a gateway (one-node row), 502 when the model's answer cannot be used (nothing
    written)."""
    from evowiki.service import routes_wiki as wiki

    gw = planning_gateway(svc, uid)                  # a row of several nodes needs no model
    with llm_flow():
        try:
            return _with_sections(svc, uid, path_id, split_row(
                wiki.PgRepo(svc.pool), gw, uid, path_id, page_key, now=svc.clock(),
                new_id=svc.new_id))
        except IntakeError as exc:
            raise _graph_failure(exc) from exc


@paths_router.post("/paths/{path_id}/rows/{page_key}/split/undo")
def post_path_row_split_undo(path_id: str, page_key: str, body: SplitUndoIn, svc: Svc,
                             uid: User) -> PathEditOut:
    """Undoes 「拆成多页」 (graph change + the row back). 404 unknown path / change, 409 the change
    cannot be undone any more, 422 the row was not split."""
    from evowiki.service import routes_wiki as wiki

    with llm_flow():
        return _with_sections(svc, uid, path_id, undo_split_row(
            wiki.PgRepo(svc.pool), uid, path_id, page_key, body.change_id, now=svc.clock(),
            new_id=svc.new_id))


@paths_router.post("/paths/{path_id}/replan")
def post_path_replan(path_id: str, svc: Svc, uid: User) -> PathEditOut:
    """Plans the path again and keeps the user's edits (LLM; 503 without a gateway). 404 unknown
    path."""
    from evowiki.service import routes_wiki as wiki

    gw = require(planning_gateway(svc, uid))
    with llm_flow():
        out = _with_sections(svc, uid, path_id, replan(
            wiki.PgRepo(svc.pool), gw, uid, path_id, now=svc.clock(), new_id=svc.new_id))
    wiki.kick_writes(svc, uid)
    return out


@paths_router.post("/nodes/{node_id}/want")
def post_node_want(node_id: str, body: NodeWantIn, svc: Svc, uid: User) -> NodeActionOut:
    """「我想学这个」: a page of the user's own on the goal's path. 404 unknown node / goal, 409 a
    goal without a path. 0 LLM calls."""
    from evowiki.service import routes_wiki as wiki

    with llm_flow():
        return _with_sections(svc, uid, None, want_node(
            wiki.PgRepo(svc.pool), uid, node_id, body.map_id, now=svc.clock(), new_id=svc.new_id))


def _graph_failure(exc: BaseException) -> LLMFailed:
    return LLMFailed(f"{LLM_FAILED_DETAIL}：{exc}"[:300])


@paths_router.post("/nodes/{node_id}/split")
def post_node_split(node_id: str, svc: Svc, uid: User,
                    body: Annotated[SplitIn | None, Body()] = None) -> SplitOut:
    """「看不懂」 (reason confused, source dont_get) / 「继续拆细」 (requested, continue): the shared
    one-level split writes the node's finer children (a node that already has children can be
    split further), or leaves it whole (`kept`: why, only the atomic mark written). 404 unknown
    node, 503 without a gateway, 502 when the model's answer cannot be used (nothing written)."""
    from evowiki.service import routes_wiki as wiki

    gw = require(planning_gateway(svc, uid))
    words = body.words if body is not None and body.words else ""
    map_id = body.map_id if body is not None else None
    reason = body.reason if body is not None else "confused"
    now = svc.clock()
    with llm_flow():
        try:
            done = split_node(wiki.PgRepo(svc.pool), gw, uid, node_id, reason=reason,
                              source="dont_get" if reason == "confused" else "continue",
                              words=words, now=now, new_id=svc.new_id, map_id=map_id)
        except IntakeError as exc:
            raise _graph_failure(exc) from exc
    return SplitOut(children=list(done.children), kept=done.kept,
                    graph=wiki._graph(svc, uid, done.snap, now))


router = APIRouter()
router.include_router(reading_router, prefix="/wiki")
