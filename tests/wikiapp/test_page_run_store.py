"""page_run store: attach rules, the queue's view of a user's runs (live, latest, finished today),
begin / progress / finish with cost and failure."""
from datetime import UTC, datetime, timedelta

import psycopg
import pytest

from evowiki.store.migrate import migrate
from evowiki.wikiapp.page_run_store import (
    KEEP_FINISHED,
    OPEN_TRIES,
    MemoryPageRunStore,
    PgPageRunStore,
)

T0 = datetime(2026, 10, 14, 9, 0, tzinfo=UTC)


@pytest.fixture(params=["memory", "pg"])
def store(request):
    if request.param == "memory":
        return MemoryPageRunStore()
    pool = request.getfixturevalue("pool")
    with request.getfixturevalue("admin_pool").connection() as conn:     # owner: migrate, truncate
        migrate(conn)
        conn.execute("truncate page_run")
    return PgPageRunStore(pool)


def open_(store, page="p1", kind="organize", attach=True, now=T0, user="u1", origin="open"):
    return store.open_run(user_id=user, page_id=page, kind=kind, origin=origin, job={"k": 1},
                          now=now, attach=attach)


def test_new_run_numbering_and_fields(store):
    r1, c1 = open_(store)
    r2, c2 = open_(store, attach=False)
    assert (c1, c2) == (True, True)
    assert (r1.n, r2.n) == (1, 2) and r1.run_id == "page:u1:p1:1"
    assert r1.status == "writing" and r1.job == {"k": 1} and r1.began_at is None
    assert store.get(r2.run_id) == r2 and store.get("nope") is None
    assert open_(store, page="p2")[0].n == 1


def test_writing_run_attaches(store):
    r1, _ = open_(store)
    r2, created = open_(store)
    assert (r2.run_id, created) == (r1.run_id, False)


def test_attach_false_always_creates(store):
    r1, _ = open_(store)
    r2, created = open_(store, attach=False)
    assert created and r2.run_id != r1.run_id


def test_done_unconsumed_within_keep_attaches_then_expires(store):
    r1, _ = open_(store)
    store.finish(r1.run_id, "done", T0)
    assert open_(store, now=T0 + KEEP_FINISHED - timedelta(seconds=1))[1] is False
    r3, created = open_(store, now=T0 + KEEP_FINISHED + timedelta(seconds=1))
    assert created and r3.n == 2


def test_a_page_the_idle_bot_wrote_waits_for_its_first_reader_however_old(store):
    r1, _ = open_(store, origin="idle")
    store.finish(r1.run_id, "done", T0)
    for later in (timedelta(hours=3), timedelta(days=2), timedelta(days=400)):
        got, created = open_(store, now=T0 + KEEP_FINISHED + later)
        assert (got.run_id, created) == (r1.run_id, False)      # opening never writes it again
    store.consume(r1.run_id, T0)
    assert open_(store, now=T0 + timedelta(days=401))[1] is True


def test_consumed_and_failed_do_not_attach(store):
    r1, _ = open_(store)
    store.finish(r1.run_id, "done", T0)
    store.consume(r1.run_id, T0)
    r2, created = open_(store, now=T0)
    assert created
    store.finish(r2.run_id, "failed", T0)
    r3, created = open_(store, now=T0)
    assert created and r3.n == 3


def test_a_discarded_run_is_never_attached(store):
    r1, _ = open_(store)
    store.discard(r1.run_id, T0)
    r2, created = open_(store)
    assert created and r2.n == 2


def test_feedback_rows_are_never_attached(store):
    r1, _ = open_(store, kind="feedback")
    r2, created = open_(store, kind="feedback")
    assert created and r2.run_id != r1.run_id
    r3, created = open_(store, kind="organize")       # a feedback run is not an organize run
    assert created and r3.n == 3


