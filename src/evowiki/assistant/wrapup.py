"""Background memory consolidation of finished conversations (`memory.autodream`).

A new session, and a sweep every minute, ask whether a user has enough new conversations; the pass
itself is a workflow on a queue partitioned by user. A pass that finds a forget request open gives
way to it and starts its retry.
"""

import logging
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Literal

from dbos import DBOS

from evowiki.agent import durable
from evowiki.conversation.session import SessionInfo
from evowiki.memory.autodream import (
    AutoDreamOutcome,
    count_new_effective_sessions,
    run_autodream,
    should_run_autodream,
)
from evowiki.memory.forget import wrapup_workflow_prefix
from evowiki.memory.migration import is_user_migrated
from evowiki.store.db import fetch_all

log = logging.getLogger(__name__)

QUEUE = "assistant-wrapup"


def _migrated(files: Any, user_id: str) -> bool:
    """His earlier profile is in the memory files (`migration.migrate_existing_users`)."""
    pool = getattr(files, "_pool", None)
    return pool is None or is_user_migrated(pool, user_id)


def _user_language(deps: Any, user_id: str, explicit: str | None) -> Literal["zh", "en"]:
    if explicit in ("zh", "en"):
        return explicit  # type: ignore[return-value]
    data = getattr(deps, "data", None)
    lang_fn = getattr(data, "language", None)
    if callable(lang_fn):
        try:
            lang = lang_fn(user_id)
            if lang == "en":
                return "en"
        except LookupError:
            pass
    return "zh"


def _ready(deps: Any, user_id: str) -> bool:
    """Whether a pass is due (`should_run_autodream`); no model call."""
    mem = deps.memory
    if (mem is None or mem.files is None or not _migrated(mem.files, user_id)
            or not mem.background_allowed(user_id)):
        return False
    st = mem.files.get_autodream_state(user_id)
    new = count_new_effective_sessions(
        user_id=user_id, sessions=mem.sessions, memory_store=mem.store,
        since=st.watermark_at, since_session_id=st.watermark_session_id or None)
    return should_run_autodream(st, now=deps.clock(), new_effective_sessions=len(new))[0]


def maybe_run_autodream(deps: Any, user_id: str, *, manual: bool = False,
                        language: str | None = None) -> AutoDreamOutcome | None:
    """One pass for the user, `manual` whatever the trigger says; None: no memory files, or his
    earlier profile is not in them yet."""
    mem = deps.memory
    if mem is None or mem.files is None or not (manual or _migrated(mem.files, user_id)):
        return None
    return run_autodream(
        user_id=user_id, gateway=deps.gateway, sessions=mem.sessions, memory_store=mem.store,
        files_store=mem.files, clock=deps.clock, manual=manual,
        language=_user_language(deps, user_id, language),
        background_allowed=mem.background_allowed,
        on_forget_paused=(lambda uid: _resume_forget(deps, uid)) if _forget_retry is not None else None)


def _resume_forget(deps: Any, user_id: str) -> None:
    if _queue is None:
        if _forget_retry is not None:
            _forget_retry(user_id)
        return
    _enqueue(forget_retry_workflow,
             f"wrapup_forget:autodream:{user_id}:{int(deps.clock().timestamp())}", user_id, user_id)


# ---- DBOS ------------------------------------------------------------------------------------

_queue: Any = None
_deps: Callable[[], Any] | None = None           # the turn's plain deps (recovery has no caller)
_forget_retry: Callable[[str], None] | None = None


def _shutdown_compactor(deps_getter: Callable[[], Any] | None, *, skip: Any = None) -> None:
    if deps_getter is None:
        return
    try:
        compactor = getattr(deps_getter(), "async_compactor", None)
    except Exception:  # noqa: BLE001 - best-effort cleanup during install/uninstall
        return
    if compactor is not None and compactor is not skip:
        try:
            compactor.shutdown(wait=False)
        except Exception:
            log.warning("shutting down async compactor failed", exc_info=True)


