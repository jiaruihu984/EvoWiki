"""Regression tests for Audit #07 (history undo version/run guard) and #64 (archived-goal batch)."""

from datetime import UTC, datetime

import pytest

from evowiki.actions.ledger import ActionLedger, NotDecidable, can_undo
from evowiki.bot.executors_write import BotWriteExecutor
from evowiki.contracts.bot_settings import BotSettings
from evowiki.runtime.llm_calls import CountingGateway
from evowiki.store import bot as store
from evowiki.wikiapp.events import GoalSettings, GoalSettingsSet, PageSaved, WikiEvent, WriteMark
from evowiki.wikiapp.goal.common import page_events_for
from evowiki.wikiapp.page_flows import PageDeps
from evowiki.wikiapp.page_run_store import PgPageRunStore
from evowiki.wikiapp.page_runs import InlinePageRuns, PageJob
from evowiki.wikiapp.repo import Commit, PgRepo
from evowiki.wikiapp.write_queue import WriteQueue
from tests.runtime.helpers import make_user
from tests.wikiapp.fake_writer import writing
from tests.wikiapp.script import Script
from tests.wikiapp.test_path_edits import MAP_ID, NOW, PATH_ID, Ids, seed_events
from tests.wikiapp.test_revise import page_record

ASK = BotSettings(kinds={"idle_write": True}, levels={"new_page": "ask"})


class _Quiet:
    def settings(self, user_id):
        return BotSettings(kinds={"idle_write": True})

    def parked(self, user_id):
        return ()

    def cap_hit(self, user_id, now):
        return None

    def last_seen(self, user_id):
        return datetime.max.replace(tzinfo=UTC)

    def turn_busy(self, user_id):
        return False

    def note_skip(self, *a):
        raise AssertionError("not skipped")


class _Done:
    cost_usd, llm_calls = 0.02, 5


@pytest.fixture
def world(pool):
    make_user(pool, "u1")
    ids, repo, script = Ids(), PgRepo(pool), Script()
    aspect, wiki = seed_events(ids)
    repo.commit(repo.load("u1"), Commit(aspect=aspect, wiki=wiki))
    ledger = ActionLedger(pool, lambda: NOW, ids, {})
    jobs: list = []
    runs = InlinePageRuns(spawn=jobs.append, store=PgPageRunStore(pool))
    holder = {}
    queue = WriteQueue(runs, lambda: holder["deps"], repo, lambda: NOW, ids, _Quiet(),
                       ledger=ledger, spawn=lambda w: w())
    holder["deps"] = PageDeps(repo=repo, gateway=lambda _u: CountingGateway(script.gateway()),
                              writing=writing(repo, script), store=runs.store, clock=lambda: NOW,
                              new_id=ids, on_write=queue.after_write, after=queue.kick)
    ex = BotWriteExecutor(repo, lambda: NOW, ids, queue.write_batch, queue.cancel, queue.forget)
    ledger.register("bot_write", ex)
    ledger.register("user_write", ex)
    return type("W", (), {"pool": pool, "repo": repo, "ids": ids, "ledger": ledger,
                          "queue": queue, "runs": runs, "jobs": jobs, "ex": ex})


def _make_page_with_body(world, title: str, body_text: str):
    snap = world.repo.load("u1")
    rec, evs = page_events_for(snap.state, snap.k, title=title, goal=title,
                               concepts=(), targets=(), now=NOW, new_id=world.ids, user_id="u1")
    world.repo.commit(snap, Commit(wiki=evs))
    sample = page_record()
    s1 = sample.page.texts["s1"].model_copy(update={"body": body_text})
    page = sample.page.model_copy(update={"texts": {**sample.page.texts, "s1": s1}})
    return rec.page_id, page


def _commit_run(world, page_id: str, page, *, origin: str = "idle") -> str:
    row, _ = world.runs.store.open_run(user_id="u1", page_id=page_id, kind="organize", origin=origin,
                                       job={}, now=NOW, attach=False)
    world.runs.store.begin(row.run_id, NOW)
    snap = world.repo.load("u1")
    rec = snap.state.pages[page_id].model_copy(update={
        "page": page,
        "written": WriteMark(job_id=row.run_id, at=NOW, model="m",
                             sections=tuple(page.texts), kind="page"),
    })
    world.repo.commit(snap, Commit(wiki=[WikiEvent(
        event_id=world.ids("wev"), ts=NOW, body=PageSaved(record=rec, action="organized"))]))
    world.runs.store.finish(row.run_id, "done", NOW, cost_usd=0.02, llm_calls=5)
    job = PageJob(kind="organize", user_id="u1", page_id=page_id, now=NOW, origin=origin)
    world.queue.after_write(job, row.run_id, "done", _Done())
    return row.run_id


