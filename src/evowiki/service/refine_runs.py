"""Starting a rewrite (refine) by the page writer: the job row, then the page workflow run. Used by
POST /wiki/pages/{id}/refine, the RSI stale-page rewrite and the scoped write of a page's patched
sections (service.rsi_runs)."""

import logging
from datetime import datetime
from typing import Literal

from evowiki.deep.contracts import RefineJob, RefineScope, RefineTrigger
from evowiki.service.deps import Services, page_deps
from evowiki.store import pinned
from evowiki.store.locks import xact_lock
from evowiki.wikiapp.page_run_store import PageRunRow, page_run_lock_key
from evowiki.wikiapp.page_runs import CancelOutcome, DbosPageRuns, PageJob, RefineArgs
from evowiki.wikiapp.refine_service import DONE, DeepService, JobRunning
from evowiki.wikiapp.repo import WikiConflict

log = logging.getLogger("evowiki.service.refine")

RefineRunKind = Literal["refine", "rsi_rewrite", "reorder_rewrite", "harness_rewrite",
                        "patch_rewrite"]


def start_refine(deep: DeepService, uid: str, page_id: str, trigger: RefineTrigger) -> RefineJob:
    """409 (WikiConflict) when one is already running or the page is not organized yet."""
    try:
        return deep.start(uid, page_id, trigger)
    except JobRunning as exc:
        raise WikiConflict(str(exc)) from exc
    except ValueError as exc:
        raise WikiConflict(str(exc)) from exc


def _fail_job_after_start_error(svc: Services, uid: str, job: RefineJob, exc: BaseException) -> None:
    if svc.deep is None:
        return
    try:
        svc.deep.jobs.save(uid, job.model_copy(update={
            "stage": "failed", "failure": "internal", "finished_at": svc.clock(),
            "failure_detail": f"run not started: {type(exc).__name__}: {exc}"[:500]}))
    except Exception:
        log.exception("refine %s: could not mark the job failed", job.job_id)


def start_refine_run(svc: Services, uid: str, page_id: str, job: RefineJob, *,
                     kind: RefineRunKind,
                     spec_version: int | None = None, scope: RefineScope | None = None) -> str:
    """Starts the page workflow that runs the queued `job` (never attaches: one refine per page is
    held by the job store). `scope`: what to write (None: the whole page). Returns the run id."""
    try:
        run_id, _ = svc.runs.start(
            PageJob(kind=kind, user_id=uid, page_id=page_id, now=svc.clock(), origin="background",
                    refine=RefineArgs(job=job.model_dump(mode="json"), spec_version=spec_version,
                                      scope=scope.model_dump(mode="json") if scope else None)),
            page_deps(svc), attach=False)
    except Exception as exc:
        # the job was saved `queued` before the run: end it here, or it blocks refines of the page
        # until the running window passes
        log.exception("refine %s of %s/%s: the run did not start", job.job_id, uid, page_id)
        _fail_job_after_start_error(svc, uid, job, exc)
        raise
    return run_id


def start_refine_and_run(svc: Services, deep: DeepService, uid: str, page_id: str,
                         trigger: RefineTrigger, *, kind: RefineRunKind,
                         spec_version: int | None = None,
                         scope: RefineScope | None = None) -> RefineJob:
    """Atomically acquires refine write eligibility (`refine_job` + `page_run` in one transaction
    when running on DBOS/Postgres) and dispatches the page workflow after commit."""
    reconcile_page_runs(svc, uid, page_id)
    if isinstance(svc.runs, DbosPageRuns) and getattr(svc, "pool", None) is not None:
        opened_run_id: str | None = None
        job: RefineJob | None = None
        try:
            with pinned.transaction(svc.pool) as conn:
                xact_lock(conn, page_run_lock_key(uid, page_id))
                job = start_refine(deep, uid, page_id, trigger)
                opened_run_id = start_refine_run(
                    svc, uid, page_id, job, kind=kind, spec_version=spec_version, scope=scope)
        except Exception as exc:
            # If the transaction rolled back, neither row exists; if post-commit DBOS enqueue failed,
            # close both the opened page_run and the queued refine_job so retries are never blocked.
            if opened_run_id is not None:
                try:
                    svc.runs.store.finish(opened_run_id, "failed", svc.clock(), failure="internal")
                except Exception:
                    log.exception("refine %s: could not mark page_run %s failed",
                                  job.job_id if job else "", opened_run_id)
            if job is not None:
                _fail_job_after_start_error(svc, uid, job, exc)
            raise
        assert job is not None
        return job
    job = start_refine(deep, uid, page_id, trigger)
    start_refine_run(svc, uid, page_id, job, kind=kind, spec_version=spec_version, scope=scope)
    return job


def settle_refine_job(svc: Services, row: PageRunRow, *,
                      stage: Literal["failed", "cancelled"], failure: str, detail: str,
                      at: datetime | None = None) -> None:
    """Settles the refine job carried by `row` (if any and not already terminal)."""
    args = row.job.get("refine") if isinstance(row.job, dict) else None
    if svc.deep is None or not args:
        return
    job = RefineJob.model_validate(args["job"])
    cur = svc.deep.jobs.get(row.user_id, job.job_id)
    if cur is None or cur.stage in DONE:
        return
    svc.deep.jobs.save(row.user_id, cur.model_copy(update={
        "stage": stage, "failure": failure, "finished_at": at or svc.clock(),
        "failure_detail": detail}))


def fail_swept_job(svc: Services, row: PageRunRow) -> None:
    """A refine run the startup sweep or grace recheck closed: settle its refine job too so it
    never holds the page's refines for 30 minutes."""
    if row.discarded_at is not None:
        settle_refine_job(svc, row, stage="cancelled", failure="cancelled", detail="run cancelled")
        return
    settle_refine_job(svc, row, stage="failed", failure="internal",
                      detail="run ended without finishing")


def cancel_page_run(svc: Services, row: PageRunRow, at: datetime) -> CancelOutcome:
    """Cancels `row` and, once termination is confirmed, settles any attached refine job."""
    canceller = getattr(svc.runs, "cancel_run", None)
    if callable(canceller):
        outcome: CancelOutcome = canceller(row.run_id, at)
    else:
        outcome = "cancelled" if svc.runs.discard(row.run_id, at) else "none"
    if outcome == "cancelled":
        settle_refine_job(svc, row, stage="cancelled", failure="cancelled",
                          detail="run cancelled", at=at)
    return outcome


def reconcile_page_runs(svc: Services, uid: str, page_id: str) -> int:
    """Opportunistically closes confirmed-unfinishable `writing` rows of this page."""
    reconcile = getattr(svc.runs, "reconcile_page", None)
    if not callable(reconcile):
        return 0
    return reconcile(uid, page_id, on_closed=lambda r: fail_swept_job(svc, r))
