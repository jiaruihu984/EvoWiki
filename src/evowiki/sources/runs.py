"""Import runs: one workflow per source and run generation, id
`source:<user>:<source>` for generation 0 and `source:<user>:<source>:<gen>` after it (a retry
or a learning use without a full import bumps the source's `run_gen` and starts the next one);
its items a stream that any number of followers read from the start (the same scheme as
page runs).
`follow` and `cancel` act on the source's newest generation.

- `DbosSourceRuns` (the service): `evowiki.source_import` enqueued on the queue `SOURCE_QUEUE`
  (one import at a time, across all users and processes) under `SetWorkflowID`; a second start of
  the same id returns the running / finished workflow, it never runs twice. `follow` is
  `DBOS.read_stream`; while the run still waits in the queue it first says so (`MSG_QUEUED`, a
  `progress` item the card shows as its message).
- `InlineSourceRuns` (tests, scripts): the same body in a `durable.virtual_workflow`, the items
  in an in-memory log.

A follower always gets an end item: when the stream has none (the run stopped because the
source was deleted, the workflow is unknown, the log is gone after a restart) the end is told
from the source's stored state (`settled`)."""

import logging
import time
from collections.abc import Callable, Iterator
from threading import Condition, Lock
from typing import Literal, Protocol

from psycopg_pool import ConnectionPool
from pydantic import BaseModel

from evowiki.agent import durable
from evowiki.sources import store
from evowiki.sources.importer import (
    ImportDeps,
    ImportJob,
    SourceDone,
    SourceFailed,
    SourceProgress,
    execute,
)

log = logging.getLogger("evowiki.sources.runs")

Item = tuple[str, BaseModel]
END_EVENTS = frozenset({"done", "error"})
_REGISTRY: dict[str, type[BaseModel]] = {
    c.__name__: c for c in (SourceProgress, SourceDone, SourceFailed)}

MSG_NOT_FOUND = "未找到该资料"
MSG_DELETED = "这份资料已经删除了"
MSG_FAILED = "导入失败了，可以删掉重新上传"
MSG_INTERRUPTED = "导入中断了，可以删掉重新上传"
MSG_LAYOUT_INTERRUPTED = "版面解析中断了，已有文本仍可读，可点击重试继续解析"
MSG_RUN_IN_PROGRESS = "资料仍在处理中，请稍候"
MSG_STATUS_UNKNOWN = "暂时无法查询解析任务状态，请稍后刷新重试"
MSG_QUEUED = "排队中，等待处理"
SOURCE_QUEUE = "source-imports"
ASK_QUEUE = "source-asks"
TEXT_QUEUE = "source-texts"
START_WAIT_S = 5.0     # how long a follower waits for a run that was just asked for

RunState = Literal["active", "terminated", "missing", "unknown"]


def workflow_id(user_id: str, source_id: str, gen: int = 0) -> str:
    return f"source:{user_id}:{source_id}" + (f":{gen}" if gen else "")


def start_workflow_id(job: ImportJob) -> str:
    """The durable start of a run that could not start at once (`DbosSourceRuns.start_later`)."""
    return "start:" + workflow_id(job.user_id, job.source_id, job.gen)


def current_gen(pool: ConnectionPool, user_id: str, source_id: str) -> int:
    """The source's newest run generation (0 when it is unknown)."""
    with pool.connection() as conn:
        row = store.get_source(conn, user_id, source_id)
    return 0 if row is None else row.run_gen


def encode_item(name: str, payload: BaseModel) -> dict:
    return {"event": name, "type": type(payload).__name__, "data": payload.model_dump(mode="json")}


def decode_item(d: dict) -> Item:
    cls = _REGISTRY.get(d.get("type", ""))
    if cls is None:
        raise ValueError(f"unknown source stream item type {d.get('type')!r}")
    return d["event"], cls.model_validate(d["data"])