def test_begin_progress_and_finish_with_cost_and_failure(store):
    r, _ = open_(store, origin="idle")
    assert store.get(r.run_id).began_at is None
    store.begin(r.run_id, T0 + timedelta(seconds=5))
    store.begin(r.run_id, T0 + timedelta(seconds=9))          # the first begin stands
    store.set_progress(r.run_id, {"section": 2, "of": 4})
    got = store.get(r.run_id)
    assert got.began_at == T0 + timedelta(seconds=5) and got.progress == {"section": 2, "of": 4}
    store.finish(r.run_id, "done", T0 + timedelta(minutes=1), cost_usd=0.03, llm_calls=7)
    got = store.get(r.run_id)
    assert (got.status, got.cost_usd, got.llm_calls, got.failure) == ("done", 0.03, 7, None)
    store.finish(r.run_id, "failed", T0, failure="x")          # only a `writing` row moves
    store.set_progress(r.run_id, {"section": 3, "of": 4})
    assert store.get(r.run_id).progress == {"section": 2, "of": 4}
    assert store.get(r.run_id).status == "done"
    f, _ = open_(store, page="p2")
    store.finish(f.run_id, "failed", T0, failure="llm_unavailable")
    assert store.get(f.run_id).failure == "llm_unavailable"


def test_live_latest_and_finished_since(store):
    a, _ = open_(store, page="p1", origin="idle", now=T0)
    b, _ = open_(store, page="p2", origin="open", now=T0 + timedelta(seconds=1))
    c, _ = open_(store, page="p3", origin="idle", now=T0 + timedelta(seconds=2))
    other, _ = open_(store, page="p1", user="u2")
    assert [r.run_id for r in store.live_of("u1")] == [a.run_id, b.run_id, c.run_id]
    store.discard(c.run_id, T0)
    assert [r.run_id for r in store.live_of("u1")] == [a.run_id, b.run_id]
    store.finish(a.run_id, "failed", T0 + timedelta(minutes=1), failure="x")
    store.finish(b.run_id, "done", T0 + timedelta(minutes=2))
    a2, _ = open_(store, page="p1", attach=False, origin="idle", now=T0 + timedelta(minutes=3))
    store.finish(a2.run_id, "done", T0 + timedelta(minutes=4), cost_usd=0.01)
    latest = store.latest_of("u1", ["p1", "p2", "p9"])
    assert {p: r.run_id for p, r in latest.items()} == {"p1": a2.run_id, "p2": b.run_id}
    assert store.latest_of("u1", []) == {}
    assert [r.run_id for r in store.finished_since("u1", T0, origin="idle")] == [
        a2.run_id, a.run_id, c.run_id]
    assert store.finished_since("u1", T0 + timedelta(minutes=3), origin="idle")[0].run_id == a2.run_id
    assert [r.run_id for r in store.finished_since("u1", T0, origin="open")] == [b.run_id]
    assert store.latest_of("u2", ["p1"])["p1"].run_id == other.run_id
    open_(store, page="p1", kind="source_revise")
    assert store.latest_of("u1", ["p1"], kind="organize")["p1"].run_id == a2.run_id


def test_open_run_gives_up_after_a_few_unique_violations(store, monkeypatch):
    if not isinstance(store, PgPageRunStore):
        pytest.skip("the memory store serializes openers")
    calls = []

    def always(*a, **k):
        calls.append(1)
        raise psycopg.errors.UniqueViolation("page_run_pkey")
    monkeypatch.setattr(store, "_open_once", always)
    with pytest.raises(psycopg.errors.UniqueViolation):
        open_(store)
    assert len(calls) == OPEN_TRIES


def test_discard_acts_once(store):
    q, _ = open_(store, page="p2")
    assert store.discard(q.run_id, T0) is True and store.discard(q.run_id, T0) is False
    store.finish(q.run_id, "done", T0)
    store.finish(q.run_id, "failed", T0)                  # only a `writing` row moves
    assert (store.get(q.run_id).status, store.get(q.run_id).failure) == ("failed", "cancelled")


def test_queued_only_discard_spares_a_run_that_began(store):
    began, _ = open_(store, page="p1")
    queued, _ = open_(store, page="p2")
    store.begin(began.run_id, T0)
    assert store.discard(began.run_id, T0, queued_only=True) is False
    assert store.get(began.run_id).discarded_at is None
    assert store.discard(queued.run_id, T0, queued_only=True) is True


def test_has_begun_before_counts_only_runs_that_began(store):
    dropped, _ = open_(store)
    store.discard(dropped.run_id, T0, queued_only=True)        # re-queued: never began
    second, _ = open_(store, attach=False)
    assert store.has_begun_before("u1", "p1", second.n) is False
    store.begin(second.run_id, T0)
    third, _ = open_(store, attach=False)
    assert store.has_begun_before("u1", "p1", third.n) is True
    assert store.has_begun_before("u1", "p1", second.n) is False


