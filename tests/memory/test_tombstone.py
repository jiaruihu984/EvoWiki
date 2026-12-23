"""The out-of-database forget ledger and the startup reconcile (plan). Postgres; fakes for
RSI's and S3's steps (tests/memory/forget_world.py); no model call."""

import multiprocessing
import os
import time
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from evowiki.memory import tombstone
from evowiki.memory.forget import PLACEHOLDER
from evowiki.memory.tombstone import (
    CLOSED_DETAIL,
    Ledger,
    LedgerError,
    ledger_path,
    reconcile,
)
from evowiki.service.app import create_app
from tests.memory.forget_world import CLEAN, TAINTED, build

BACKED_UP = ("memory_dependency", "memory_suppression_closure", "dream_summary",
             "dream_source", "assistant_session", "assistant_entry", "memory_episode", "memory_item")


@pytest.fixture
def w(pool, tmp_path):
    return build(pool, tmp_path)


def _state(w, rid):
    with w.pool.connection() as conn:
        return conn.execute("select state from forget_request where request_id = %s",
                            (rid,)).fetchone()["state"]


def test_ledger_rows_are_appended_and_read_back(tmp_path):
    led = Ledger(tmp_path / "sub" / "l.jsonl")
    led.append("r1", "u1", "A", None, "requested", revoke_rule_ids=["si1"])
    led.append("r1", "u1", "A", None, "committed")
    led.append("r2", "u1", None, "it", "requested")
    got = led.requests()
    assert got["r1"].state == "committed" and got["r1"].revoke_rule_ids == ("si1",)
    assert got["r2"].item_id == "it" and led.revoke_of("r2") == ((), ())
    assert len((tmp_path / "sub" / "l.jsonl").read_text(encoding="utf-8").splitlines()) == 3
    assert ledger_path({"EVOWIKI_FORGET_LEDGER": str(tmp_path / "x")}) == tmp_path / "x"
    assert ledger_path({}).name == "forget-ledger.jsonl"


def _append_rows(path, writer, start, flushing, overlap):
    # Slow storage makes overlapping appends observable even on systems with atomic small writes.
    fsync = os.fsync

    def slow_fsync(fd):
        with flushing.get_lock():
            flushing.value += 1
            if flushing.value > 1:
                overlap.set()
        try:
            time.sleep(0.005)
            fsync(fd)
        finally:
            with flushing.get_lock():
                flushing.value -= 1

    os.fsync = slow_fsync
    ledger = Ledger(path)
    start.wait(timeout=30)
    for n in range(40):
        ledger.append(f"{writer}-{n}", "用户", "session", None, "requested")


def test_concurrent_processes_append_complete_ledger_rows(tmp_path):
    ctx = multiprocessing.get_context("spawn")
    path = tmp_path / "ledger.jsonl"
    start, flushing, overlap = ctx.Barrier(2), ctx.Value("i", 0), ctx.Event()
    writers = [ctx.Process(target=_append_rows, args=(path, i, start, flushing, overlap))
               for i in range(2)]
    try:
        for proc in writers:
            proc.start()
        for proc in writers:
            proc.join(timeout=60)
            assert proc.exitcode == 0
    finally:
        for proc in writers:
            if proc.is_alive():
                proc.terminate()
                proc.join()
    rows = Ledger(path).rows()
    assert len(rows) == 80
    assert {r.request_id for r in rows} == {f"{w}-{n}" for w in range(2) for n in range(40)}
    assert not overlap.is_set()


def test_an_unreadable_ledger_line_is_skipped(tmp_path):
    led = Ledger(tmp_path / "l.jsonl")
    led.append("r1", "u1", "A", None, "requested")
    with (tmp_path / "l.jsonl").open("a", encoding="utf-8") as f:
        f.write('{"request_id": "r2"\n')                   # a torn last line
    assert list(led.requests()) == ["r1"]


def test_unwritable_ledger_leaves_no_request(pool, tmp_path):
    w = build(pool, tmp_path)
    (tmp_path / "dir.jsonl").mkdir()
    w.service._ledger = Ledger(tmp_path / "dir.jsonl")      # a directory: open() fails
    with pytest.raises(LedgerError):
        w.service.forget_session("u1", "A", requested_by="test")
    assert w.count("select 1 from forget_request") == 0
    assert w.count("select 1 from assistant_entry where session_id = 'A'") == 4


