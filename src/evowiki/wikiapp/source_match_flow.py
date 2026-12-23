"""The DBOS workflow `evowiki.source_match` (D): when a supplement material
has finished importing, find the user's pages it covers (`wikiapp.source_match`), record the wiki
event `SourceMatched` and wake the Bot, which turns it into a 资料更新 suggestion.

`start_match` is the import's `on_ready` hook; `start_match_after_use` is the 资料加入 hook
(`wikiapp.source_events.source_added`) for a `supplement` use added after the import ended. Both look at
the material's uses before starting anything: only a material with no use yet or a `supplement`
use is matched; one that is only a chat attachment (`ask`) or was added to learn / understand /
prepare an exam returns without a workflow, so its id `source_match:<user>:<source>` stays free
for a later `supplement` use. The import runs its end again on every retry, so the hook may be
called many times: the fixed id makes a second start return the first workflow.

A page written later may be about what an older material covers, and its writer may not have used that
material: `match_new_page` (run once a page's first text is written, `page_flows.PageDeps.on_first_text`)
runs the same body for that page alone, with each material already matched that comes near it by the
vectors (at most PAGE_SOURCES), under `source_match:<user>:<source>:page:<page>`: once per page and material.

Steps (each a `durable.step`, values JSON): `match.uses` checks again (the workflow may start
late) and stops quietly for a deleted / unusable / non-supplement material or one already
matched; `match.vectors` takes the material's section vectors (same embedder tag only) and
embeds the user's EvoWiki pages on the fly (not the user's own notes, not the trash), and
returns the candidates only, not the vectors (they would bloat the checkpoint); a material without
section vectors under that tag ends the run `failed` (logged, no event: `pages=()` would mark it
matched for good); `match.judge`
asks the model, or records `pages=()` without a call when no candidate passes the vectors'
first cut; `match.commit` commits the event (once per source: checked first, fixed event id)
and then calls the Bot's notify. A failed judgement (bad output, no model, a 402, the user's
spending cap) is tried again in the same workflow after RETRY_WAITS_S; after the last one the run ends
without an event, and the next start of the service tries again, once a day at most, under an id of
its own (`start_pending_matches`).

DBOS cannot start a workflow inside a step, and a start from the body would be recorded as a
child of it: starts and the Bot's wake-up run on a short thread with an empty context
(`durable.outside_dbos`; the same reason `page_flows` kicks from a thread). Registered by the
decorator at import: import this module before `dbos_app.launch` (`DurableRuntime.start` does)."""

import contextvars
import logging
import threading
import time
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal

from dbos import DBOS
from psycopg_pool import ConnectionPool

from evowiki.agent import durable
from evowiki.clock import Clock
from evowiki.goals.observe import JsonLLM
from evowiki.llm.run_context import traced_entry
from evowiki.retrieval.embed import Embedder
from evowiki.runtime.llm_calls import LLM_BUDGET, LLM_UNAVAILABLE, LLMUnavailable
from evowiki.sources import store
from evowiki.sources.locate import locate_json
from evowiki.sources.uses import match_wanted
from evowiki.store import pinned
from evowiki.store.wiki import WikiEventConflict
from evowiki.wikiapp.events import MatchedPage, PageRecord, SourceMatched, WikiEvent
from evowiki.wikiapp.repo import Commit, Repo, WikiConflict
from evowiki.wikiapp.source_match import (
    CANDIDATES,
    MIN_SCORE,
    Candidate,
    MatchFailed,
    candidates,
    judge,
    page_text,
    section_head,
)

log = logging.getLogger("evowiki.wikiapp.source_match_flow")

EMBED_BATCH = 64
COMMIT_TRIES = 3
PAGE_SOURCES = 3        # older materials asked about for one new page (one small call each)
RETRY_WAITS_S = (60.0, 300.0)   # waits before the 2nd and 3rd try of a failed judgement
USE_WAIT_S = 30.0       # how long `start_match_after_use` waits for the use's commit
USE_POLL_S = 0.2
_USABLE = ("ready", "partial")