def settled(pool: ConnectionPool, user_id: str, source_id: str, *,
            cancelled: bool = False) -> Item:
    """The end item of a run whose stream has none, from the source's stored state. A
    `cancelled` run without a recorded end is being deleted (the delete route cancels before it
    soft-deletes), so it says deleted even if the row is not marked yet."""
    with pool.connection() as conn:
        row = store.get_source(conn, user_id, source_id)
        n = (len(store.sections(conn, user_id, source_id))
             if row is not None and row.deleted_at is None else 0)
    from evowiki.sources.importer import failure_detail
    if row is None:
        return "error", SourceFailed(detail=failure_detail(MSG_NOT_FOUND, "source_not_found", {}), code="source_not_found")
    if row.deleted_at is not None:
        return "error", SourceFailed(detail=failure_detail(MSG_DELETED, "source_deleted", {}), code="source_deleted")
    code = row.progress.get("error_code")
    code = code if isinstance(code, str) else None
    params = row.progress.get("error_params", {})
    if row.status == "failed":
        return "error", SourceFailed(detail=failure_detail(row.error or MSG_FAILED, code, params), code=code)
    end = row.progress.get("end")
    if end == "error":
        return "error", SourceFailed(detail=failure_detail(str(row.progress.get("detail") or MSG_FAILED), code, params), code=code)
    if cancelled and end != "done":
        return "error", SourceFailed(detail=failure_detail(MSG_DELETED, "source_deleted", {}), code="source_deleted")
    if end == "done":
        return "done", SourceDone(status=row.status, title=row.title, pages=row.pages, sections=n,
                                  unreadable_pages=list(row.unreadable_pages),
                                  note=row.progress.get("note"))
    return "error", SourceFailed(detail=failure_detail(MSG_INTERRUPTED, "source_interrupted", {}), code="source_interrupted")


def starting(pool: ConnectionPool, user_id: str, source_id: str) -> bool:
    """A live source whose newest run has no end yet (it may not have started yet)."""
    with pool.connection() as conn:
        row = store.get_source(conn, user_id, source_id)
    return (row is not None and row.deleted_at is None and "end" not in row.progress
            and row.status != "failed")


class SourceRuns(Protocol):
    def start(self, job: ImportJob) -> str:
        """The run's workflow id; a run with that id already started is not started again."""
        ...

    def follow(self, user_id: str, source_id: str) -> Iterator[Item]:
        """Replays the run's items from the first, then follows them to `done` / `error`."""
        ...

    def cancel(self, user_id: str, source_id: str) -> None:
        """Stops a run still in progress (the delete route calls it before `soft_delete`)."""
        ...

    def exists(self, user_id: str, source_id: str, gen: int) -> bool:
        """A run of that generation was started (in any state)."""
        ...

    def start_later(self, job: ImportJob) -> None:
        """`start` failed: hand the run to durable retries (`flows.source_start_workflow`),
        which record the failure only after the last try. Raises when that cannot be done."""
        ...


# ---- inline -----------------------------------------------------------------------------------

def spawn_inline(work: Callable[[], None]) -> None:
    work()


class _Log:
    def __init__(self) -> None:
        self.items: list[Item] = []
        self.closed = False
        self._cond = Condition()

    def emit(self, name: str, payload: BaseModel) -> None:
        with self._cond:
            if self.closed:
                return
            self.items.append((name, payload))
            if name in END_EVENTS:
                self.closed = True
            self._cond.notify_all()

    def close(self) -> None:
        with self._cond:
            self.closed = True
            self._cond.notify_all()

    def read(self) -> Iterator[Item]:
        i = 0
        while True:
            with self._cond:
                while i >= len(self.items) and not self.closed:
                    self._cond.wait()
                batch, closed = self.items[i:], self.closed
                i += len(batch)
            yield from batch
            if closed and i >= len(self.items):
                return


class InlineSourceRuns:
    """`importer.execute` with the given deps in a virtual workflow named by the run id. `spawn`
    runs the work (inline by default: the run has finished when `start` returns)."""

    def __init__(self, deps: ImportDeps,
                 spawn: Callable[[Callable[[], None]], None] = spawn_inline):
        self.deps = deps
        self._spawn = spawn
        self._logs: dict[str, _Log] = {}
        self._lock = Lock()
        self.started: list[str] = []          # ids of the runs this runner started (tests)
        self._cancelled: set[str] = set()

    def start(self, job: ImportJob) -> str:
        wid = workflow_id(job.user_id, job.source_id, job.gen)
        with self._lock:
            if wid in self._logs:
                return wid
            items = self._logs[wid] = _Log()
            self.started.append(wid)

        def work() -> None:
            try:
                with durable.virtual_workflow(wid):
                    execute(job, items.emit, self.deps)
            except Exception:       # execute fails closed itself; this is a bug in it
                log.exception("source run %s crashed", wid)
            finally:
                items.close()
        self._spawn(work)
        return wid

    def follow(self, user_id: str, source_id: str) -> Iterator[Item]:
        wid = workflow_id(user_id, source_id, current_gen(self.deps.pool, user_id, source_id))
        items = self._logs.get(wid)
        last = None
        if items is not None:
            for name, payload in items.read():
                last = name
                yield name, payload
                if name in END_EVENTS:
                    return
        if last not in END_EVENTS:
            yield settled(self.deps.pool, user_id, source_id, cancelled=wid in self._cancelled)

    def exists(self, user_id: str, source_id: str, gen: int) -> bool:
        return workflow_id(user_id, source_id, gen) in self._logs

    def start_later(self, job: ImportJob) -> None:
        raise RuntimeError("inline runs have no durable retries")

    def cancel(self, user_id: str, source_id: str) -> None:
        """Releases the followers; the work itself stops at its next step once the source is
        deleted (an inline run has no other handle)."""
        wid = workflow_id(user_id, source_id, current_gen(self.deps.pool, user_id, source_id))
        self._cancelled.add(wid)
        items = self._logs.get(wid)
        if items is not None:
            items.close()


