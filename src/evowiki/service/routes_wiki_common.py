"""Wiki shared dependencies and helpers."""

import logging
from collections.abc import Iterator
from typing import Annotated

from fastapi import APIRouter, BackgroundTasks, Depends
from fastapi.sse import ServerSentEvent

from evowiki.belief.aspects import AspectKView
from evowiki.runtime.llm_calls import CountingGateway
from evowiki.service.deps import Services, get_services
from evowiki.service.routes_users import registered_user
from evowiki.service.sse import closing_stream, event
from evowiki.store import pinned
from evowiki.wikiapp import progress
from evowiki.wikiapp.llm import PlanningGateway
from evowiki.wikiapp.organize import OrganizeItem
from evowiki.wikiapp.page import writable_page
from evowiki.wikiapp.page_runs import milestone_frames
from evowiki.wikiapp.paths import (
    exam_of,
)
from evowiki.wikiapp.repo import (
    PageRunStopped,
    Snapshot,
    WikiConflict,
    load_in,
)
from evowiki.wikiapp.source_view import read_source_info
from evowiki.wikiapp.state import WikiState
from evowiki.wikiapp.wiki_schemas import (
    DoneOut,
    ErrorEvent,
)

log = logging.getLogger("evowiki.service.routes_wiki")
# Shared root assembled by routes_wiki after the domain routers load.
router = APIRouter()
Svc = Annotated[Services, Depends(get_services)]
User = Annotated[str, Depends(registered_user)]


def item_events(items: Iterator[OrganizeItem], page_id: str = "") -> Iterator[Iterator[ServerSentEvent]]:
    """A stream dependency's tail for (event name, payload) items (`service.sse`): the events are
    closed, and `items` with them, when the response has ended."""
    if page_id:
        yield from closing_stream(_events(items, page_id))
    else:
        yield from closing_stream(_events(items), items)


Events = Iterator[ServerSentEvent]


def _events(items: Iterator[OrganizeItem], page_id: str = "") -> Events:
    """A discarded page stream closes quietly. An unexpected end is reported to the follower."""
    last = None
    try:
        frames = milestone_frames(items, page_id) if page_id else (
            (name, payload.model_dump(mode="json")) for name, payload in items)
        for name, data in frames:
            last = name
            yield event(name, data)
    except PageRunStopped:
        return
    except Exception as exc:
        log.exception("SSE stream failed")
        err = ErrorEvent(code="internal", retryable=True,
                         detail=f"{type(exc).__name__}: {exc}"[:500])
        yield event("error", err.model_dump(mode="json"))
        return
    if last not in ("done", "error"):
        err = ErrorEvent(code="internal", retryable=True, detail="stream ended without done")
        yield event("error", err.model_dump(mode="json"))


def _runs(svc: Services, uid: str, state: WikiState, page_id: str | None = None) -> dict:
    """The latest write run of every page a progress view reads (wikiapp.progress)."""
    ids = progress.page_ids(state)
    if page_id is not None and page_id not in ids:  # a standalone page has no goal row
        ids.append(page_id)
    return svc.runs.store.latest_of(uid, ids, kind="organize")


def _progress_snapshot(svc: Services, uid: str, page_id: str | None = None) -> tuple[Snapshot, dict]:
    """Read the committed sections and the run together, even if the writer finishes during the request."""
    with pinned.wiki_transaction(svc.pool) as conn:
        conn.execute("set transaction isolation level repeatable read")
        snap = load_in(conn, uid)
        return snap, _runs(svc, uid, snap.state, page_id)


def _with_sections(svc: Services, uid: str, path_id: str | None, out):
    """A path answer (PathEditOut / NodeActionOut) with the rows' § labels, as the graph route
    gives them: `path_items` runs inside the wikiapp functions without a database connection, so
    the labels are read here from the state those functions just committed; so are the rows'
    write states (the page runs live in the database too)."""
    from evowiki.service import routes_wiki as wiki

    snap = wiki.PgRepo(svc.pool).load(uid)
    rec = snap.state.paths.get(path_id or getattr(out, "path_id", None))
    if rec is not None:
        ctx = progress.Ctx(snap.state, AspectKView(snap.k, svc.clock()),
                           _runs(svc, uid, snap.state))
        states = progress.row_states(ctx, rec)
        for it in out.path:
            if it.key in states:
                it.state, it.progress = states[it.key]
                it.status = progress.status_of(it.state, it.page_id is not None)
    if not any(it.node_ids for it in out.path):
        return out
    with svc.pool.connection() as conn:
        info = read_source_info(conn, uid, snap.state)
    by_node, counts = info.labels_by_node, info.exam_counts
    for it in out.path:
        it.sections = list(dict.fromkeys(s for n in it.node_ids for s in by_node.get(n, ())))
        it.exam = exam_of(it.node_ids, counts)
    return out


def kick_writes(svc: Services, uid: str) -> None:
    """The idle Bot may have a page to write now (a page was opened, a path or a setting changed):
    `WriteQueue.kick` off the request's thread; never fails the request."""
    if svc.write_queue is not None:
        svc.write_queue.kick_soon(uid)


def _optional_gateway(svc: Services, uid: str) -> CountingGateway | None:
    """For endpoints that work without an LLM: None stays None, no 503."""
    from evowiki.service import routes_wiki as wiki

    return None if svc.gateway is None else wiki.require(svc.gateway, uid)


def planning_gateway(svc: Services, uid: str) -> PlanningGateway | None:
    """`_optional_gateway` for the routes that plan (enter, split, replan, read a unit): the planner
    also reads his memory and may search the web."""
    if svc.gateway is None:
        return None
    return PlanningGateway(svc.gateway, uid, svc.memory_files,
                           getattr(svc.assistant, "planner_web_search", None))


def _complete_page(svc: Services, uid: str, page_id: str) -> DoneOut:
    from evowiki.service import routes_wiki as wiki
    from evowiki.store.locks import session_lock
    from evowiki.wikiapp.goal_check import complete_page

    with session_lock(svc.pool, f"evowiki.goal-check:{uid}:{page_id}") as acquired:
        if not acquired:
            raise WikiConflict("正在生成目标小测，请稍后重试")
        writable_page(wiki.PgRepo(svc.pool).load(uid), page_id)
        return complete_page(wiki.PgRepo(svc.pool), svc.gateway, uid, page_id,
                             now=svc.clock(), new_id=svc.new_id)


def _due_goal_check(svc: Services, uid: str, page_id: str) -> None:
    """Background, after a page was opened: the goal check its 「学完」 could not write. Never raises."""
    from evowiki.service import routes_wiki as wiki
    from evowiki.store.locks import session_lock
    from evowiki.wikiapp.goal_check import write_due_check

    try:
        with session_lock(svc.pool, f"evowiki.goal-check:{uid}:{page_id}") as acquired:
            if acquired:
                write_due_check(wiki.PgRepo(svc.pool), svc.gateway, uid, page_id, now=svc.clock(), new_id=svc.new_id)
    except Exception:
        log.exception("goal check of %s/%s failed", uid, page_id)


def _tick(tasks: BackgroundTasks, svc: Services, uid: str) -> None:
    """After a request that recorded a signal: the RSI cycle's background tick (runs only when
    the user's settings make a cycle due; never raises) and the Bot's event wake-up."""
    from evowiki.service import routes_wiki as wiki

    tasks.add_task(wiki.rsi_tick, svc, uid)
    if svc.bot_notify is not None:
        tasks.add_task(svc.bot_notify, uid)