def test_begin_does_not_mark_discarded_run_as_begun(store):
    """once a queued run is discarded, a racing worker's `begin` must not set `began_at`."""
    row, _ = open_(store, page="p1", origin="idle")
    assert store.discard(row.run_id, T0, queued_only=True) is True
    store.begin(row.run_id, T0 + timedelta(seconds=1))
    got = store.get(row.run_id)
    assert got.discarded_at == T0
    assert got.began_at is None


def test_demote_queued_idle_spares_run_that_began_after_read(store):
    """`_demote_queued_idle` reads `began_at is None`, then worker sets `began_at` before
    `discard` runs. The atomic `queued_only` predicate must prevent discarding the begun run."""
    from evowiki.wikiapp.page_runs import InlinePageRuns, PageJob, _demote_queued_idle

    row, _ = open_(store, page="p1", origin="idle")
    runs = InlinePageRuns(store=store)
    real_live = store.live_of

    def racing_live_of(user_id):
        rows = real_live(user_id)
        # Worker begins the idle run AFTER `_demote_queued_idle` reads old queued state
        store.begin(row.run_id, T0 + timedelta(seconds=1))
        return rows

    store.live_of = racing_live_of  # type: ignore[method-assign]
    job = PageJob(kind="organize", user_id="u1", page_id="p1", now=T0 + timedelta(seconds=2),
                  origin="open")
    _demote_queued_idle(runs, job, attach=True)
    after = store.get(row.run_id)
    assert after.began_at == T0 + timedelta(seconds=1)
    assert after.discarded_at is None
    assert after.status == "writing"
    # Opening a user run with attach=True must reuse :1 rather than creating :2
    reused, created = open_(store, page="p1", kind="organize", origin="open", attach=True,
                            now=T0 + timedelta(seconds=2))
    assert (reused.run_id, created) == (row.run_id, False)


def test_pg_concurrent_begin_and_queued_only_discard(pool, admin_pool):
    """real PostgreSQL race between `begin` and `discard(queued_only=True)` on two connections."""
    import threading

    with admin_pool.connection() as conn:
        migrate(conn)
        conn.execute("truncate page_run")
    store = PgPageRunStore(pool)
    for i in range(10):
        row, _ = open_(store, page=f"p{i}", origin="idle")
        barrier = threading.Barrier(2)
        results: dict[str, object] = {}

        def do_begin(rid=row.run_id, b=barrier):
            b.wait(timeout=5)
            store.begin(rid, T0 + timedelta(seconds=1))

        def do_discard(rid=row.run_id, b=barrier, res=results):
            b.wait(timeout=5)
            res["discarded"] = store.discard(rid, T0 + timedelta(seconds=2), queued_only=True)

        t1 = threading.Thread(target=do_begin)
        t2 = threading.Thread(target=do_discard)
        t1.start()
        t2.start()
        t1.join(timeout=10)
        t2.join(timeout=10)
        got = store.get(row.run_id)
        if results["discarded"]:
            assert got.discarded_at is not None and got.began_at is None
        else:
            assert got.discarded_at is None and got.began_at is not None


def test_same_page_live_refine_conflicts_while_other_pages_and_purposes_stay_allowed(store):
    """same-page live refine rejects a duplicate refine run; different pages and different
    purposes on the same page remain allowed."""
    from evowiki.wikiapp.repo import WikiConflict

    r1, c1 = open_(store, page="p1", kind="refine", origin="background", attach=False)
    assert c1 is True
    with pytest.raises(WikiConflict):
        open_(store, page="p1", kind="refine", origin="background", attach=False)
    # Control 1: different page can open refine concurrently
    r2, c2 = open_(store, page="p2", kind="refine", origin="background", attach=False)
    assert c2 is True and r2.page_id == "p2"
    # Control 2: same page different purpose queues per existing rules
    r3, c3 = open_(store, page="p1", kind="source_revise", origin="open", attach=False)
    assert c3 is True and r3.kind == "source_revise"
    # Once r1 finishes, p1 can refine again
    store.finish(r1.run_id, "done", T0 + timedelta(seconds=10))
    r4, c4 = open_(store, page="p1", kind="refine", origin="background", attach=False)
    assert c4 is True and r4.n > r1.n