# ---- DBOS -------------------------------------------------------------------------------------

def source_queue(name: str = SOURCE_QUEUE):
    """A queue imports go through: one run at a time, globally (across users and processes;
    imports are heavy: OCR, vision, embedding, the GPU). Chat attachments have their own
    (`ASK_QUEUE`): the chat waits on them, and a book's import takes many minutes. So has a material
    with no page images (`TEXT_QUEUE`: a web page behind a book it does not share anything with). The
    GPU stays one at a time (`evowiki.gpu`). Registered right after the DBOS launch (`register_queue`); a
    launch that did not register them (tests) gets them here, once."""
    from evowiki.agent import dbos_app
    return dbos_app.queue(name, global_concurrency=1)


def register_queue() -> None:
    """Call right after the one DBOS launch: a restart's still-queued imports need their queues to
    be dispatched again."""
    source_queue(SOURCE_QUEUE)
    source_queue(ASK_QUEUE)
    source_queue(TEXT_QUEUE)


def queued_item(job_status: str | None) -> Item | None:
    """The `progress` item a follower gets first while the run waits in the queue (else None)."""
    if job_status != "ENQUEUED":
        return None
    return "progress", SourceProgress(stage="parse", done=0, total=0, message=MSG_QUEUED)


class DbosSourceRuns:
    """The service's runs; the deps come from `sources.flows.install` (recovery has no caller)."""

    def __init__(self, pool: ConnectionPool):
        self.pool = pool

    def _queue(self, job: ImportJob) -> str:
        if job.mode == "ask":
            return ASK_QUEUE
        with self.pool.connection() as conn:
            row = store.get_source(conn, job.user_id, job.source_id)
        return SOURCE_QUEUE if row is None or row.kind in ("pdf", "image") else TEXT_QUEUE

    def start(self, job: ImportJob) -> str:
        from evowiki.agent import dbos_app
        from evowiki.sources.flows import source_workflow
        if not dbos_app.launched():     # fail closed: never import inline in the service
            raise RuntimeError("DBOS is not launched: source imports need the durable runtime")
        wid = workflow_id(job.user_id, job.source_id, job.gen)
        # a top-level workflow also when the caller runs inside a step (a durable assistant
        # turn's action executor); a replayed caller gets the same id: no rerun
        durable.start_root(source_workflow, wid, job.model_dump(mode="json"),
                           queue=source_queue(self._queue(job)))
        return wid

    def follow(self, user_id: str, source_id: str) -> Iterator[Item]:
        from dbos import DBOS
        from dbos import error as dbos_error

        from evowiki.sources.flows import STREAM_KEY
        give_up = time.monotonic() + START_WAIT_S
        while True:
            wid = workflow_id(user_id, source_id, current_gen(self.pool, user_id, source_id))
            try:
                waiting = queued_item(self._status(wid))
                if waiting is not None:    # a run in the queue has written nothing yet
                    yield waiting
                for raw in DBOS.read_stream(wid, STREAM_KEY, polling_interval_sec=0.1):
                    try:
                        name, payload = decode_item(raw)
                    except (ValueError, KeyError):   # an item this build cannot read
                        log.exception("source run %s: unreadable stream item", wid)
                        break                         # the end is told from the stored state
                    yield name, payload
                    if name in END_EVENTS:
                        return
            except dbos_error.DBOSNonExistentWorkflowError:
                # a route bumps the generation, then starts its run: wait for it a little
                if time.monotonic() < give_up and starting(self.pool, user_id, source_id):
                    time.sleep(0.1)
                    continue
            break
        yield settled(self.pool, user_id, source_id, cancelled=self._cancelled(wid))

    def exists(self, user_id: str, source_id: str, gen: int) -> bool:
        """Errors propagate: an unknown answer must not start a live run a second time."""
        from dbos import DBOS
        wid = workflow_id(user_id, source_id, gen)
        return (DBOS.get_workflow_status(wid) is not None
                or DBOS.get_workflow_status("start:" + wid) is not None)

    def start_later(self, job: ImportJob) -> None:
        """Starts `evowiki.source_start` for the run (id `start:<run id>`: one per run, a second
        call returns the first), outside any DBOS context like `start`."""
        from evowiki.agent import dbos_app
        from evowiki.sources.flows import source_start_workflow
        if not dbos_app.launched():
            raise RuntimeError("DBOS is not launched: no durable retries")
        durable.start_root(source_start_workflow, start_workflow_id(job),
                           job.model_dump(mode="json"))

    @staticmethod
    def _status(wid: str) -> str | None:
        """The workflow's DBOS status ("ENQUEUED", "PENDING", ...); None when unknown or unreadable
        (the follower then just reads the stream)."""
        from dbos import DBOS
        try:
            st = DBOS.get_workflow_status(wid)
        except Exception:
            log.warning("could not read the status of source run %s", wid, exc_info=True)
            return None
        return None if st is None else st.status

    @staticmethod
    def _cancelled(wid: str) -> bool:
        from dbos import DBOS
        try:
            st = DBOS.get_workflow_status(wid)
        except Exception:
            log.warning("could not read the status of source run %s", wid, exc_info=True)
            return False
        return st is not None and st.status == "CANCELLED"

    def cancel(self, user_id: str, source_id: str) -> None:
        """a deleted (or stopped) material stops every workflow working on it: its import
        run and its durable start, its supplement matches and its exam extractions (each a
        workflow of its own: cancelling the import alone left them running and spending)."""
        from dbos import DBOS
        gen = current_gen(self.pool, user_id, source_id)
        wid = workflow_id(user_id, source_id, gen)
        for one in (wid, "start:" + wid, f"source_match:{user_id}:{source_id}"):
            try:
                st = DBOS.get_workflow_status(one)
                if st is not None and st.status in LIVE_STATUSES:
                    DBOS.cancel_workflow(one)
            except Exception:      # the run still stops at its next step once the source is deleted
                log.warning("could not cancel source run %s", one, exc_info=True)
        match = f"source_match:{user_id}:{source_id}:"      # of one use, one new page, or a later try
        try:
            for st in DBOS.list_workflows(workflow_id_prefix=match, status=list(LIVE_STATUSES),
                                          load_input=False, load_output=False):
                DBOS.cancel_workflow(st.workflow_id)
        except Exception:
            log.warning("could not cancel the matches of %s/%s", user_id, source_id, exc_info=True)
        try:
            for st in _live_exam_runs(user_id, source_id, gen):
                DBOS.cancel_workflow(st.workflow_id)
        except Exception:
            log.warning("could not cancel the exam runs of %s/%s", user_id, source_id,
                        exc_info=True)