@dataclass
class MatchDeps:
    pool: ConnectionPool
    repo: Repo
    embedder: Embedder
    llm_for: Callable[[str], JsonLLM | None]   # user_id -> fast-tier JsonLLM; None: no gateway
    clock: Clock
    notify: Callable[[str], None] | None = None   # the Bot's wake-up; None: the Bot is off
    sleep: Callable[[float], None] = time.sleep   # outside DBOS (tests)


_deps: MatchDeps | None = None


def install(deps: MatchDeps) -> None:
    global _deps
    _deps = deps


def uninstall() -> None:
    global _deps
    _deps = None


def installed() -> MatchDeps:
    if _deps is None:
        raise RuntimeError("sources.match_flow.install(deps) was not called: no deps for matches")
    return _deps


def workflow_id(user_id: str, source_id: str, use_id: str | None = None) -> str:
    return f"source_match:{user_id}:{source_id}:{use_id}" if use_id else f"source_match:{user_id}:{source_id}"


def page_workflow_id(user_id: str, source_id: str, page_id: str) -> str:
    return f"source_match:{user_id}:{source_id}:page:{page_id}"


def wanted(uses: Iterable[str | Mapping[str, Any]], *, origin: str | None = None) -> bool:
    """A material is matched when it has a `supplement` use, or no use yet on a non-`chat_temp`
    material."""
    return match_wanted(uses, origin=origin)


def _eligible(
    row: store.SourceRow | None,
    use_rows: Sequence[Mapping[str, Any]],
    *,
    use_id: str | None = None,
    tracked_use_ids: Iterable[str] = (),
    require_usable: bool = True,
) -> bool:
    if row is None or row.deleted_at is not None:
        return False
    if require_usable and row.status not in _USABLE:
        return False
    if not match_wanted(use_rows, origin=row.origin):
        return False
    if use_id is not None and not any(
        u["use_id"] == use_id and u["use"] == "supplement" for u in use_rows
    ):
        return False
    tracked = tuple(tracked_use_ids)
    return not tracked or any(
        u["use"] == "supplement" and u["use_id"] in tracked for u in use_rows
    )


def _start(wid: str, user_id: str, source_id: str) -> None:
    prefix = f"source_match:{user_id}:{source_id}:"
    use_id = wid.removeprefix(prefix).split(AGAIN)[0] if wid.startswith(prefix) else ""
    if use_id:
        durable.start_root(match_workflow, wid, user_id, source_id, use_id)
    else:
        durable.start_root(match_workflow, wid, user_id, source_id)


AGAIN = "@"        # after a match id: the day a match that ended without a result is tried again


def _ended(wid: str) -> bool:
    """The workflow ran to its end (one still running or waiting to be resumed goes on by itself, and one
    whose status cannot be read is started under its own id, which never runs it twice)."""
    from evowiki.agent.dbos_app import workflow_status

    try:
        status = workflow_status(wid)
    except Exception:
        log.warning("the status of %s cannot be read", wid, exc_info=True)
        return False
    return status in ("SUCCESS", "ERROR", "MAX_RECOVERY_ATTEMPTS_EXCEEDED", "CANCELLED")


def start_match(user_id: str, source_id: str, *, use_id: str | None = None, again: str | None = None) -> None:
    """The import's `on_ready`: starts the match of a supplement material (idempotent by its
    workflow id). When `use_id` is given, verifies that use is still active and the import has
    ended `done`. `again` (a date): the first match may have ended without a result; then one more runs
    under an id of its own. Never raises: a failed start is logged and the import ends as it would."""
    try:
        with installed().pool.connection() as conn:
            row = store.get_source(conn, user_id, source_id)
            uses = store.uses_of(conn, user_id, source_id)
        if row is None or row.deleted_at is not None:
            return
        if use_id is not None:
            if not any(u["use_id"] == use_id and u["use"] == "supplement" for u in uses):
                log.info("source match %s/%s: use %s is no longer active; skipping", user_id,
                         source_id, use_id)
                return
            if row.progress.get("end") != "done":
                return
        if not _eligible(row, uses, use_id=use_id, require_usable=False):
            return
        wid = workflow_id(user_id, source_id, use_id)
        if again is not None and _ended(wid):
            wid = f"{wid}{'' if use_id else ':'}{AGAIN}{again}"
        _start(wid, user_id, source_id)
    except Exception:
        log.exception("source match %s/%s could not be started", user_id, source_id)


