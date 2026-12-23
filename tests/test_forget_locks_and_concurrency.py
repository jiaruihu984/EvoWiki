"""T-05 regression tests against the migrated application database."""

import time
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier, Event
from unittest.mock import Mock

import pytest
from fastapi.testclient import TestClient

from evowiki.contracts.memory import ForgetBusy
from evowiki.memory import tombstone
from evowiki.memory.forget import residue
from evowiki.service.app import create_app
from evowiki.sources import reembed, store
from evowiki.sources.uses import record_use
from evowiki.store.db import StateConflict
from evowiki.store.locks import xact_lock
from evowiki.store.trace import PgRequestLog
from evowiki.wikiapp import source_events
from evowiki.wikiapp.block_visibility import guard_asset_write
from evowiki.wikiapp.repo import MemoryRepo, WikiConflict
from evowiki.wikiapp.settings import put_settings
from evowiki.wikiapp.wiki_schemas import SettingsIO
from tests.memory.conftest import T, seed_user_and_session
from tests.memory.forget_world import build
from tests.service.conftest import H, client, services  # noqa: F401
from tests.service.test_block_events_api import _asset
from tests.service.test_wiki_api import wiki  # noqa: F401
from tests.sources.test_uses import add


def test_use_ownership(pool):
    seed_user_and_session(pool, "u1", "mine")
    seed_user_and_session(pool, "u2", "other")
    add(pool, "src", "资料", uses=())
    with pool.connection() as conn:
        args = (conn, "u1", "src", "ask", T, source_events.source_added)
        with pytest.raises(LookupError, match="session other not found for user u1"):
            record_use(*args, session_id="other")
        assert not store.uses_of(conn, "u1", "src")
        record_use(*args, session_id="mine")
        assert [r["session_id"] for r in store.uses_of(conn, "u1", "src")] == ["mine"]


@pytest.mark.parametrize("snapshot", [False, True])
def test_foreign_wiki_targets(pool, snapshot):
    seed_user_and_session(pool, "u1", "mine")
    seed_user_and_session(pool, "u2", "other")
    add(pool, "src", "资料", uses=())
    with pool.connection() as conn:
        if snapshot:
            conn.execute("""insert into wiki_snapshot (user_id, wiki_seq, reducer, state)
                         values ('u2', 1, 'v', '{"pages":{"p":{}}, "maps":{"g":{}}}')""")
        else:
            conn.execute("""insert into wiki_event (user_id, seq, event_id, occurred_at, type, payload)
                         values ('u2', 1, 'p', now(), 'page_saved', '{"record":{"page_id":"p"}}'),
                                ('u2', 2, 'g', now(), 'goal_map_saved', '{"record":{"map_id":"g"}}')""")
        for target in ({"page_id": "p"}, {"goal_id": "g"}):
            with pytest.raises(LookupError):
                record_use(conn, "u1", "src", "ask", T, source_events.source_added, **target)
        assert not store.uses_of(conn, "u1", "src")


def test_residue_only_scans_owner(pool, tmp_path):
    build(pool, tmp_path)
    add(pool, "src", "资料", uses=())
    with pool.connection() as conn:
        store.add_use(conn, "u1", "src", "ask", session_id="A", now=T)
        assert {"source_use", "memory_item"} <= set(residue(conn, "u1", "A"))
        assert not residue(conn, "u2", "A")


def test_concurrent_forget(pool, tmp_path):
    world = build(pool, tmp_path)
    barrier = Barrier(6)

    def delete(_):
        barrier.wait(timeout=10)
        return world.service.forget_session("u1", "A", requested_by="user")

    with ThreadPoolExecutor(6) as workers:
        results = list(workers.map(delete, range(6)))
    assert {r.state for r in results} == {"committed"}
    assert len({r.request_id for r in results}) == 1
    assert len(world.harness.calls) == 1
    with pool.connection() as conn:
        assert not residue(conn, "u1", "A")
        assert conn.execute("select state from forget_request").fetchall() == [{"state": "committed"}]


