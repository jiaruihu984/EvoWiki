"""Durable runtime lifecycle and background scheduling."""

import logging
from collections.abc import Callable, Sequence
from typing import TYPE_CHECKING, Any

from evowiki.agent import dbos_app
from evowiki.assistant.service import AssistantService
from evowiki.service.wiring.store_wiring import (
    Services,
)
from evowiki.sources.importer import ImportDeps
from evowiki.wikiapp.source_exam_flow import ExamDeps

if TYPE_CHECKING:
    from evowiki.wikiapp.group_naming import NamingDeps
    from evowiki.wikiapp.page_flows import PageDeps
    from evowiki.wikiapp.source_match_flow import MatchDeps

log = logging.getLogger("evowiki.service")


class DurableRuntime:
    """The one DBOS launch point of the service. `start(deps)`: `page_flows.install(deps)`, then
    `dbos_app.launch` (install first: recovery runs at launch and needs the deps), then the sweep, then each
    `after_launch` hook in order (queues / schedules of other subsystems need a launched DBOS;
    workflows are registered by decorator at import). A hook that raises fails startup: every
    `on_failed_start` step runs (newest first), then DBOS is stopped, then the error re-raised. `stop()`
    shuts DBOS down. See FINDINGS.md for the call order and the workflow-id prefixes."""

    def __init__(self, database_url: str, executor_id: str, app_version: str = dbos_app.APP_VERSION,
                 queues: Sequence[str] | None = None, schedules: bool = False):
        self.database_url = database_url
        self.executor_id = executor_id
        self.app_version = app_version
        self.queues = queues            # None: dequeue every stored queue (`dbos_app.launch`)
        # Helpers default to no stored schedules. The service enables recovery schedules for
        # memory and corrections even with the Bot off; its queue admission is separate.
        self.running = False
        self.schedules = schedules
        self.after_launch: list[Callable[[], None]] = []
        # undo steps of a failed start, run newest first BEFORE DBOS is shut down (an install made
        # outside `start`, e.g. the Bot's runtime, is undone here); each one must not raise
        self.on_failed_start: list[Callable[[], None]] = []
        # the source-import deps (`sources.flows.install`, before launch: recovery needs them);
        # None: imports recovered at launch fail closed (`flows.installed` raises)
        self.sources: ImportDeps | None = None
        # optional runner (or zero-arg getter) used by `start_unstarted` at startup; defaults to
        # `DbosSourceRuns(self.sources.pool)`
        self.source_runs: Any = None
        # the supplement-match deps (`wikiapp.source_match_flow.install`, before launch);
        # None: matches recovered at launch fail closed (`source_match_flow.installed` raises)
        self.matches: MatchDeps | None = None
        # the exam-extraction deps (`wikiapp.source_exam_flow.install`, before launch);
        # None: extractions recovered at launch fail closed (`source_exam_flow.installed` raises)
        self.exams: ExamDeps | None = None
        # the graph-group naming deps (`wikiapp.group_naming.install`, before launch, like
        # `sources`); None: no naming queue and no graph listener (graph changes name nothing)
        self.groups: NamingDeps | None = None
        # a delete a background wrap-up held up runs again when that wrap-up ends (user id)
        self.forget_retry: Callable[[str], None] | None = None
        self.rsi_services: Services | None = None
        self._sweep_owner: Any = None

    def start(self, deps: "PageDeps", *, sweep: Callable[[], object] | None = None,
              assistant: "AssistantService | None" = None) -> None:
        """`sweep` (the runner's) runs right after launch, before the hooks: it closes page-run
        rows whose workflow can never finish. `assistant` (when its turns run on DBOS) is installed
        with the page deps, before launch: recovery of a pending turn runs over its deps."""
        from evowiki.assistant import turn_runs, wrapup  # register the turn / wrap-up workflows
        from evowiki.bot import durable as bot_durable
        from evowiki.bot import practice, section_visual  # noqa: F401 - registers draft workflows
        from evowiki.service import retention_job  # noqa: F401 - registers the retention workflow
        from evowiki.sources import flows as source_flows  # registers the import workflow
        from evowiki.wikiapp import (  # register page, naming, exam and supplement workflows
            group_naming,
            page_flows,
            source_exam_flow,
            source_match_flow,
        )
        try:
            if self.rsi_services is not None:
                from evowiki.service import rsi_feedback
                rsi_feedback.install(self.rsi_services)
            page_flows.install(deps)
            if self.sources is not None:
                source_flows.install(self.sources)
            if self.matches is not None:
                source_match_flow.install(self.matches)
            if self.exams is not None:
                source_exam_flow.install(self.exams)
            if self.groups is not None:
                group_naming.install(self.groups)
            if assistant is not None:
                turn_runs.install(assistant)
                wrapup.install(lambda: assistant.turn_deps, self.forget_retry)
            dbos_app.launch(self.database_url, app_version=self.app_version,
                            executor_id=self.executor_id, queues=self.queues,
                            schedules=self.schedules)
            self.running = True
            if sweep is not None:
                self._sweep_owner = getattr(getattr(sweep, "func", sweep), "__self__", None)
                sweep()
            if assistant is not None:
                turn_runs.sweep_foreign_turns()
            if bot_durable.installed():
                bot_durable.sweep_foreign_bot()
            # everything else an upgrade left behind (page runs, imports, wrap-ups, group naming,
            # RSI feedback): it would hold its queue's slot for good
            dbos_app.sweep_foreign()
            # start unsubmitted runs BEFORE sweeping confirmed-terminated orphans so
            # newly inserted `reading` rows are started at most once rather than prematurely failed.
            if self.sources is not None:
                from evowiki.sources.runs import (
                    DbosSourceRuns,
                    sweep_orphan_states,
                )
                from evowiki.sources.runs import (
                    register_queue as register_source_queue,
                )
                from evowiki.sources.uses import start_unstarted

                register_source_queue()
                runner = (self.source_runs() if callable(self.source_runs)
                          else self.source_runs or DbosSourceRuns(self.sources.pool))
                try:
                    start_unstarted(self.sources.pool, runner)
                except Exception:
                    log.exception("starting unstarted import runs at start-up failed")
                sweep_orphan_states(self.sources.pool,
                                    exam_failed=source_exam_flow.DETAIL_FAILED)
                if self.exams is not None:
                    try:
                        source_exam_flow.start_pending_exams(self.sources.pool)
                    except Exception:
                        log.exception("starting pending exam extractions at start-up failed")
                if self.matches is not None:
                    try:
                        source_match_flow.start_pending_matches(self.sources.pool)
                    except Exception:
                        log.exception("starting pending supplement matches at start-up failed")
            if self.rsi_services is not None:
                from evowiki.forge.api import sweep_stale_candidates
                from evowiki.store.harness_rsi import sweep_interrupted_rounds
                now = self.rsi_services.clock()
                sweep_stale_candidates(self.rsi_services.pool, now=now)
                sweep_interrupted_rounds(self.rsi_services.pool, now=now)
            if assistant is not None:
                wrapup.register()
            if self.groups is not None:
                group_naming.register()
            if self.rsi_services is not None:
                rsi_feedback.register()
            for hook in self.after_launch:
                hook()
            if self.schedules:
                try:
                    dbos_app.drop_unknown_schedules()
                except Exception:      # tidying only: the service runs without it
                    log.exception("dropping schedules without a workflow at start-up failed")
        except BaseException:      # fail closed: a failed startup leaves nothing launched / installed
            for undo in reversed(self.on_failed_start):
                try:
                    undo()
                except Exception:  # keep the cause; the other undo steps still run
                    log.warning("an undo step after a failed durable start failed", exc_info=True)
            try:
                self.stop()
            except Exception:      # (launch may have failed before DBOS existed) keep the cause
                log.warning("cleanup after a failed durable start failed", exc_info=True)
            raise

    def stop(self) -> None:
        self.running = False
        owner, self._sweep_owner = self._sweep_owner, None
        stop_recheck = getattr(owner, "stop_recheck", None)
        if callable(stop_recheck):
            stop_recheck()
        from evowiki.assistant import turn_runs, wrapup
        from evowiki.sources import flows as source_flows
        from evowiki.wikiapp import group_naming, page_flows, source_exam_flow, source_match_flow
        try:
            if self.rsi_services is not None:
                from evowiki.service import rsi_feedback
                rsi_feedback.uninstall()
            group_naming.uninstall()    # no graph change enqueues on a DBOS that is going away
            wrapup.uninstall()
            dbos_app.shutdown()
        finally:
            try:
                page_flows.uninstall()
            finally:
                try:
                    turn_runs.uninstall()
                finally:
                    try:
                        source_flows.uninstall()
                    finally:
                        try:
                            source_match_flow.uninstall()
                        finally:
                            try:
                                source_exam_flow.uninstall()
                            finally:
                                self._close_readers()

    def _close_readers(self) -> None:
        """Stops the import's page readers that hold a process (the LayoutWorker, which serves
        as both the local reader and the layout parser, is closed once)."""
        if self.sources is None:
            return
        readers: list[Any] = []
        for reader in (self.sources.local, self.sources.claude,
                       getattr(self.sources, "layout", None)):
            if reader is not None and not any(reader is r for r in readers):
                readers.append(reader)
        for reader in readers:
            close = getattr(reader, "close", None)
            if callable(close):
                try:
                    close()
                except Exception:   # shutdown goes on; the worker dies with the process
                    log.warning("closing the %s page reader failed",
                                getattr(reader, "name", type(reader).__name__), exc_info=True)


def _writer_off_peak(svc: "Services", uid: str | None = None) -> bool:
    """The page writer (the deep tier's generator) is billed less off-peak: its model has an
    `off_peak_factor` in the price table (DeepSeek). Then idle writes beyond each path's next page
    wait for the window; a Claude writer never waits."""
    llm = svc.deep.llm if svc.page_writing is None and svc.deep is not None else None
    if llm is None:
        return False
    ref = llm.writer_config(uid).generator if uid else llm.config.generator
    price = llm.prices.price(ref.provider, ref.model)
    return price is not None and price.off_peak_factor is not None
