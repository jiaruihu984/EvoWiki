"""A process launched with `schedules=False` (scripts) fires no stored schedule,
so the Bot's `bot:tick` created by another process leaves no "not a registered workflow function"
records there. The service's own launch keeps schedules. Fakes only."""
import time

import pytest
from dbos import DBOS

from evowiki.agent import dbos_app

_fired: list[int] = []


@DBOS.workflow()
def every_second(scheduled_at, context):
    _fired.append(1)


@pytest.fixture
def stored_schedule(db_url):
    """A schedule stored in the system database by 'another process'."""
    _fired.clear()
    dbos_app.launch(db_url, app_version="s-test")
    DBOS.apply_schedules([{"schedule_name": "probe:tick", "workflow_fn": every_second,
                           "schedule": "* * * * * *", "context": None,
                           "automatic_backfill": False}])
    dbos_app.shutdown()
    _fired.clear()
    yield db_url
    dbos_app.shutdown()


def test_launch_without_schedules_fires_nothing_and_with_schedules_fires(stored_schedule):
    dbos_app.launch(stored_schedule, app_version="s-test")     # the default: no schedules
    time.sleep(4)
    assert _fired == []
    dbos_app.shutdown()
    dbos_app.launch(stored_schedule, app_version="s-test", schedules=True)
    deadline = time.monotonic() + 15
    while not _fired and time.monotonic() < deadline:
        time.sleep(0.5)
    assert _fired


def test_a_schedule_whose_workflow_is_gone_is_deleted_with_the_runs_it_left(stored_schedule):
    """After an upgrade that turned a feature off (RSI's feedback sweep) its stored schedule fired every minute into
    「not a registered workflow function」 and left one unfinished run each time."""
    import psycopg

    with psycopg.connect(stored_schedule, autocommit=True) as c:
        c.execute("update dbos.workflow_schedules set workflow_name='gone.sweep', schedule='0 0 1 1 *' "
                  "where schedule_name='probe:tick'")
        c.execute("insert into dbos.workflow_status (workflow_uuid, status, name, application_version, created_at, "
                  "updated_at) values ('sched-probe:tick-1', 'PENDING', 'gone.sweep', 'other', 0, 0)")
    dbos_app.launch(stored_schedule, app_version="s-test", schedules=True)
    DBOS.apply_schedules([{"schedule_name": "probe:kept", "workflow_fn": every_second, "schedule": "0 0 1 1 *",
                           "context": None, "automatic_backfill": False}])
    assert dbos_app.drop_unknown_schedules() == ["probe:tick"]
    assert [s["schedule_name"] for s in DBOS.list_schedules()] == ["probe:kept"]
    assert DBOS.retrieve_workflow("sched-probe:tick-1").get_status().status == "CANCELLED"
    DBOS.delete_schedule("probe:kept")


def test_dbos_version_is_the_one_the_patch_was_written_for():
    """`launch(schedules=False)` swaps a private DBOS name; an upgrade must fail here, loudly."""
    from importlib.metadata import version

    import dbos
    import dbos._dbos as dbos_module
    assert version("dbos").startswith("3.2."), version("dbos")
    assert dbos.__version__.startswith("3.2.") if hasattr(dbos, "__version__") else True
    assert callable(dbos_module.dynamic_scheduler_loop)


def test_defaults_are_off():
    import inspect

    from evowiki.service import deps
    assert inspect.signature(dbos_app.launch).parameters["schedules"].default is False
    assert deps.DurableRuntime("postgresql://x", "e").schedules is False


@pytest.mark.parametrize("enable_lab", [False, True])
@pytest.mark.parametrize("bot", [None, "on", "off"])
def test_service_build_keeps_feedback_recovery_independent_of_bot(db_url, pool, enable_lab, bot):
    from evowiki.bot.durable import QUEUE as BOT_QUEUE
    from evowiki.service.deps import build_services
    from evowiki.service.rsi_feedback import QUEUE as FEEDBACK_QUEUE
    from tests.runtime.helpers import FixedClock, seed_runtime
    from tests.wikiapp.test_goal import NOW
    seed_runtime(pool)
    env = {"EVOWIKI_DATABASE_URL": db_url, "EVOWIKI_EMBEDDER": "hash"}
    if enable_lab:
        env["EVOWIKI_ENABLE_LAB"] = "1"
    if bot is not None:
        env["EVOWIKI_BOT"] = bot
    svc = build_services(env, clock=FixedClock(NOW))
    try:
        assert svc.enable_lab is enable_lab
        assert svc.durable.schedules is True
        if enable_lab:
            assert svc.durable.rsi_services is svc
        else:
            assert svc.durable.rsi_services is None
        if bot == "off":
            assert svc.durable.queues is not None
            assert BOT_QUEUE not in svc.durable.queues
            if enable_lab:
                assert FEEDBACK_QUEUE in svc.durable.queues
            else:
                assert FEEDBACK_QUEUE not in svc.durable.queues
        else:
            assert svc.durable.queues is None
    finally:
        svc.pool.close()


def test_durable_runtime_passes_the_flag(monkeypatch):
    from evowiki.service import deps
    from evowiki.wikiapp import page_flows
    monkeypatch.setattr(page_flows, "install", lambda _deps: None)
    seen = []
    monkeypatch.setattr(deps.dbos_app, "launch", lambda *a, **k: seen.append(k))
    monkeypatch.setattr(deps.dbos_app, "sweep_foreign", list)
    for schedules in (True, False):
        rt = deps.DurableRuntime("postgresql://x", "e", schedules=schedules)
        monkeypatch.setattr(rt, "stop", lambda: None)
        rt.start(None)  # type: ignore[arg-type]
    assert [k["schedules"] for k in seen] == [True, False]