@pytest.mark.parametrize("fails", [False, True])
def test_startup_barrier(services, monkeypatch, fails):  # noqa: F811
    events = []

    def reconcile(*args):
        events.append("reconcile")
        if fails:
            raise RuntimeError("offline")
        return tombstone.ReconcileReport()

    services.forget = Mock()
    services.forget_ledger = Mock()
    services.durable = Mock()
    services.durable.start.side_effect = lambda *a, **kw: events.append("start")
    monkeypatch.setattr(tombstone, "reconcile", reconcile)
    monkeypatch.setattr(tombstone, "start_background", lambda *a, **kw: None)
    monkeypatch.setattr(reembed, "start_background", lambda *a: events.append("reembed"))
    with TestClient(create_app(services), base_url="http://127.0.0.1") as api:
        if fails:
            assert events == ["reconcile"]
            for url in ("/wiki/settings", "/assistant/sessions"):
                response = api.get(url)
                assert response.status_code == 503
                assert response.json()["code"] == "memory_unavailable"
        else:
            assert events == ["reconcile", "start", "reembed"]


def test_request_log_waits_for_writer(pool, tmp_path):
    world = build(pool, tmp_path)
    locked = Event()

    def writer():
        with pool.connection() as conn:
            xact_lock(conn, "memory:user:u1")
            locked.set()
            time.sleep(0.15)

    def record(cid):
        PgRequestLog(pool).record(cid, "system", "prompt", "schema",
                                  source_user_id="u1", source_nodes=["session:A"])

    with ThreadPoolExecutor(1) as workers:
        job = workers.submit(writer)
        assert locked.wait(5)
        start = time.monotonic()
        record("paid")
        assert time.monotonic() - start >= 0.1
        job.result()
    with pool.connection() as conn:
        assert conn.execute("select 1 from llm_request where call_id='paid'").fetchone()
    world.service.request_session("u1", "A", requested_by="user")
    with pool.connection() as conn:
        xact_lock(conn, "memory:user:u1")
        start = time.monotonic()
        with pytest.raises(ForgetBusy):
            record("paused")
        assert time.monotonic() - start < 1


def test_progress_and_write_contention(wiki, services):  # noqa: F811
    api, _ = wiki
    aid = _asset(wiki, services)
    url = f"/wiki/assets/{aid}/progress"
    pool = services.pool
    with pool.connection() as writer:
        xact_lock(writer, "memory:user:u1")
        start = time.monotonic()
        assert api.get(url, headers=H("u1")).status_code == 200
        assert time.monotonic() - start < 1
        with pool.connection() as conn, pytest.raises(WikiConflict) as caught:
            start = time.monotonic()
            guard_asset_write(conn, "u1", aid)
        assert time.monotonic() - start >= 1.9
        assert caught.value.error_code == "system_busy"
        assert caught.value.public_message == "系统繁忙，请稍候重试"
    seed_user_and_session(pool, "u1", "A")
    with pool.connection() as conn:
        conn.execute("select evowiki_forget_request('u1', 'A', null, 'user')")
    with pool.connection() as conn, pytest.raises(WikiConflict) as caught:
        guard_asset_write(conn, "u1", aid)
    assert caught.value.error_code == "forget_busy"
    assert api.get(url, headers=H("u1")).json()["code"] == "forget_busy"


def test_settings_reloads_and_merges(monkeypatch):
    repo = MemoryRepo(["u1"])
    commit = repo.commit
    attempts = []

    def race(snap, change):
        attempts.append(snap)
        if len(attempts) < 3:
            put_settings(other, "u1", SettingsIO(page_limit_usd=len(attempts)), now=T,
                         new_id=lambda _: f"other{len(attempts)}")
            raise StateConflict("stale")
        return commit(snap, change)

    other = Mock(load=repo.load, commit=commit)
    monkeypatch.setattr(repo, "commit", race)
    result = put_settings(repo, "u1", SettingsIO(review_per_day=23), now=T, new_id=lambda _: "mine")
    assert len(attempts) == 3
    assert result.review_per_day == 23 and result.page_limit_usd == 2
