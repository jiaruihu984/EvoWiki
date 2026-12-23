"""Wiki pages."""

import logging
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Annotated

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query, Response
from fastapi.responses import JSONResponse
from fastapi.sse import EventSourceResponse

from evowiki.service.deps import Services
from evowiki.service.http_common import llm_flow
from evowiki.service.refine_runs import cancel_page_run, reconcile_page_runs
from evowiki.service.routes_assets import (
    _with_sources,
)
from evowiki.service.routes_wiki_common import (
    Events,
    Svc,
    User,
    _complete_page,
    _due_goal_check,
    _progress_snapshot,
    _tick,
    item_events,
)
from evowiki.service.rsi_runs import record_weak_signal_safe, stale_rewrite
from evowiki.teach.contracts import PageFeedbackIn
from evowiki.wikiapp import progress, shelf
from evowiki.wikiapp.feedback import page_fit_flow
from evowiki.wikiapp.feedback_loop import (
    FeedbackUndoOut,
    PageFeedbackOut,
    undo_feedback,
)
from evowiki.wikiapp.followup import followup
from evowiki.wikiapp.goal_check import check_due
from evowiki.wikiapp.hand_edit import hand_edit_flow, undo_hand_edit
from evowiki.wikiapp.kchange import (
    answer_check,
    declare_flow,
)
from evowiki.wikiapp.lecture import write_lecture
from evowiki.wikiapp.organize import PageChanged
from evowiki.wikiapp.page import open_page_flow, set_fold, set_pin, writable_page
from evowiki.wikiapp.page_changes import page_changes
from evowiki.wikiapp.reading_keys import mark_page_keys
from evowiki.wikiapp.repo import (
    WikiConflict,
)
from evowiki.wikiapp.views import (
    page_out,
)
from evowiki.wikiapp.wiki_schemas import (
    CheckAnswerIn,
    CheckAnswerOut,
    CheckFollowupIn,
    CheckFollowupOut,
    DeclareIn,
    DeclareOut,
    DoneOut,
    FeedbackIn,
    FeedbackOut,
    FoldIn,
    HandEditIn,
    HandEditOut,
    LectureOut,
    PageChangesOut,
    PageOut,
    PinIn,
    SectionOut,
    ShelveOut,
    SignalCreatedOut,
    WriteOut,
)

log = logging.getLogger(__name__)
writes_router = APIRouter()
detail_router = APIRouter()
pages_router = APIRouter()


def _organize_events(page_id: str, svc: Svc, uid: User, fresh: bool = False) -> Iterator[Events]:
    from evowiki.service import routes_wiki as wiki

    snap = wiki.PgRepo(svc.pool).load(uid)
    writable_page(snap, page_id)
    gw = wiki.require(svc.gateway, uid)
    if fresh and snap.state.pages[page_id].has_body:
        record_weak_signal_safe(
            svc,
            uid,
            failure_class="page.immediate_rewrite",
            kind="immediate_rewrite",
            session_id=f"page_rewrite:{page_id}:{svc.new_id('rw')}"[:80],
            summary=f"user triggered immediate rewrite for {page_id}",
        )
    items = wiki.organize_stream(wiki.PgRepo(svc.pool), gw, uid, page_id, now=svc.clock(),
                            new_id=svc.new_id, writing=svc.writing(), runs=svc.runs, fresh=fresh)
    yield from item_events(items, page_id)


@writes_router.post("/pages/{page_id}/organize", response_class=EventSourceResponse)
def post_organize(events: Annotated[Events, Depends(_organize_events)]) -> Events:
    """SSE (ORGANIZE_EVENTS). 503 without a gateway and 404 for an unknown user / page, both
    before the stream opens; later failures arrive as an `error` event. The page is written by a
    page run (`wikiapp.page_runs`): this follows the page's run (a page the Bot wrote ahead, a
    stream the client lost) or starts one, at the user's priority. When the run ends, the idle Bot
    goes on with the next unwritten page of the learner's paths (`wikiapp.write_queue`)."""
    yield from events


@writes_router.get("/changes")
def get_changes(svc: Svc, uid: User, since: Annotated[int, Query(ge=0)]) -> PageChangesOut:
    with svc.pool.connection() as conn:
        return page_changes(conn, uid, since)


