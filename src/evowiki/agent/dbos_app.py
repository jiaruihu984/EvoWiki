"""DBOS for EvoWiki: system tables in schema `dbos` of the EvoWiki database,
an explicit application version (never DBOS's default source hash, so an edit does not orphan
pending workflows), JSON serialization (never pickle: renamed classes must not break replay).
One process launches DBOS; `shutdown` is for tests and orderly exits.

Confirmed against dbos 3.2.0: DBOSConfig has no `serialization_type` key; JSON is chosen with
`serializer=DBOSPortableJSONSerializer()` (name "portable_json"). `system_database_url` may stay
`postgresql://` (DBOS switches the driver to psycopg itself). Schedule backfill is per schedule
(`automatic_backfill`, default False), not a config switch."""

import logging
from collections.abc import Sequence
from typing import Any

# dbos and SQLAlchemy are imported where they are used: `agent.durable` imports this module, and
# the agent loop also runs in offline tools that never launch DBOS
from psycopg.conninfo import conninfo_to_dict

log = logging.getLogger(__name__)

SYSTEM_SCHEMA = "dbos"
# Bump only when a workflow's step structure changes: a run started by another version is not resumed.
APP_VERSION = "b3-13"
_CONNINFO_KEYS = {"user", "password", "host", "port", "dbname"}


def _database_url(database_url: str) -> str:
    """DBOS wants a URL; EvoWiki callers (and the test fixtures) may hold a libpq key=value
    conninfo string instead, e.g. `user=postgres dbname=x host=h port=1`."""
    if "://" in database_url:
        return database_url
    from sqlalchemy.engine import URL
    c = conninfo_to_dict(database_url)
    extra = sorted(set(c) - _CONNINFO_KEYS)
    if extra:
        raise ValueError(f"unsupported conninfo keys for the DBOS system database: {extra} "
                         "(use a postgresql:// URL to pass them)")
    return URL.create(
        "postgresql", username=c.get("user"), password=c.get("password"), host=c.get("host"),
        port=int(c["port"]) if c.get("port") else None, database=c.get("dbname"),
    ).render_as_string(hide_password=False)


def dbos_config(database_url: str, *, app_version: str, executor_id: str = "local",
                name: str = "evowiki") -> dict[str, Any]:
    if not app_version:
        raise ValueError("app_version must be set explicitly")
    from dbos import DBOSPortableJSONSerializer
    return {
        "name": name,
        "system_database_url": _database_url(database_url),
        "dbos_system_schema": SYSTEM_SCHEMA,
        "application_version": app_version,
        "executor_id": executor_id,
        "serializer": DBOSPortableJSONSerializer(),
    }


class ExecutorInUse(RuntimeError):
    """Another live process already runs this DBOS executor id on this database."""


_executor_lock: Any = None          # the connection holding this process's executor lock


def _claim_executor(database_url: str, executor_id: str) -> None:
    """Holds a session-level advisory lock named by the executor id for the life of the process (it
    goes with the process, however it ends). DBOS recovers at launch every unfinished workflow of
    its executor id, so a second process with the same id would rerun what the first is still
    running (a second LLM call per step, a second write of the same page). Another id (a test rig,
    a live script) is another lock."""
    import psycopg
    global _executor_lock
    conn = psycopg.connect(_database_url(database_url), autocommit=True)
    got = conn.execute("select pg_try_advisory_lock(hashtextextended(%s, 0))",
                       (f"evowiki.dbos.executor:{executor_id}",)).fetchone()
    if not got or not got[0]:
        conn.close()
        raise ExecutorInUse(
            f"另一个进程已经在用 DBOS executor「{executor_id}」（同一个数据库）；"
            "再启动会把它正在跑的工作流重跑一遍。先停掉那个进程，或用 EVOWIKI_DBOS_EXECUTOR 换一个名字")
    _executor_lock = conn


def _release_executor() -> None:
    global _executor_lock
    conn, _executor_lock = _executor_lock, None
    if conn is not None:
        conn.close()


def launch(database_url: str, *, app_version: str, executor_id: str = "local",
           queues: Sequence[str] | None = None, schedules: bool = False) -> None:
    _claim_executor(database_url, executor_id)
    try:
        _launch(database_url, app_version=app_version, executor_id=executor_id, queues=queues,
                schedules=schedules)
    except BaseException:
        _release_executor()
        raise