def test_reconcile_finishes_a_request_left_requested(w):
    rid = w.service.request_session("u1", "A", requested_by="test")    # the process died here
    report = reconcile(w.pool, w.ledger, w.service)
    assert report.run == [rid] and report.verified == 1
    assert _state(w, rid) == "committed" and w.ledger.requests()[rid].state == "committed"
    assert w.count("select 1 from assistant_session where session_id = 'A'") == 0


def test_a_failing_delete_stays_hidden_without_closing_the_assistant(w):
    w.harness.fail = RuntimeError("rsi down")
    rid = w.service.request_session("u1", "A", requested_by="test")
    report = reconcile(w.pool, w.ledger, w.service)       # passes: the assistant opens
    assert report.run == [] and _state(w, rid) == "failed"
    assert w.sessions.entries("A") == []
    answers = {}
    for sid in ("B", "C", "D"):
        mid = None
        for e in w.sessions.entries(sid):
            if e.type == "user":
                mid = e.payload["message_id"]
            elif e.type == "assistant":
                answers[(sid, mid)] = e.payload["text"]
    assert {k for k, v in answers.items() if v == PLACEHOLDER} == set(TAINTED)
    assert all(answers[k] != PLACEHOLDER for k in CLEAN)
    w.harness.fail = None
    assert reconcile(w.pool, w.ledger, w.service).run == [rid]


def test_what_is_left_of_one_deletion_is_reported_and_retried(w, monkeypatch):
    first = w.service.forget_session("u1", "A", requested_by="test")
    second = w.service.forget_session("u1", "B", requested_by="test")
    real = tombstone.residue
    monkeypatch.setattr(tombstone, "residue", lambda conn, user, sid, **kw: (
        ["memory_item"] if sid == "A" else real(conn, user, sid, **kw)))
    state = SimpleNamespace(memory_ready=False, forget_left=[])
    monkeypatch.setattr(tombstone, "LEFT_RETRY_SECONDS", 0.0)
    thread, stop = tombstone.start_background(state, w.pool, w.ledger, w.service, every=0.02)
    try:
        assert wait_for(lambda: state.memory_ready and state.forget_left == [first.request_id])
        assert second.state == "committed"
        monkeypatch.setattr(tombstone, "residue", real)      # the rows can be deleted now
        assert wait_for(lambda: state.forget_left == [])
    finally:
        stop.set()
        thread.join(5)


def wait_for(ok, seconds=10.0) -> bool:
    end = time.monotonic() + seconds
    while not ok() and time.monotonic() < end:
        time.sleep(0.02)
    return ok()


def _backup(admin_pool) -> None:
    with admin_pool.connection() as conn:
        for t in BACKED_UP:
            conn.execute(f"create table bk_{t} as select * from {t}")


def restore_backup(admin_pool) -> None:
    """The database as the backup holds it (from before the delete); the ledger is outside it."""
    with admin_pool.connection() as conn, conn.transaction():
        conn.execute("set local session_replication_role = replica")   # triggers off (restore)
        for t in reversed(BACKED_UP):
            conn.execute(f"delete from {t}")
        for t in BACKED_UP:
            conn.execute(f"insert into {t} select * from bk_{t}")
        conn.execute("delete from forget_frontier")
        conn.execute("delete from forget_audit")
        conn.execute("delete from forget_request")
        conn.execute("delete from forgotten_session")


def test_restoring_an_old_backup_is_undone_by_reconcile(w, admin_pool):
    _backup(admin_pool)
    first = w.service.forget_session("u1", "A", requested_by="test")
    assert first.state == "committed"
    restore_backup(admin_pool)
    assert w.count("select 1 from assistant_entry where session_id = 'A'") == 4
    assert w.turn_rows("B", "b2")[1]["payload"]["text"] != PLACEHOLDER

    report = reconcile(w.pool, w.ledger, w.service)
    assert len(report.recreated) == 1 and report.run == report.recreated
    assert w.count("select 1 from assistant_session where session_id = 'A'") == 0
    assert w.count("select 1 from memory_episode where session_id = 'A'") == 0
    for sid, mid in TAINTED:
        assert w.turn_rows(sid, mid)[1]["payload"]["text"] == PLACEHOLDER
    rows = w.ledger.requests()
    assert rows[first.request_id].state == "superseded"
    new = rows[report.recreated[0]]
    assert new.state == "committed" and new.replaces == first.request_id
    assert _state(w, report.recreated[0]) == "committed"
    # again on a clean database: nothing to do
    again = reconcile(w.pool, w.ledger, w.service)
    assert again.recreated == [] and again.run == [] and again.verified == 1