@writes_router.get("/writes")
def get_writes(svc: Svc, uid: User,
               page_ids: Annotated[str | None, Query(description="comma separated")] = None,
               unwritten: bool = False) -> list[WriteOut]:
    """Where the pages' writes are (the write queue): queued / planning /
    writing (`section` of `of`) / done / failed / undone, with the cost so far. Without `page_ids`:
    every page with a run queued or writing. `unwritten`: the asked pages with no run and no
    content say so. The plugin polls it while something is."""
    if svc.write_queue is None:
        return []
    ids = None if page_ids is None else [p for p in page_ids.split(",") if p]
    return [WriteOut.model_validate(w) for w in svc.write_queue.status(uid, ids, unwritten=unwritten)]


@detail_router.get("/pages/{page_id}")
def get_page(page_id: str, svc: Svc, uid: User) -> PageOut:
    """The page, read only: no `PageOpened`, no lazy update, no curate, no model call, no write
    started or kicked. A page the user opens goes through `POST /wiki/pages/{id}/open`."""
    snap, runs = _progress_snapshot(svc, uid, page_id)
    rec = snap.state.pages.get(page_id)
    if rec is None:
        raise HTTPException(status_code=404, detail="This page was not found.")
    out = _with_sources(svc, uid, page_out(snap.state, snap.kview(svc.clock()), rec, user_id=uid), rec)
    after = progress.page_progress(snap.state, snap.kview(svc.clock()), runs, page_id)
    write = None if out.trashed else progress.page_write(rec, runs.get(page_id))
    return out.model_copy(update={"write": write, "next_step": after.after if after.goal_id else None})


def _run_events(page_id: str, run_id: str, svc: Svc, uid: User) -> Iterator[Events]:
    from evowiki.service import routes_wiki as wiki

    state = wiki.PgRepo(svc.pool).load(uid).state
    if page_id not in state.pages:
        raise HTTPException(status_code=404, detail="This page was not found.")
    row = svc.runs.store.get(run_id)
    if row is None or row.user_id != uid or row.page_id != page_id or row.discarded_at is not None:
        raise HTTPException(status_code=404, detail="这一页现在没有在写")
    yield from item_events(svc.runs.follow(row.run_id, consume=False), page_id)


@pages_router.get("/pages/{page_id}/run/stream", response_class=EventSourceResponse)
def get_run_stream(events: Annotated[Events, Depends(_run_events)]) -> Events:
    """SSE (ORGANIZE_EVENTS): replays and follows the requested run (including a run that just finished) from
    its first item, the same events as `organize`. It only watches: it does not start a run, open the
    page, call a model, or mark a finished run read. 404 for a missing, discarded or foreign run."""
    yield from events


@pages_router.post("/pages/{page_id}/run/cancel", status_code=204)
def post_run_cancel(page_id: str, svc: Svc, uid: User) -> Response:
    """「停止」: cancels the page's live write runs (queued or running). A running one stops before
    its next DBOS step. Discard refuses later page commits. A rewrite replaces the page in one
    final transaction. On a first write, outline and section commits completed before the stop
    stay on the page. Once confirmed terminated, both `page_run` and any attached refine job settle
    so immediate retries work (204). If termination is not yet confirmed, commits are fenced and
    202 `cancelling` is returned. 404 unknown page or no live/cancelling run."""
    from evowiki.service import routes_wiki as wiki

    state = wiki.PgRepo(svc.pool).load(uid).state
    if page_id not in state.pages:
        raise HTTPException(status_code=404, detail="This page was not found.")
    now = svc.clock()
    targets = [r for r in svc.runs.store.writing_rows()
               if r.user_id == uid and r.page_id == page_id]
    if not targets:
        raise HTTPException(status_code=404, detail="这一页现在没有在写")
    cancelled: list[str] = []
    cancelling: list[str] = []
    for row in targets:
        outcome = cancel_page_run(svc, row, now)
        if outcome == "cancelled":
            cancelled.append(row.run_id)
        elif outcome == "cancelling":
            cancelling.append(row.run_id)
    if cancelling:
        record_weak_signal_safe(
            svc,
            uid,
            failure_class="page.interrupted_generation",
            kind="interrupted_generation",
            session_id=f"page_run:{cancelling[0]}"[:80],
            summary=f"user cancelled page write for {page_id}",
        )
        return JSONResponse(status_code=202, content={
            "status": "cancelling",
            "run_ids": cancelling,
            "cancelled_run_ids": cancelled,
        })
    if not cancelled:
        raise HTTPException(status_code=404, detail="这一页现在没有在写")
    record_weak_signal_safe(
        svc,
        uid,
        failure_class="page.interrupted_generation",
        kind="interrupted_generation",
        session_id=f"page_run:{cancelled[0]}"[:80],
        summary=f"user cancelled page write for {page_id}",
    )
    return Response(status_code=204)