LIVE_STATUSES = ("PENDING", "ENQUEUED")


def run_state(user_id: str, source_id: str, gen: int, *,
              runs: SourceRuns | None = None) -> RunState:
    """Actual state of generation `gen`:
    - "active": workflow or durable start retry is PENDING / ENQUEUED (or inline log still open)
    - "terminated": workflow existed and is no longer live (CANCELLED / ERROR / SUCCESS / ...)
    - "missing": neither the workflow nor its durable start exists yet
    - "unknown": transient status query failure (must NOT be treated as terminated or missing)."""
    from evowiki.agent import dbos_app

    wid = workflow_id(user_id, source_id, gen)
    if dbos_app.launched():
        statuses: list[str | None] = []
        for one in (wid, "start:" + wid):
            try:
                statuses.append(dbos_app.workflow_status(one))
            except Exception:
                log.warning("could not query workflow status for %s", one, exc_info=True)
                return "unknown"
        if any(st in LIVE_STATUSES for st in statuses):
            return "active"
        if any(st is not None for st in statuses):
            return "terminated"
        return "missing"
    if runs is None:
        return "unknown"
    if isinstance(runs, InlineSourceRuns):
        item_log = runs._logs.get(wid)
        if item_log is None:
            return "missing"
        return "terminated" if item_log.closed else "active"
    state_fn = getattr(runs, "state", None)
    if callable(state_fn):
        try:
            return state_fn(user_id, source_id, gen)
        except Exception:
            log.warning("could not query source runner state for %s", wid, exc_info=True)
            return "unknown"
    exists_fn = getattr(runs, "exists", None)
    if callable(exists_fn):
        try:
            return "active" if exists_fn(user_id, source_id, gen) else "missing"
        except Exception:
            log.warning("could not query source runner existence for %s", wid, exc_info=True)
            return "unknown"
    return "unknown"