def _launch(database_url: str, *, app_version: str, executor_id: str,
            queues: Sequence[str] | None, schedules: bool) -> None:
    """`queues`: dequeue only these queues (DBOS's own internal queue is always dequeued); None =
    every queue stored in the system database, also the ones another process registered.
    `schedules`: False (default: scripts, replay, tests) = this process fires no stored schedule;
    only the service passes True. DBOS otherwise runs every stored
    schedule of the application in EVERY process; a script or a Bot-off service that does not
    register the schedule's workflow would leave PENDING records ("... is not a registered
    workflow function"). DBOS 3.2 has no switch for it, so its scheduler thread is replaced by one
    that only waits for the stop event."""
    from dbos import DBOS
    DBOS(config=dbos_config(database_url, app_version=app_version, executor_id=executor_id))
    if queues is not None:
        DBOS.listen_queues(list(queues))
    if schedules:
        DBOS.launch()
        # Schedules enqueue under the newest version in the database, queues only serve their own: a script that
        # once launched under another name would leave every tick waiting for a process that never comes.
        DBOS.set_latest_application_version(app_version)
        return
    import dbos._dbos as dbos_module
    real = dbos_module.dynamic_scheduler_loop
    dbos_module.dynamic_scheduler_loop = lambda stop_event, _interval: stop_event.wait()
    try:
        DBOS.launch()                     # the thread is created inside launch
    finally:
        dbos_module.dynamic_scheduler_loop = real


def shutdown() -> None:
    from dbos import DBOS
    try:
        DBOS.destroy(destroy_registry=False)
    finally:
        _release_executor()


# ---- DBOS internals -----------------------------------------------------------------------------
# What DBOS 3 has no public API for is read here and nowhere else (an upgrade is checked in this
# file): the launched instance, the workflow / step context of the current thread, a workflow's
# status read past the step API, the application version of this process. `_launch` above replaces
# the scheduler loop. DBOS's exceptions are public: `dbos.error`.

def instance() -> Any:
    """The DBOS instance of this process (None before the first, after `shutdown`): what a queue
    handle registered on one launch is compared with."""
    from dbos._dbos import _dbos_global_instance
    return _dbos_global_instance


def launched() -> bool:
    dbos = instance()
    return dbos is not None and dbos._launched


def context() -> Any:
    """DBOS's context of the current thread: `is_workflow()` in a workflow body,
    `is_within_workflow()` in a body or a step; None outside DBOS."""
    from dbos._context import get_local_dbos_context
    return get_local_dbos_context()


def workflow_status(workflow_id: str) -> str | None:
    """A workflow's status ("PENDING", "CANCELLED", ...) read from the system database, not
    through `DBOS.get_workflow_status`: its caller polls for a workflow whose body would record
    a step."""
    from dbos._dbos import _get_dbos_instance
    st = _get_dbos_instance()._sys_db.get_workflow_status(workflow_id)
    return None if st is None else st["status"]


def sweep_foreign() -> list[str]:
    """After launch: cancels every PENDING / ENQUEUED workflow of another app version. DBOS recovers
    only its own version's work, yet counts every pending workflow against a queue's limit, so a
    leftover from before an upgrade would hold its queue slot forever (a user's page queue, the one
    import slot, a user's wrap-ups). Returns the cancelled ids. Runs in a worker thread: DBOS refuses
    its sync API on an event-loop thread."""
    from concurrent.futures import ThreadPoolExecutor

    from dbos import DBOS

    def sweep() -> list[str]:
        mine, out = app_version(), []
        for w in DBOS.list_workflows(status=["PENDING", "ENQUEUED"], load_input=False,
                                     load_output=False):
            if w.app_version != mine:
                DBOS.cancel_workflow(w.workflow_id)
                log.warning("workflow %s (app version %s) can never finish: cancelled",
                            w.workflow_id, w.app_version)
                out.append(w.workflow_id)
        return out
    with ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(sweep).result()


def drop_unknown_schedules() -> list[str]:
    """After launch, once every workflow of this service is registered: deletes each stored schedule whose workflow this
    service does not have (a feature an upgrade turned off or removed) and cancels the runs it left. DBOS fires every
    stored schedule, so it would log an error and leave a run that never ends on every tick, for good. A service that
    has the workflow again stores its schedule again at start-up. Returns the deleted names; runs in a worker thread
    as `sweep_foreign` does."""
    from concurrent.futures import ThreadPoolExecutor

    from dbos import DBOS

    known = instance()._registry.workflow_info_map

    def drop() -> list[str]:
        out = []
        for s in DBOS.list_schedules():
            if s["workflow_name"] in known:
                continue
            DBOS.delete_schedule(s["schedule_name"])
            log.warning("schedule %s has no workflow here (%s): deleted", s["schedule_name"], s["workflow_name"])
            for w in DBOS.list_workflows(status=["PENDING", "ENQUEUED"], name=s["workflow_name"],
                                         load_input=False, load_output=False):
                DBOS.cancel_workflow(w.workflow_id)
            out.append(s["schedule_name"])
        return out
    with ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(drop).result()


def app_version() -> str:
    """The application version this process runs its workflows under."""
    from dbos._utils import GlobalParams
    return GlobalParams.app_version


_queues: dict[str, Any] = {}     # the queues registered on `_queues_of`, by name
_queues_of: Any = None


def queue(name: str, **limits: Any) -> Any:
    """The DBOS queue `name`, registered once per launch with `limits`
    (`DBOS.register_queue`'s): a handle of an earlier launch (tests relaunch) is not reused."""
    global _queues_of
    from dbos import DBOS
    if _queues_of is not instance():
        _queues.clear()
        _queues_of = instance()
    if name not in _queues:
        _queues[name] = DBOS.register_queue(name, **limits)
    return _queues[name]