@pages_router.post("/pages/{page_id}/open")
def post_page_open(page_id: str, svc: Svc, uid: User, tasks: BackgroundTasks,
                   rewrite: Annotated[bool, Query()] = False) -> PageOut:
    """The user opens the page (current page, D7) with a lazy update: 0 calls unless K moved into a
    conflict; without a gateway the conflicts stay unresolved. An unwritten page is only opened:
    nothing writes it (its write starts from 「开始生成」 / the learning flow, `organize`). A page an
    RSI change left out of date is served as it is; only the page view's open (`?rewrite=1`) starts
    its rewrite under the current spec as a page workflow (`rsi_runs.stale_rewrite`) — a re-open
    after an action or a review card's answer does not. The goal check a 「学完」 could not write is
    tried again in the background."""
    from evowiki.service import routes_wiki as wiki

    with llm_flow():
        opened = open_page_flow(wiki.PgRepo(svc.pool), wiki._optional_gateway(svc, uid), uid, page_id,
                                now=svc.clock(), new_id=svc.new_id)
    if check_due(wiki.PgRepo(svc.pool).load(uid), page_id):
        tasks.add_task(_due_goal_check, svc, uid, page_id)
    out = get_page(page_id, svc, uid).model_copy(update={"llm_calls": opened.llm_calls})
    if out.organized and not out.trashed and out.write is None:
        wiki.kick_writes(svc, uid)
        if rewrite and stale_rewrite(svc, uid, page_id):
            out = out.model_copy(update={"rewriting": True})
    return out


class SectionPageOut(SectionOut):
    page: PageOut


class SectionFeedbackPageOut(FeedbackOut):
    page: PageOut


class FeedbackPageOut(PageFeedbackOut):
    page: PageOut


class UndoPageOut(FeedbackUndoOut):
    page: PageOut


class CompletedPageOut(DoneOut):
    page: PageOut


def _section_page(svc: Services, uid: str, page_id: str, sid: str) -> SectionPageOut:
    page = get_page(page_id, svc, uid)
    section = next((s for s in page.sections if s.id == sid), None)
    if section is None:
        raise WikiConflict("这一段已被删除")
    return SectionPageOut(**section.model_dump(), page=page)


@pages_router.post("/pages/{page_id}/sections/{sid}/fold")
def post_fold(page_id: str, sid: str, body: FoldIn, svc: Svc, uid: User) -> SectionPageOut:
    from evowiki.service import routes_wiki as wiki

    set_fold(wiki.PgRepo(svc.pool), uid, page_id, sid, body.folded, now=svc.clock(), new_id=svc.new_id)
    return _section_page(svc, uid, page_id, sid)


@pages_router.post("/pages/{page_id}/lecture")
def post_lecture(page_id: str, svc: Svc, uid: User, tasks: BackgroundTasks) -> LectureOut:
    """讲课: the teacher's talk for the page's present text (one call, `wikiapp.lecture`); a page that has
    it returns it (0 calls). After a new talk, sections without key sentences get them in the background
    (`wikiapp.reading_keys`), for 「要点」."""
    from evowiki.service import routes_wiki as wiki

    assets = svc.deep.assets if svc.deep is not None else None

    def screen(asset_id: str) -> str:
        asset = assets.get(uid, asset_id) if assets is not None else None
        if asset is None:
            return ""
        return "；".join([asset.meta.title, *asset.meta.check.readings[:3]])[:900]

    repo, gateway = wiki.PgRepo(svc.pool), wiki._optional_gateway(svc, uid)

    def mark_keys() -> None:
        try:
            mark_page_keys(repo, gateway, uid, page_id, clock=svc.clock, new_id=svc.new_id)
        except Exception:
            log.warning("key sentences for %s/%s not marked", uid, page_id, exc_info=True)

    with llm_flow():
        return LectureOut(beats=write_lecture(
            repo, gateway, uid, page_id, now=svc.clock(), new_id=svc.new_id, screen=screen,
            on_written=lambda: tasks.add_task(mark_keys)))


@pages_router.post("/pages/{page_id}/sections/{sid}/pin")
def post_pin(page_id: str, sid: str, body: PinIn, svc: Svc, uid: User) -> SectionPageOut:
    from evowiki.service import routes_wiki as wiki

    set_pin(wiki.PgRepo(svc.pool), uid, page_id, sid, body.pinned, now=svc.clock(), new_id=svc.new_id)
    return _section_page(svc, uid, page_id, sid)


@pages_router.post("/pages/{page_id}/done")
def post_done(page_id: str, svc: Svc, uid: User) -> CompletedPageOut:
    with llm_flow():
        done = _complete_page(svc, uid, page_id)
        return CompletedPageOut(**done.model_dump(), page=get_page(page_id, svc, uid))


