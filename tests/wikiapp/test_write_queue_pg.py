"""The write queue's Bot side on Postgres (`PgIdleEnv`): the settings, the paused goals, the
spending caps the learner set, and the 「显示没做的」 row a reached cap leaves."""
from datetime import UTC, datetime, timedelta

import pytest

from evowiki.bot.why import recent
from evowiki.contracts.bot_settings import BotSettings
from evowiki.llm.usage import Account, Usage
from evowiki.store import bot as bot_store
from evowiki.store import bot_goals
from evowiki.store import usage as usage_store
from evowiki.wikiapp.write_queue import PgIdleEnv
from tests.runtime.helpers import make_user

NOW = datetime(2026, 10, 16, 9, 0, tzinfo=UTC)


@pytest.fixture
def env(pool):
    make_user(pool, "u1")
    n = iter(range(1000))
    return PgIdleEnv(pool, UTC, lambda p: f"{p}_{next(n)}")


def spend(pool, cost, at):
    with pool.connection() as conn:
        usage_store.insert_usage(conn, Account(user_id="u1", group="page"), "goals.organize",
                                 Usage(provider="p", model="m", input_tokens=1, output_tokens=1,
                                       cost_usd=cost), replayed=False, ts=at)


def test_settings_and_parked_goals_are_read_from_the_bot_tables(env, pool):
    assert env.settings("u1").kinds["idle_write"] is False and env.parked("u1") == set()
    with pool.connection() as conn:
        bot_store.put_settings(conn, "u1", BotSettings(kinds={"idle_write": True}), NOW)
        bot_goals.park(conn, "u1", "path-1", NOW)
    assert env.settings("u1").kinds["idle_write"] is True
    assert env.parked("u1") == {"path-1"}


def test_no_cap_means_no_stop_and_a_cap_stops_at_the_amount(env, pool):
    spend(pool, 5.0, NOW - timedelta(hours=1))
    assert env.cap_hit("u1", NOW) is None                       # no cap: the default
    with pool.connection() as conn:
        usage_store.update_settings(conn, "u1", now=NOW, daily_limit_usd=6.0)
    assert env.cap_hit("u1", NOW) is None
    spend(pool, 1.0, NOW - timedelta(minutes=5))
    assert env.cap_hit("u1", NOW) == "day"
    assert env.cap_hit("u1", NOW + timedelta(days=1)) is None   # a new day
    with pool.connection() as conn:
        usage_store.update_settings(conn, "u1", now=NOW, daily_limit_usd=None,
                                    monthly_limit_usd=6.0)
    assert env.cap_hit("u1", NOW + timedelta(days=1)) == "month"


def test_a_reached_cap_is_one_skipped_row_a_day_that_the_activity_list_shows(env, pool):
    env.note_skip("u1", "cap_reached", "今日花费已达上限，空闲时暂停页面写作", NOW)
    env.note_skip("u1", "cap_reached", "今日花费已达上限，空闲时暂停页面写作", NOW + timedelta(hours=2))
    rows = recent(pool, "u1", now=NOW + timedelta(hours=3), include_skipped=True)
    [row] = [r for r in rows if r.kind == "idle_write"]
    assert (row.result, row.gate_outcome, row.gate_reason) == ("skipped", "skip", "cap_reached")
    assert "上限" in (row.gate_detail or "")
    env.note_skip("u1", "cap_reached", "again", NOW + timedelta(days=1))      # the next day: a new row
    assert len([r for r in recent(pool, "u1", now=NOW + timedelta(days=1, hours=1),
                                  include_skipped=True) if r.kind == "idle_write"]) == 2