def _exam_base(user_id: str, source_id: str, gen: int) -> str:
    return f"source_exam:{user_id}:{source_id}:{gen}"      # = source_exam_flow.workflow_id


def _live_exam_runs(user_id: str, source_id: str, gen: int) -> list:
    """The exam extractions of the import run `gen` still queued or running (the import's own and
    each exam use's, `<base>:<use id>`)."""
    from dbos import DBOS
    base = _exam_base(user_id, source_id, gen)
    return [st for st in DBOS.list_workflows(workflow_id_prefix=base, status=list(LIVE_STATUSES),
                                             load_input=False, load_output=False)
            if st.workflow_id == base or st.workflow_id.startswith(base + ":")]


def sweep_orphan_states(pool: ConnectionPool, *, exam_failed: str) -> int:
    """#60/#61/#62, at startup (after `dbos_app.sweep_foreign` and `start_unstarted`): settle
    materials whose workflow is confirmed terminated while their stored run has no `end`:
    - `reading`: marked `failed` (MSG_INTERRUPTED) so the user can retry.
    - `ready`/`partial` without `progress.end` (e.g. text-first layout interrupted): keeps status
      `ready`/`partial` so existing text remains readable, records `end: error` so retry is
      available without deleting the original.
    Never settles rows whose workflow is `active`, `missing` (unsubmitted — owned by
    `start_unstarted`), or `unknown` (transient status query error). Returns how many were
    settled; never raises."""
    from evowiki.store.locks import user_writer

    try:
        with pool.connection() as conn:
            rows = conn.execute(
                "select user_id, source_id from source where deleted_at is null and "
                "(status = 'reading' "
                "or (status in ('ready', 'partial') and not (progress ? 'end')) "
                "or progress->'exam'->>'state' = 'extracting')").fetchall()
    except Exception:
        log.exception("could not read the materials to sweep")
        return 0
    settled = 0
    for r in rows:
        user_id, source_id = (r["user_id"], r["source_id"]) if isinstance(r, dict) else r
        try:
            with user_writer(pool, user_id) as tx:
                row = store.get_source(tx.conn, user_id, source_id)
                if row is None or row.deleted_at is not None:
                    continue
                progress = dict(row.progress) if isinstance(row.progress, dict) else {}
                changed = False
                if row.status == "reading" or (row.status in ("ready", "partial")
                                               and "end" not in progress):
                    state = run_state(user_id, source_id, row.run_gen)
                    if state == "terminated":
                        if row.status == "reading":
                            store.set_status(tx.conn, user_id, source_id, status="failed",
                                             error=MSG_INTERRUPTED)
                            progress |= {"end": "error", "detail": MSG_INTERRUPTED,
                                         "error_code": "source_interrupted"}
                        else:
                            detail = MSG_LAYOUT_INTERRUPTED if row.text_first else MSG_INTERRUPTED
                            progress |= {"end": "error", "detail": detail,
                                         "error_code": "source_interrupted"}
                        changed = True
                exam = progress.get("exam")
                if isinstance(exam, dict) and exam.get("state") == "extracting":
                    try:
                        live_exams = _live_exam_runs(user_id, source_id, row.run_gen)
                    except Exception:
                        log.warning("could not check exam runs of %s/%s", user_id, source_id,
                                    exc_info=True)
                    else:
                        if not live_exams:
                            progress["exam"] = {"state": "failed", "detail": exam_failed}
                            changed = True
                if changed:
                    store.set_progress(tx.conn, user_id, source_id, progress)
                    settled += 1
        except Exception:
            log.exception("could not sweep material %s/%s", user_id, source_id)
    if settled:
        log.info("settled %d material(s) left reading / extracting by a run that is gone", settled)
    return settled


class NoSourceRuns:
    """`Services.sources` until a runner is set: every use fails closed."""

    def start(self, job: ImportJob) -> str:
        raise RuntimeError("no source runner configured: set Services.sources")

    def follow(self, user_id: str, source_id: str) -> Iterator[Item]:
        raise RuntimeError("no source runner configured: set Services.sources")

    def cancel(self, user_id: str, source_id: str) -> None:
        raise RuntimeError("no source runner configured: set Services.sources")

    def exists(self, user_id: str, source_id: str, gen: int) -> bool:
        raise RuntimeError("no source runner configured: set Services.sources")

    def start_later(self, job: ImportJob) -> None:
        raise RuntimeError("no source runner configured: set Services.sources")