def install(deps: Callable[[], Any], forget_retry: Callable[[str], None] | None = None) -> None:
    global _deps, _forget_retry
    prev = _deps
    new_compactor = None
    try:
        new_compactor = getattr(deps(), "async_compactor", None)
    except Exception:  # noqa: BLE001 - best-effort inspection during install
        new_compactor = None
    _deps, _forget_retry = deps, forget_retry
    if prev is not None and prev is not deps:
        _shutdown_compactor(prev, skip=new_compactor)


def register() -> None:
    """After the DBOS launch: the queue (a restart's queued runs are dispatched again)."""
    global _queue
    _queue = DBOS.register_queue(QUEUE, partition_concurrency=1)
    DBOS.apply_schedules([{'schedule_name': 'memory:pending', 'workflow_fn': sweep_workflow,
                          'schedule': '* * * * *', 'context': None, 'automatic_backfill': False}])
    _sweep()


def uninstall() -> None:
    global _queue, _deps, _forget_retry
    prev = _deps
    _queue, _deps, _forget_retry = None, None, None
    _shutdown_compactor(prev)


def _installed() -> Any:
    if _deps is None:
        raise RuntimeError("wrapup.install was not called: no deps for the wrap-up")
    return _deps()


def _enqueue(fn: Any, wid: str, user_id: str, *args: Any, delay: float | None = None) -> None:
    if _queue is None:
        raise RuntimeError("the assistant-wrapup queue is not registered")
    # may run inside a turn's step: a workflow cannot be started from there, and these are roots
    durable.start_root(fn, wid, *args, queue=_queue, partition=user_id, delay=delay)


@DBOS.workflow(name="evowiki.assistant.wrapup_forget")
def forget_retry_workflow(user_id: str) -> None:
    if _forget_retry is not None:
        durable.step("wrapup.forget_run", lambda: _forget_retry(user_id))


@DBOS.workflow(name="evowiki.assistant.autodream")
def autodream_workflow(user_id: str, manual: bool = False) -> str:
    deps = _installed()

    def run() -> str:
        out = maybe_run_autodream(deps, user_id, manual=manual)
        return out.status if out is not None else "skipped_disabled"

    status = str(durable.step("wrapup.autodream", run))
    # a delete that gave up waiting for this run goes on now (a workflow of its own: this one is
    # still active until it returns, and it would wait for itself)
    if durable.step("wrapup.autodream_forget_open",
                    lambda: bool(deps.memory is not None and deps.memory.store.hidden(user_id).paused)):
        durable.step("wrapup.autodream_forget_retry", lambda: _resume_forget(deps, user_id))
    return status


def _ask(deps: Any, user_id: str) -> None:
    """Enqueue a pass when one is due; at most one per watermark and hour."""
    if _ready(deps, user_id):
        seq = deps.memory.files.get_autodream_state(user_id).watermark_seq
        hour = int(deps.clock().timestamp() // 3600)
        _enqueue(autodream_workflow, f"{wrapup_workflow_prefix(user_id)}autodream:{seq}:{hour}",
                 user_id, user_id)


@dataclass
class DbosWrapups:
    """`deps`: the plain (not durable) turn deps; what is read here stays out of the turn's
    records, so a session's words never land in the workflow of another session."""

    deps: Callable[[], Any]

    def opened(self, info: SessionInfo) -> None:
        """A new session of his; never fails the turn: the sweep asks again."""
        def ask() -> None:
            try:
                _ask(self.deps(), info.user_id)
            except Exception:
                log.exception("could not ask for the consolidation of %s", info.user_id)
        durable.step("assistant.wrapup.opened", ask)


@DBOS.workflow(name="evowiki.assistant.memory_sweep")
def sweep_workflow(scheduled_at: Any, context: Any = None) -> None:
    durable.step('memory.sweep', _sweep)


def _sweep() -> None:
    if _deps is None:
        return
    deps = _installed()
    pool = getattr(getattr(deps.memory, "files", None), "_pool", None)
    if pool is None:
        return
    with pool.connection() as conn:
        users = fetch_all(conn, "select distinct user_id from memory_migration where status = 'completed'")
    for row in users:
        try:
            _ask(deps, row["user_id"])
        except Exception:
            log.warning("autodream sweep check failed for %s", row["user_id"], exc_info=True)