def _start_match_for_use(user_id: str, source_id: str, use_id: str) -> None:
    """Post-commit runner for a `supplement` use: verifies the use is still active and the import
    is done before calling `start_match(user_id, source_id, use_id=use_id)`."""
    deps = _deps
    if deps is None:
        return
    try:
        with deps.pool.connection() as conn:
            uses = store.uses_of(conn, user_id, source_id)
            if not any(u["use_id"] == use_id and u["use"] == "supplement" for u in uses):
                return
            row = store.get_source(conn, user_id, source_id)
        if row is None or row.deleted_at is not None or row.progress.get("end") != "done":
            return               # deleted, or still importing: `on_ready` starts it
        start_match(user_id, source_id, use_id=use_id)
    except Exception:
        log.exception("source match %s/%s after use %s could not be started", user_id,
                      source_id, use_id)


def start_match_after_use(user_id: str, source_id: str, use_id: str, *, conn: Any = None) -> None:
    """The 资料加入 hook (`wikiapp.source_events.source_added`) for a `supplement` use. When `conn`
    is managed by `user_writer` or `pinned.transaction`, schedules match startup strictly after
    the outermost transaction commits (no polling thread, no timeout on slow commits, never runs
    on rollback). Falls back to a visibility-wait thread only for unmanaged raw connections.
    Never raises."""
    deps = _deps
    if deps is None:
        log.debug("source %s/%s: no match runtime, the supplement use starts no match", user_id,
                  source_id)
        return
    if conn is not None and pinned.on_commit(
            conn, lambda: _start_match_for_use(user_id, source_id, use_id)):
        return

    def body() -> None:
        try:
            deadline = time.monotonic() + USE_WAIT_S
            while True:
                with deps.pool.connection() as c:
                    seen = any(u["use_id"] == use_id
                               for u in store.uses_of(c, user_id, source_id))
                    row = store.get_source(c, user_id, source_id) if seen else None
                if seen:
                    break
                if time.monotonic() >= deadline:
                    log.warning("source %s/%s: use %s never became visible (rolled back?): "
                                "no match started", user_id, source_id, use_id)
                    return
                time.sleep(USE_POLL_S)
            if row is None or row.deleted_at is not None or row.progress.get("end") != "done":
                return               # deleted, or still importing: `on_ready` starts it
            start_match(user_id, source_id, use_id=use_id)
        except Exception:
            log.exception("source match %s/%s after use %s could not be started", user_id,
                          source_id, use_id)
    threading.Thread(target=contextvars.Context().run, args=(body,), name="source-match-use",
                     daemon=True).start()


def start_pending_matches(pool: ConnectionPool) -> int:
    """Startup catch-up for committed `supplement` (or untagged) full-imported sources whose
    process exited before `start_match` launched the match workflow, or whose match failed. Idempotent
    by workflow id."""
    deps = _deps
    if deps is None:
        return 0
    with pool.connection() as conn:
        rows = conn.execute(
            """
            select s.user_id,
                   s.source_id,
                   (
                     select u.use_id from source_use u
                     where u.user_id = s.user_id and u.source_id = s.source_id and u.use = 'supplement'
                     order by u.created_at desc, u.use_id desc
                     limit 1
                   ) as use_id
            from source s
            where s.deleted_at is null
              and s.status in ('ready', 'partial')
              and s.progress->>'end' = 'done'
              and (
                exists (
                  select 1 from source_use u
                  where u.user_id = s.user_id and u.source_id = s.source_id and u.use = 'supplement'
                )
                or (
                  s.origin is distinct from 'chat_temp'
                  and not exists (
                    select 1 from source_use u
                    where u.user_id = s.user_id and u.source_id = s.source_id
                  )
                )
              )
            order by s.user_id, s.source_id
            """
        ).fetchall()
    started = 0
    for r in rows:
        uid = r["user_id"] if isinstance(r, Mapping) else r[0]
        sid = r["source_id"] if isinstance(r, Mapping) else r[1]
        use_id = r["use_id"] if isinstance(r, Mapping) else r[2]
        if _already(deps.repo, uid, sid):
            continue
        start_match(uid, sid, use_id=use_id, again=f"{deps.clock():%Y%m%d}")
        started += 1
    return started