def test_undoing_older_write_a_does_not_trash_rewritten_body_b(world):
    """generate A (:1), rewrite B (:2), undo A -> refused; B body stays intact & untrashed."""
    pid, page_a = _make_page_with_body(world, "页面A", "正文 A 版本")
    r1 = _commit_run(world, pid, page_a, origin="idle")

    s1_b = page_a.texts["s1"].model_copy(update={"body": "正文 B 新版本"})
    page_b = page_a.model_copy(update={"texts": {**page_a.texts, "s1": s1_b}})
    r2 = _commit_run(world, pid, page_b, origin="open")
    assert r1.endswith(":1") and r2.endswith(":2")

    rows = {r.run_id: r for r in world.ledger.list("u1", status="executed", writes=True)}
    sup = world.ledger.superseded("u1", list(rows.values()))
    assert not can_undo(rows[r1], sup)
    assert can_undo(rows[r2], sup)

    with pytest.raises(NotDecidable):
        world.ledger.undo("u1", rows[r1].action_id)

    state = world.repo.load("u1").state
    assert pid not in state.trashed_pages
    assert state.pages[pid].page.texts["s1"].body == "正文 B 新版本"
    assert state.pages[pid].written.job_id == r2

    # Control: undoing the latest write B (:2) succeeds and trashes the page.
    assert world.ledger.undo("u1", rows[r2].action_id).status == "undone"
    assert pid in world.repo.load("u1").state.trashed_pages


def test_undoing_write_a_while_rewrite_b_is_running_does_not_cancel_b(world):
    """generate A (:1), start live rewrite B (:2), undo A -> refused and B stays live."""
    pid, page_a = _make_page_with_body(world, "页面A", "正文 A 版本")
    r1 = _commit_run(world, pid, page_a, origin="idle")
    live_b, _ = world.runs.store.open_run(user_id="u1", page_id=pid, kind="organize", origin="open",
                                          job={}, now=NOW, attach=False)
    world.runs.store.begin(live_b.run_id, NOW)

    rows = {r.run_id: r for r in world.ledger.list("u1", status="executed", writes=True)}
    sup = world.ledger.superseded("u1", list(rows.values()))
    assert not can_undo(rows[r1], sup)

    with pytest.raises(NotDecidable):
        world.ledger.undo("u1", rows[r1].action_id)

    b_row = world.runs.store.get(live_b.run_id)
    assert b_row is not None and b_row.status == "writing" and b_row.discarded_at is None
    assert pid not in world.repo.load("u1").state.trashed_pages


def test_approving_old_batch_after_goal_archived_runs_zero_writes_and_fails(world):
    """propose 3-page batch, archive goal, approve old batch -> 0 writer calls & failed."""
    with world.pool.connection() as conn:
        store.put_settings(conn, "u1", ASK, NOW)
    assert world.queue.kick("u1") is None
    [prop] = world.ledger.list("u1", status="proposed")
    assert prop.summary == "待生成 3 页"

    # Archive the path goal.
    world.repo.commit(world.repo.load("u1"), Commit(wiki=[WikiEvent(
        event_id=world.ids("wev"), ts=NOW,
        body=GoalSettingsSet(settings=GoalSettings(goal_id=PATH_ID, archived=True)))]))

    out = world.ledger.approve("u1", prop.action_id)
    assert out.status == "failed"
    assert "归档" in out.detail or "失效" in out.detail
    assert world.runs.store.live_of("u1") == []
    assert world.jobs == []
    assert all(p is None for p in world.repo.load("u1").state.paths[PATH_ID].page_ids)


def test_approving_old_batch_after_parent_map_archived_runs_zero_writes_and_fails(world):
    """archiving the parent goal map also invalidates pending batches of its paths."""
    with world.pool.connection() as conn:
        store.put_settings(conn, "u1", ASK, NOW)
    assert world.queue.kick("u1") is None
    [prop] = world.ledger.list("u1", status="proposed")

    world.repo.commit(world.repo.load("u1"), Commit(wiki=[WikiEvent(
        event_id=world.ids("wev"), ts=NOW,
        body=GoalSettingsSet(settings=GoalSettings(goal_id=MAP_ID, archived=True)))]))

    out = world.ledger.approve("u1", prop.action_id)
    assert out.status == "failed"
    assert "归档" in out.detail or "失效" in out.detail
    assert world.runs.store.live_of("u1") == []
    assert world.jobs == []
    # Also verify direct write_batch refuses archived paths defensively.
    assert world.queue.write_batch("u1", prop.content["picks"]) == []
    assert world.runs.store.live_of("u1") == []