@contextmanager
def _page_changed_409() -> Iterator[None]:
    """PageChanged (the page a feedback is about was rewritten meanwhile) → 409 with its text, the
    status the section rewrite's `conflict` error event has."""
    try:
        yield
    except PageChanged as exc:
        raise WikiConflict(str(exc), code="feedback_stale", public_message=
            "This content changed before the feedback could be applied. Refresh and try again.") from exc


@pages_router.post("/pages/{page_id}/sections/{sid}/feedback")
def post_feedback(page_id: str, sid: str, body: FeedbackIn, svc: Svc, uid: User,
                  tasks: BackgroundTasks) -> SectionFeedbackPageOut:
    """「不会」 on a section (0 calls for the fold; works without a gateway). The RSI tick runs after
    the response."""
    from evowiki.service import routes_wiki as wiki

    with llm_flow(), _page_changed_409():
        writable_page(wiki.PgRepo(svc.pool).load(uid), page_id)
        out = wiki.feedback_know(wiki.PgRepo(svc.pool), wiki._optional_gateway(svc, uid), uid, page_id, sid,
                            now=svc.clock(), new_id=svc.new_id, shown=body.artifact_id)
    _tick(tasks, svc, uid)
    section = _section_page(svc, uid, page_id, sid)
    return SectionFeedbackPageOut(page=section.page, section=section, change=out.change)


@pages_router.post("/pages/{page_id}/feedback", status_code=201)
def post_page_feedback(page_id: str, body: PageFeedbackIn, svc: Svc,
                       uid: User, tasks: BackgroundTasks) -> FeedbackPageOut:
    """Page feedback, understood and answered at once (Obsidian flow; `wikiapp.feedback_loop`):
    the signal is always recorded; one understanding call; 「不会」 for the missing concepts and the
    K-change pass; this page patched (undo: POST …/feedback/{feedback_id}/undo). The signal
    counts toward the user's next RSI round like any other (`rsi` = "queued" with text and `apply`).
    Without a gateway, or when the answer cannot be used: 201 with `understood` false and `reason`
    (only the signal was kept). Unknown page 404; a section_id not in the outline 422."""
    from evowiki.service import routes_wiki as wiki

    deep = svc.deep
    library = getattr(svc, "library", None)
    with llm_flow(), _page_changed_409():
        out = wiki.page_feedback_loop(
            wiki.PgRepo(svc.pool), wiki._optional_gateway(svc, uid), uid, page_id, body, now=svc.clock(),
            new_id=svc.new_id, components=library.list() if library is not None else (),
            assets=deep.assets if deep is not None else None,
            checker=deep.checker if deep is not None else None)
    _tick(tasks, svc, uid)
    return FeedbackPageOut(**out.model_dump(), page=get_page(page_id, svc, uid))


@pages_router.post("/pages/{page_id}/feedback/{feedback_id}/undo")
def post_page_feedback_undo(page_id: str, feedback_id: str, svc: Svc,
                            uid: User) -> UndoPageOut:
    """撤回 a page-feedback patch: the page goes back to its record before that feedback, while its
    content is still what the feedback left. 404 unknown; 409 already undone / changed since."""
    from evowiki.service import routes_wiki as wiki

    out = undo_feedback(wiki.PgRepo(svc.pool), uid, page_id, feedback_id, now=svc.clock(), new_id=svc.new_id)
    return UndoPageOut(**out.model_dump(), page=get_page(page_id, svc, uid))


@pages_router.post("/pages/{page_id}/hand-edit")
def post_hand_edit(page_id: str, body: HandEditIn, svc: Svc, uid: User) -> HandEditOut:
    """A hand edit in the note: the changed sections written and locked, deleted ones gone (0 calls).
    404 unknown page; 409 a section is gone or the page is being written; 422 not allowed."""
    from evowiki.service import routes_wiki as wiki

    def _is_running() -> bool:
        reconcile_page_runs(svc, uid, page_id)
        return any(r.page_id == page_id for r in svc.runs.store.live_of(uid))

    out = hand_edit_flow(wiki.PgRepo(svc.pool), uid, page_id, body, now=svc.clock(), new_id=svc.new_id,
                         ledger=svc.actions, running=_is_running)
    if svc.bot_notify is not None:
        svc.bot_notify(uid)          # bot.card_stale: is the section's card still right?
    return out.model_copy(update={"page": get_page(page_id, svc, uid)})