def match_new_page(user_id: str, page_id: str) -> int:
    """A page has its first text: starts its match with the older materials near it; how many. Never raises
    (the page is written whatever happens here)."""
    deps = _deps
    if deps is None:
        return 0
    try:
        near = _older_materials(deps, user_id, page_id)
        for sid in near:
            durable.start_root(match_workflow, page_workflow_id(user_id, sid, page_id), user_id, sid, None, page_id)
        return len(near)
    except Exception:
        log.exception("the older materials of the new page %s/%s could not be matched", user_id, page_id)
        return 0


def _older_materials(deps: MatchDeps, user_id: str, page_id: str) -> list[str]:
    """The materials matched before that come near this page by the vectors, nearest first."""
    rec = _page(deps, user_id, page_id)
    if rec is None:
        return []
    seen = [e.body for e in deps.repo.wiki_events_of(user_id, ["source_matched"])]
    told = {b.source_id for b in seen if any(p.page_id == page_id for p in b.pages)}
    e = deps.embedder
    vecs: dict[str, dict[str, list[float]]] = {}
    with deps.pool.connection() as conn:
        for sid in dict.fromkeys(b.source_id for b in seen):
            uses = store.uses_of(conn, user_id, sid)
            if (sid not in told and _eligible(store.get_source(conn, user_id, sid), uses)
                    and _may_tell(rec, sid, uses)):
                vecs[sid] = store.section_vectors(conn, user_id, sid, (e.id, e.model_version, e.dim))
    if not any(vecs.values()):
        return []
    (mine,) = e.embed_documents([page_text(rec)])
    scores = {sid: found[0][1] for sid, v in vecs.items() if (found := candidates({page_id: mine}, v, k=1))}
    near = sorted((sid for sid, s in scores.items() if s >= MIN_SCORE), key=lambda sid: (-scores[sid], sid))
    return near[:PAGE_SOURCES]


def _page(deps: MatchDeps, user_id: str, page_id: str) -> PageRecord | None:
    """The page as it is, when it has its text and is not in the trash."""
    state = deps.repo.load(user_id).state
    rec = state.pages.get(page_id)
    return rec if rec is not None and rec.has_body and page_id not in state.trashed_pages else None


def _may_tell(rec: PageRecord, source_id: str, use_rows: Iterable[Mapping[str, Any]]) -> bool:
    """Not a page the material was added for (a use's `page_id`: a revise from pasted text or a URL) nor
    one whose current text was written from it (`PageRecord.sources`)."""
    return (all(u["page_id"] != rec.page_id for u in use_rows)
            and all(s.source_id != source_id for s in rec.sources))

# ---- the body -------------------------------------------------------------------------------

def _already(repo: Repo, user_id: str, source_id: str, page_id: str | None = None) -> bool:
    """The material was matched; with `page_id`, it was told about for this page."""
    return any(e.body.source_id == source_id
               and (page_id is None or any(p.page_id == page_id for p in e.body.pages))
               for e in repo.wiki_events_of(user_id, ["source_matched"]))


def _check(deps: MatchDeps, user_id: str, source_id: str, *, use_id: str | None = None,
           page_id: str | None = None) -> dict[str, Any] | None:
    with deps.pool.connection() as conn:
        row = store.get_source(conn, user_id, source_id)
        use_rows = store.uses_of(conn, user_id, source_id)
    if not _eligible(row, use_rows, use_id=use_id, require_usable=True):
        return None
    if _already(deps.repo, user_id, source_id, page_id):
        return None
    assert row is not None
    tracked_use_ids = (
        [use_id]
        if use_id is not None
        else [u["use_id"] for u in use_rows if u["use"] == "supplement"]
    )
    return {"title": row.title, "use_ids": tracked_use_ids}