def test_idle_pause_and_resume_returns_to_page1_while_cancel_and_skip_exclude_it(pool):
    """pausing the Bot (or parking a goal) while page 1 is idle writing must NOT trap page 1
    in the excluded set after resume, nor push `next_path_page` to page 2. Distinguish pause from
    explicit cancel / skip."""
    from fastapi.testclient import TestClient

    from evowiki.retrieval.embed import HashingEmbedder
    from evowiki.runtime.llm_calls import CountingGateway
    from evowiki.service.app import create_app
    from evowiki.service.deps import Services
    from evowiki.wikiapp.page_flows import PageDeps
    from evowiki.wikiapp.page_run_store import PgPageRunStore
    from evowiki.wikiapp.page_runs import InlinePageRuns
    from evowiki.wikiapp.paths import ahead_pages, next_path_page, path_out
    from evowiki.wikiapp.repo import PgRepo
    from evowiki.wikiapp.write_queue import WriteQueue
    from tests.runtime.helpers import FixedClock, seed_runtime
    from tests.service.conftest import H, Ids
    from tests.wikiapp.fake_writer import writing
    from tests.wikiapp.flat_goal import flat_goal
    from tests.wikiapp.goal_script import push_no_question
    from tests.wikiapp.script import Script
    from tests.wikiapp.test_k1_replay import PAGE2
    from tests.wikiapp.test_organize import text
    from tests.wikiapp.test_paths import BIG_INTAKE, BIG_PATH, GOAL

    ctx = seed_runtime(pool)
    make_user(pool, "u1")
    with pool.connection() as conn:
        bot_store.put_settings(conn, "u1", BotSettings(kinds={"idle_write": True}), NOW)
        bot_store.mark_seen(conn, "u1", NOW)
    repo = PgRepo(pool)
    script = Script()
    ids = Ids()
    jobs: list = []
    store = PgPageRunStore(pool)
    runs = InlinePageRuns(spawn=jobs.append, store=store)
    idle_env = PgIdleEnv(pool, UTC, ids)
    holder: dict = {}
    wq = WriteQueue(runs, lambda: holder["deps"], repo, lambda: NOW, ids, idle_env,
                    tz=UTC, spawn=lambda w: w())
    holder["deps"] = PageDeps(
        repo=repo, gateway=lambda _u: CountingGateway(script.gateway()),
        writing=writing(repo, script), store=store, clock=lambda: NOW, new_id=ids,
        on_write=wq.after_write, after=wq.kick)
    svc = Services(enable_lab=True, pool=pool, ctx=ctx, clock=FixedClock(NOW),
                   embedder=HashingEmbedder(), gateway=script.gateway(), new_id=ids,
                   runs=runs, write_queue=wq, page_writing=writing(repo, script))
    client = TestClient(create_app(svc), base_url="http://127.0.0.1")

    script.push("goals.intake", BIG_INTAKE)
    push_no_question(script)
    script.push("goals.path", BIG_PATH)
    res = flat_goal(repo, CountingGateway(script.gateway()), "u1", GOAL, "", now=NOW, new_id=ids)
    path_id = res.path_id

    # 1. Idle kick starts page 1 (held in `jobs`, not executed yet)
    r1 = wq.kick("u1")
    assert r1 is not None and len(jobs) == 1
    p1 = repo.load("u1").state.paths[path_id].page_ids[0]
    assert p1 is not None

    # 2. Pause Bot while page 1 is idle
    resp = client.post("/wiki/bot/pause", headers=H("u1"), json={"until": "forever"})
    assert resp.status_code == 200, resp.text
    # Drain the dropped job
    while jobs:
        jobs.pop()()
    row1 = store.get(r1)
    assert row1 is not None and row1.discarded_at is not None and row1.failure == "paused"

    # While paused: p1 must NOT be stuck in _awaiting_retry, and next_index must stay on page 1
    snap = repo.load("u1")
    assert p1 not in wq._awaiting_retry("u1", snap.state)
    ahead = ahead_pages(store, "u1", snap.state)
    assert p1 in ahead
    assert path_out(snap.state, snap.k, path_id, NOW, ahead=ahead).next_index == 1
    nxt = next_path_page(repo, "u1", path_id, now=NOW, new_id=ids, runs=store)
    assert (nxt.index, nxt.page_id) == (1, p1)

    # 3. Resume Bot: queue MUST pick page 1 again (NOT page 2!)
    resp = client.post("/wiki/bot/pause", headers=H("u1"), json={"until": "off"})
    assert resp.status_code == 200, resp.text
    live = store.live_of("u1")
    assert len(live) == 1 and live[0].page_id == p1

    # Also verify goal park + resume keeps page 1 unexcluded
    resp = client.post(f"/wiki/bot/goals/{path_id}/park", headers=H("u1"))
    assert resp.status_code == 200, resp.text
    assert jobs.pop(0)() is None  # drain dropped p1 job
    assert p1 not in wq._awaiting_retry("u1", repo.load("u1").state)
    resp = client.post(f"/wiki/bot/goals/{path_id}/resume", headers=H("u1"))
    assert resp.status_code == 200, resp.text
    live = store.live_of("u1")
    assert len(live) == 1 and live[0].page_id == p1

    # 4. Control: explicit stop (run/cancel) DOES exclude page 1 and moves idle queue to page 2
    resp = client.post(f"/wiki/pages/{p1}/run/cancel", headers=H("u1"))
    assert resp.status_code == 204, resp.text
    # Draining the cancelled p1 job fires `after` -> `wq.kick`, which MUST skip p1 and queue p2!
    jobs.pop(0)()
    snap = repo.load("u1")
    assert p1 in wq._awaiting_retry("u1", snap.state)
    live_after_cancel = store.live_of("u1")
    p2 = snap.state.paths[path_id].page_ids[1]
    assert p2 is not None and len(live_after_cancel) == 1 and live_after_cancel[0].page_id == p2
    script.push("plan_page", PAGE2)
    for sec in PAGE2["sections"]:
        script.push("goals.write", text(sec["id"]))
    jobs.pop(0)()
    assert repo.load("u1").state.pages[p2].has_body is True
    assert repo.load("u1").state.pages[p1].has_body is False