def test_assistant_is_closed_until_reconcile_passes():
    closed = TestClient(create_app(SimpleNamespace(assistant=None, forget=object(),
                                                   forget_ledger=None)), base_url="http://127.0.0.1")
    r = closed.get("/assistant/sessions", headers={"X-EvoWiki-User": "u1"})
    assert r.status_code == 503 and r.json()["detail"] == CLOSED_DETAIL
    open_ = TestClient(create_app(SimpleNamespace(assistant=None)), base_url="http://127.0.0.1")
    assert open_.get("/assistant/sessions",
                     headers={"X-EvoWiki-User": "u1"}).json()["detail"] != CLOSED_DETAIL


def test_transactional_ledger_exports_external_copy_and_recovers_after_file_failure(pool, tmp_path):
    """DB-backed transactional ledger exports an external durable copy for
    request-only and committed transitions, never stores raw body text, tracks export
    gaps when file write fails after DB commit, and retries idempotently."""
    from tests.memory.forget_world import WORDS

    external = tmp_path / "forget-ledger.jsonl"
    w = build(pool, tmp_path)
    ledger = Ledger(external, pool=pool)
    w.ledger = ledger
    w.service = w.service.__class__(
        pool, ledger, harness=w.harness, spec=w.spec,
        clock=w.service._clock, new_id=w.service._new_id,
    )

    # 1. Request-only transition is persisted in DB AND exported to external durable copy
    rid = w.service.request_session("u1", "A", requested_by="test")
    assert external.is_file()
    ext_rows = Ledger(external).requests()
    assert rid in ext_rows and ext_rows[rid].state == "requested"
    assert WORDS["a1"] not in external.read_text(encoding="utf-8")

    # 2. Simulate DB commit succeeds while external file write fails (e.g. path blocked by directory)
    external.unlink()
    external.mkdir()
    try:
        out = w.service.run(rid)
        assert out.state == "committed"
        assert ledger.requests()[rid].state == "committed"
        assert getattr(ledger, "export_pending", False) is True
    finally:
        external.rmdir()

    # 3. Retry export (and simulated process restart): external file catches up idempotently
    ledger.export_external()
    assert getattr(ledger, "export_pending", True) is False
    ext_rows = Ledger(external).requests()
    assert ext_rows[rid].state == "committed"
    assert WORDS["a1"] not in external.read_text(encoding="utf-8")

    restarted = Ledger(external, pool=pool)
    assert restarted.requests()[rid].state == "committed"
    assert len(restarted.rows()) == len(ledger.rows())


def test_transactional_ledger_preserves_nonempty_migrated_file_across_restarts(pool, tmp_path):
    """importing a legacy/merged non-empty JSONL file into PG must NOT rename it away,
    and repeated restarts must not duplicate rows."""
    external = tmp_path / "merged-ledger.jsonl"
    legacy = Ledger(external)
    legacy.append("req_legacy_1", "u1", "A", None, "requested", delete_source_ids=("src_1",))
    legacy.append("req_legacy_1", "u1", "A", None, "committed")

    led1 = Ledger(external, pool=pool)
    assert external.is_file(), "external ledger must stay in place instead of being renamed to .migrated"
    assert led1.requests()["req_legacy_1"].state == "committed"
    assert led1.requests()["req_legacy_1"].delete_source_ids == ("src_1",)
    count_after_first = len(led1.rows())

    # Second startup must be idempotent with no duplicate rows
    led2 = Ledger(external, pool=pool)
    assert external.is_file()
    assert len(led2.rows()) == count_after_first
    assert len(Ledger(external).rows(strict=True)) == count_after_first