def _candidates(deps: MatchDeps, user_id: str, source_id: str, *,
                use_ids: Iterable[str] = (), page_id: str | None = None) -> list[list[Any]] | Literal["skipped"] | None:
    """[page_id, score, [section ids]] of the pages at or above MIN_SCORE, best first. None: the
    material has no section vectors under this embedder (a failure, not "covers nothing").
    "skipped": the source is no longer eligible for matching (deleted, `chat_temp` without
    `supplement`, or tracked `supplement` use revoked).
    Only pages that may be told (`_may_tell`); with `page_id`, only that one."""
    e = deps.embedder
    with deps.pool.connection() as conn:
        row = store.get_source(conn, user_id, source_id)
        use_rows = store.uses_of(conn, user_id, source_id)
        if not _eligible(row, use_rows, tracked_use_ids=use_ids, require_usable=True):
            return "skipped"
        secs = store.section_vectors(conn, user_id, source_id, (e.id, e.model_version, e.dim))
    if not secs:
        return None
    state = deps.repo.load(user_id).state
    recs = [r for pid, r in state.pages.items()
            if r.has_body and pid not in state.trashed_pages   # never the user's notes / a page
            # still being written
            and page_id in (None, pid) and _may_tell(r, source_id, use_rows)]
    if not recs:
        return []
    texts = [page_text(r) for r in recs]
    vecs: list[list[float]] = []
    for i in range(0, len(texts), EMBED_BATCH):
        vecs.extend(e.embed_documents(texts[i:i + EMBED_BATCH]))
    found = candidates({r.page_id: v for r, v in zip(recs, vecs, strict=True)}, secs,
                       k=CANDIDATES)
    return [[pid, score, list(sids)] for pid, score, sids in found if score >= MIN_SCORE]


def _judge(deps: MatchDeps, user_id: str, source_id: str, title: str,
           found: list[list[Any]], *, use_ids: Iterable[str] = ()) -> dict[str, Any]:
    """{"pages": [MatchedPage json]}, {"skipped": True}, or {"failed": why} (logged by the body)."""
    with deps.pool.connection() as conn:
        row = store.get_source(conn, user_id, source_id)
        use_rows = store.uses_of(conn, user_id, source_id)
        if not _eligible(row, use_rows, tracked_use_ids=use_ids, require_usable=True):
            return {"skipped": True}
        if not found:
            return {"pages": []}
        rows = {s.section_id: s for s in store.sections(conn, user_id, source_id)}
    llm = deps.llm_for(user_id)
    if llm is None:
        return {"failed": "no LLM"}
    state = deps.repo.load(user_id).state
    cands = []
    for pid, score, sids in found:
        rec = state.pages.get(pid)
        if rec is None or not rec.has_body or pid in state.trashed_pages:
            continue                        # gone (or rewritten from scratch) since the vectors
        shown = tuple((sid, rows[sid].title, section_head(rows[sid].title, rows[sid].text))
                      for sid in sids if sid in rows)
        if shown:
            cands.append(Candidate(page_id=pid, title=rec.title, text=page_text(rec),
                                   score=float(score), sections=shown))
    try:
        pages = judge(llm, title, cands)
    except (MatchFailed, LLMUnavailable, *LLM_UNAVAILABLE, *LLM_BUDGET) as exc:
        return {"failed": repr(exc)}
    with deps.pool.connection() as conn:
        doc = store.get_document(conn, user_id, source_id)
    pages = [p.model_copy(update={"locators": tuple(
        locate_json(doc, source_id, rows[sid].page_from, rows[sid].title) for sid in p.section_ids)})
        for p in pages]
    return {"pages": [p.model_dump(mode="json") for p in pages]}