@pages_router.post("/pages/{page_id}/hand-edit/{edit_id}/undo")
def post_hand_edit_undo(page_id: str, edit_id: str, svc: Svc, uid: User) -> HandEditOut:
    """撤销 a hand edit: its sections as they were. 404 unknown; 409 already undone / changed since."""
    from evowiki.service import routes_wiki as wiki

    out = undo_hand_edit(wiki.PgRepo(svc.pool), uid, page_id, edit_id, now=svc.clock(),
                         new_id=svc.new_id, ledger=svc.actions)
    return out.model_copy(update={"page": get_page(page_id, svc, uid)})


@pages_router.post("/pages/{page_id}/fit", status_code=201)
def post_page_fit(page_id: str, svc: Svc, uid: User) -> SignalCreatedOut:
    """基本合适 at the end of a page: a `page_fit` signal (0 calls)."""
    from evowiki.service import routes_wiki as wiki

    writable_page(wiki.PgRepo(svc.pool).load(uid), page_id)
    return page_fit_flow(wiki.PgRepo(svc.pool), uid, page_id, now=svc.clock(), new_id=svc.new_id)


@pages_router.post("/pages/{page_id}/checks/{sid}")
def post_check(page_id: str, sid: str, body: CheckAnswerIn, svc: Svc, uid: User,
               tasks: BackgroundTasks) -> CheckAnswerOut:
    from evowiki.service import routes_wiki as wiki

    with llm_flow():
        writable_page(wiki.PgRepo(svc.pool).load(uid), page_id)
        out = answer_check(wiki.PgRepo(svc.pool), wiki._optional_gateway(svc, uid), uid, page_id, sid,
                           body.choice, now=svc.clock(), new_id=svc.new_id,
                           shown=body.artifact_id)
    _tick(tasks, svc, uid)
    return out


@pages_router.post("/pages/{page_id}/checks/{sid}/followup")
def post_check_followup(page_id: str, sid: str, body: CheckFollowupIn, svc: Svc, uid: User,
                        tasks: BackgroundTasks) -> CheckFollowupOut:
    """After a wrong answer on this section (page check, or a review card in check / cue mode):
    slip / learned schedule a new confirmation question (one generator call; 503 without a
    gateway, 502 when no usable question — nothing recorded); unclear records 「看不懂」 and returns
    where to review + a quote for the assistant (0 calls). After a right check answer (page check
    or check-mode review card): sure / vague / guess say how sure he was (0 calls). 404 no such
    answer, 422 a choice of the other kind (or a slip on 不知道 / a cue card), 409 already followed
    up (or vague / guess after the cell was tested again)."""
    from evowiki.service import routes_wiki as wiki

    writable_page(wiki.PgRepo(svc.pool).load(uid), page_id)
    gw = wiki._optional_gateway(svc, uid)
    if body.choice in ("slip", "learned"):
        gw = wiki.require(svc.gateway, uid)
    with llm_flow():
        out = followup(wiki.PgRepo(svc.pool), gw, uid, page_id, sid, body, now=svc.clock(),
                       new_id=svc.new_id)
    _tick(tasks, svc, uid)
    return out


@pages_router.post("/k/cells/{cell}/declare")
def post_declare(cell: str, body: DeclareIn, svc: Svc, uid: User) -> DeclareOut:
    from evowiki.service import routes_wiki as wiki

    with llm_flow():
        out = declare_flow(wiki.PgRepo(svc.pool), wiki._optional_gateway(svc, uid), uid, cell, body.value,
                           now=svc.clock(), new_id=svc.new_id)
    return out


# ---- reference cards, catalog, K grid, settings ----

@pages_router.post("/pages/{page_id}/collapse")
def post_collapse(page_id: str, svc: Svc, uid: User) -> ShelveOut:
    """「收为参考卡」 (0 calls); 409 when the page's targets are not all 确定会 (or it is shelved)."""
    from evowiki.service import routes_wiki as wiki

    with llm_flow():
        writable_page(wiki.PgRepo(svc.pool).load(uid), page_id)
        return shelf.collapse(wiki.PgRepo(svc.pool), uid, page_id, now=svc.clock(), new_id=svc.new_id)


@pages_router.post("/pages/{page_id}/expand")
def post_expand(page_id: str, svc: Svc, uid: User) -> ShelveOut:
    """「恢复成完整页」 (0 calls); 409 when the page is not shelved."""
    from evowiki.service import routes_wiki as wiki

    with llm_flow():
        writable_page(wiki.PgRepo(svc.pool).load(uid), page_id)
        return shelf.expand(wiki.PgRepo(svc.pool), uid, page_id, now=svc.clock(), new_id=svc.new_id)


router = APIRouter()
router.include_router(writes_router, prefix="/wiki")