def _commit(deps: MatchDeps, user_id: str, source_id: str, title: str,
            pages: list[dict[str, Any]], *, use_ids: Iterable[str] = (), page_id: str | None = None) -> bool:
    """Commits the event once per source (with `page_id`: once per page and source, only when it covers
    the page); True when this call committed it (then the Bot is
    woken). Only conflicting writes are retried: SourceMatched itself is benign to others. A
    source deleted or whose tracked `supplement` use was revoked while it was judged gets no
    event and no notification (False)."""
    if page_id is not None and not pages:
        return False
    tracked = tuple(use_ids)
    body = SourceMatched(source_id=source_id, title=title, page_id=page_id,
                         pages=tuple(MatchedPage.model_validate(p) for p in pages))
    ev = WikiEvent(event_id=f"source_matched:{user_id}:{source_id}" + (f":{page_id}" if page_id else ""), ts=deps.clock(), body=body)
    for attempt in range(COMMIT_TRIES):
        try:
            with pinned.wiki_transaction(deps.pool) as conn:
                row = store.get_source(conn, user_id, source_id)
                use_rows = store.uses_of(conn, user_id, source_id)
                if not _eligible(row, use_rows, tracked_use_ids=tracked, require_usable=True):
                    log.info("source match %s/%s: source no longer eligible for matching; skipping commit",
                             user_id, source_id)
                    return False
                if _already(deps.repo, user_id, source_id, page_id):
                    return False
                deps.repo.commit(deps.repo.load(user_id), Commit(wiki=[ev]))
            break
        except WikiEventConflict:           # another run committed it meanwhile
            return False
        except WikiConflict:
            if attempt == COMMIT_TRIES - 1:
                raise
    notify = deps.notify
    if notify is not None:
        try:
            durable.outside_dbos(lambda: notify(user_id))
        except Exception:      # the event is in; the Bot's sweep picks it up
            log.exception("bot notify after the match of %s/%s failed", user_id, source_id)
    return True


@traced_entry("source_match", subject="source_id")
def run_match(user_id: str, source_id: str, deps: MatchDeps, *, use_id: str | None = None,
              page_id: str | None = None) -> str:
    """The body: "skipped" (nothing to match), "failed" (logged, no event) or "matched"."""
    checked = durable.step("match.uses", lambda: _check(deps, user_id, source_id, use_id=use_id, page_id=page_id))
    if checked is None:
        return "skipped"
    tracked_uses = tuple(checked.get("use_ids") or (() if use_id is None else (use_id,)))
    found = durable.step("match.vectors", lambda: _candidates(deps, user_id, source_id,
                                                              use_ids=tracked_uses, page_id=page_id))
    if found == "skipped":
        return "skipped"
    if found is None:       # fail closed: an empty match would hide the material for good
        log.warning("source match %s/%s: no suggestion, the material has no section vectors "
                    "under embedder %s", user_id, source_id, deps.embedder.model_version)
        return "failed"
    judged = durable.step("match.judge", lambda: _judge(deps, user_id, source_id,
                                                        checked["title"], found,
                                                        use_ids=tracked_uses))
    for wait in RETRY_WAITS_S:                  # a passing failure: try again, not the user
        if "failed" not in judged:
            break
        log.warning("source match %s/%s: the judgement failed (%s), trying again in %.0f s", user_id, source_id,
                    judged["failed"], wait)
        durable.sleep(wait, deps.sleep)
        judged = durable.step("match.judge", lambda: _judge(deps, user_id, source_id, checked["title"], found,
                                                            use_ids=tracked_uses))
    if judged.get("skipped"):
        return "skipped"
    if "failed" in judged:
        log.warning("source match %s/%s: no suggestion, the judgement failed: %s", user_id,
                    source_id, judged["failed"])
        return "failed"
    committed = durable.step("match.commit", lambda: _commit(deps, user_id, source_id,
                                                             checked["title"], judged["pages"],
                                                             use_ids=tracked_uses, page_id=page_id))
    return "matched" if committed else "skipped"


@DBOS.workflow(name="evowiki.source_match")
def match_workflow(user_id: str, source_id: str, use_id: str | None = None, page_id: str | None = None) -> None:
    run_match(user_id, source_id, installed(), use_id=use_id, page_id=page_id)
