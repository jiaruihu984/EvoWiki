"""T06 (transient errors): source recovery, preserve-original layout retry, and restart."""

import dataclasses
from types import SimpleNamespace

import pytest

from evowiki.agent import dbos_app
from evowiki.service.deps import DurableRuntime, import_deps
from evowiki.sources import store
from evowiki.sources.models import SourceRow
from evowiki.sources.runs import InlineSourceRuns, workflow_id
from tests.runtime.helpers import T0
from tests.service.conftest import H, signup
from tests.sources.test_importer_layout import FakeLayout, resnet
from tests.sources.test_importer_vision import Reader, make_pdf


def test_missing_run_is_retryable_without_advancing_generation(c, monkeypatch):
    sid = _seed_text_first_layout_interrupted(c, make_pdf("ttt"))
    monkeypatch.setattr(dbos_app, "launched", lambda: True)
    monkeypatch.setattr(dbos_app, "workflow_status", lambda wid: None)
    url = "/wiki/sources/" + sid
    detail = c.get(url, headers=H("u1")).json()
    item = next(x for x in c.get("/wiki/sources", headers=H("u1")).json() if x["id"] == sid)
    assert item["can_retry"] and detail["can_retry"]
    jobs = []
    monkeypatch.setattr(c.app.state.services.sources, "start", jobs.append)
    assert c.post(url + "/retry", headers=H("u1")).status_code == 202
    assert len(jobs) == 1 and jobs[0].gen == 1


@pytest.fixture
def c(client, services):
    deps = import_deps(services)
    services.sources = InlineSourceRuns(dataclasses.replace(
        deps, llm_for=lambda _u: None, local=Reader("local", available=False),
        claude=Reader("claude", available=False), layout=FakeLayout(resnet()),
    ))
    signup(client, "u1")
    return client


def _seed_text_first_layout_interrupted(c, pdf_bytes: bytes, *, uses=("ask", "learn")) -> str:
    """Create a real `ready` + `text_first` PDF source with readable sections and an unfinished
    layout run (gen=1, no `end` in progress)."""
    r = c.post(
        "/wiki/sources",
        headers=H("u1"),
        files={"file": ("paper.pdf", pdf_bytes)},
        data={"use": "ask"},
    )
    assert r.status_code == 201, r.text
    sid = r.json()["id"]
    pool = c.app.state.services.pool
    with pool.connection() as conn:
        for u in uses:
            if u != "ask":
                store.add_use(conn, "u1", sid, u, now=T0)
        row = store.get_source(conn, "u1", sid)
        assert row is not None and row.status == "ready" and row.text_first is True
        store.bump_run(conn, "u1", sid)
        store.set_progress(conn, "u1", sid, {
            "stage": "parse", "done": 1, "total": 3, "message": "正在解析版面 1/3 页",
        })
    return sid


def test_t06_60_ready_text_first_cancelled_retry_and_reupload_preserve_original(c, monkeypatch):
    """`ready` + `text_first`, layout progress unfinished, workflow CANCELLED.
    - Refresh exposes `can_retry=True` while keeping status `ready` and text readable.
    - Clicking retry preserves original source & text, re-runs layout without deleting original.
    - Double-clicking retry does NOT launch duplicate runs.
    - Normal completed `ready` source is NOT retryable."""
    pdf = make_pdf("ttt")
    sid = _seed_text_first_layout_interrupted(c, pdf)
    runs = c.app.state.services.sources
    started_before = list(runs.started)

    statuses = {workflow_id("u1", sid, 1): "CANCELLED"}
    monkeypatch.setattr(dbos_app, "launched", lambda: True)
    monkeypatch.setattr(dbos_app, "workflow_status", lambda wid: statuses.get(wid))

    # Refresh: readable text preserved, retry explicitly available
    detail = c.get(f"/wiki/sources/{sid}", headers=H("u1")).json()
    assert detail["status"] == "ready"
    assert detail["can_retry"] is True
    assert len(detail["sections"]) > 0
    assert c.get(f"/wiki/sources/{sid}/file", headers=H("u1")).content == pdf

    # Prevent inline run from finishing immediately so we can test double-click while gen=2 is active
    orig_start = runs.start
    launched_jobs = []

    def deferred_start(job):
        launched_jobs.append(job)
        wid = workflow_id(job.user_id, job.source_id, job.gen)
        statuses[wid] = "ENQUEUED"
        runs.started.append(wid)
        return wid

    monkeypatch.setattr(runs, "start", deferred_start)

    # First retry click: preserves original, starts gen=2
    r1 = c.post(f"/wiki/sources/{sid}/retry", headers=H("u1"))
    assert r1.status_code == 202, r1.text
    assert r1.json()["id"] == sid
    assert r1.json()["status"] == "ready"
    assert len(launched_jobs) == 1 and launched_jobs[0].gen == 2

    # Second immediate retry click (double-click): MUST NOT launch a duplicate run
    r2 = c.post(f"/wiki/sources/{sid}/retry", headers=H("u1"))
    assert r2.status_code in (202, 409)
    assert len(launched_jobs) == 1
    assert len(runs.started) == len(started_before) + 1

    # Now actually execute gen=2 to finish layout, verify text_first becomes False and ready-done is NOT retryable
    monkeypatch.setattr(runs, "start", orig_start)
    orig_start(launched_jobs[0])
    statuses[workflow_id("u1", sid, 2)] = "SUCCESS"
    after = c.get(f"/wiki/sources/{sid}", headers=H("u1")).json()
    assert after["status"] == "ready" and after["can_retry"] is False
    assert c.post(f"/wiki/sources/{sid}/retry", headers=H("u1")).status_code == 409


def test_t06_60_same_content_reupload_resumes_cancelled_layout_without_duplicate(c, monkeypatch):
    """same-content re-upload (without use and with supplement) on a `ready` + `text_first`
    source whose layout workflow was cancelled resumes layout while preserving the original."""
    pdf = make_pdf("ttt")
    sid = _seed_text_first_layout_interrupted(c, pdf)
    runs = c.app.state.services.sources
    statuses = {workflow_id("u1", sid, 1): "CANCELLED"}
    monkeypatch.setattr(dbos_app, "launched", lambda: True)
    monkeypatch.setattr(dbos_app, "workflow_status", lambda wid: statuses.get(wid))

    launched = []

    def deferred_start(job):
        launched.append(job)
        wid = workflow_id(job.user_id, job.source_id, job.gen)
        statuses[wid] = "ENQUEUED"
        runs.started.append(wid)
        return wid

    monkeypatch.setattr(runs, "start", deferred_start)

    # Re-upload same bytes with no use -> preserves source_id and starts layout gen=2 once
    r1 = c.post("/wiki/sources", headers=H("u1"), files={"file": ("paper.pdf", pdf)})
    assert r1.status_code == 200, r1.text
    assert r1.json()["id"] == sid and r1.json()["status"] == "ready"
    assert len(launched) == 1 and launched[0].gen == 2

    # Second re-upload while gen=2 is active -> ZERO duplicate runs
    r2 = c.post("/wiki/sources", headers=H("u1"), files={"file": ("paper.pdf", pdf)},
                data={"use": "supplement"})
    assert r2.status_code == 200
    assert len(launched) == 1


def test_t06_60_control_active_layout_retry_attaches_and_does_not_start_second(c, monkeypatch):
    """#60 control: same `ready` + `text_first`, layout unfinished, workflow ACTUALLY running.
    Retrying attaches/reports the active run and launches ZERO second workflows."""
    pdf = make_pdf("ttt")
    sid = _seed_text_first_layout_interrupted(c, pdf)
    runs = c.app.state.services.sources
    started_before = list(runs.started)

    statuses = {workflow_id("u1", sid, 1): "PENDING"}
    monkeypatch.setattr(dbos_app, "launched", lambda: True)
    monkeypatch.setattr(dbos_app, "workflow_status", lambda wid: statuses.get(wid))

    detail = c.get(f"/wiki/sources/{sid}", headers=H("u1")).json()
    assert detail["status"] == "ready" and detail["can_retry"] is False

    r = c.post(f"/wiki/sources/{sid}/retry", headers=H("u1"))
    assert r.status_code == 202, r.text
    assert r.json()["id"] == sid and r.json()["can_retry"] is False
    assert r.json()["note"]
    assert runs.started == started_before
    with c.app.state.services.pool.connection() as conn:
        assert store.get_source(conn, "u1", sid).run_gen == 1


def test_t06_transient_status_query_error_distinguished_from_terminated(c, monkeypatch):
    """Row 4: transient status query error reports `unknown` cleanly, does NOT falsely mark
    retryable or re-parse; once status query recovers, cancelled layout becomes retryable."""
    pdf = make_pdf("ttt")
    sid = _seed_text_first_layout_interrupted(c, pdf)
    runs = c.app.state.services.sources
    started_before = list(runs.started)

    def boom(_wid):
        raise ConnectionError("dbos query timeout")

    monkeypatch.setattr(dbos_app, "launched", lambda: True)
    monkeypatch.setattr(dbos_app, "workflow_status", boom)

    detail = c.get(f"/wiki/sources/{sid}", headers=H("u1")).json()
    assert detail["status"] == "ready"
    assert detail["can_retry"] is False
    assert detail["note"]

    retry_res = c.post(f"/wiki/sources/{sid}/retry", headers=H("u1"))
    assert retry_res.status_code == 503
    assert runs.started == started_before

    reupload_res = c.post("/wiki/sources", headers=H("u1"), files={"file": ("paper.pdf", pdf)})
    assert reupload_res.status_code == 200
    assert runs.started == started_before

    # Dependency recovers -> now reports CANCELLED -> retry works once
    statuses = {workflow_id("u1", sid, 1): "CANCELLED"}
    monkeypatch.setattr(dbos_app, "workflow_status", lambda wid: statuses.get(wid))
    recovered = c.get(f"/wiki/sources/{sid}", headers=H("u1")).json()
    assert recovered["can_retry"] is True
    assert c.post(f"/wiki/sources/{sid}/retry", headers=H("u1")).status_code == 202
    assert len(runs.started) == len(started_before) + 1


def test_t06_61_durable_runtime_restart_twice_starts_unsubmitted_reading_once(
    services, db_url, pool, monkeypatch
):
    """real DurableRuntime startup order with a `reading` row whose workflow was never
    submitted. Restarting twice MUST start run_gen=0 at most once (not mark it failed first)."""
    from evowiki.service.deps import page_deps
    from tests.runtime.helpers import make_user

    make_user(pool, "u1")
    with pool.connection() as conn:
        store.insert_source(
            conn,
            SourceRow(
                source_id="unsub1", user_id="u1", kind="text", title="待导入",
                sha256="unsub1", bytes=4, pages=None, status="reading", error=None,
                unreadable_pages=(), toc_mode=None, progress={}, origin=None,
                created_at=T0, updated_at=T0, deleted_at=None,
            ),
            b"# hi\n\nbody",
            "text/plain",
        )

    started_wids: list[str] = []
    from evowiki.sources.runs import DbosSourceRuns

    orig_start = DbosSourceRuns.start

    def spy_start(self, job):
        wid = orig_start(self, job)
        started_wids.append(wid)
        return wid

    monkeypatch.setattr(DbosSourceRuns, "start", spy_start)

    for _ in range(2):
        rt = DurableRuntime(db_url, executor_id="test")
        rt.sources = import_deps(services)
        try:
            rt.start(page_deps(services))
        finally:
            rt.stop()

    assert started_wids == ["source:u1:unsub1"]
    with pool.connection() as conn:
        row = store.get_source(conn, "u1", "unsub1")
    assert row is not None and row.run_gen == 0 and row.status != "failed"


def test_t06_parser_unavailable_and_recovery_in_await_materials(pool, monkeypatch):
    """Row 4: when layout parser is unavailable (or availability check throws), assistant wait
    reports a clear reason and does not loop/re-parse; once parser recovers, layout runs once."""
    from itertools import count

    from evowiki.service.wiring.page_wiring import assistant_await_materials
    from evowiki.sources.importer import ImportDeps
    from tests.runtime.helpers import make_user
    from tests.sources.test_importer import NOW, add_source
    from tests.sources.test_importer_vision import go

    make_user(pool, "u1")
    add_source(pool, "p1", make_pdf("ttt"))

    class FlakyLayout(FakeLayout):
        def __init__(self, doc):
            super().__init__(doc)
            self.mode = "raise"

        def available(self):
            if self.mode == "raise":
                raise RuntimeError("worker socket closed")
            return self.mode == "ok"

    layout = FlakyLayout(resnet())
    ids = count(1)
    deps = ImportDeps(
        pool=pool, embedder=None, llm_for=lambda _u: None,
        local=Reader("local", available=False), claude=Reader("claude", available=False),
        assistant_sees_images=lambda _u: False, clock=lambda: NOW,
        new_id=lambda: f"id{next(ids)}",
        layout=layout,
    )
    # Initial ask-mode import -> ready + text_first
    go(deps, "p1", mode="ask")
    runs = InlineSourceRuns(deps)
    svc = SimpleNamespace(pool=pool, sources=runs)

    # 1. Parser availability check raises -> does NOT crash, does NOT start layout, reports reason
    lines: list[str] = []
    assistant_await_materials(svc, layout, "u1", ["p1"], True, lines.append)
    assert runs.started == []
    assert any("版面解析" in line for line in lines)

    # 2. Parser returns False -> does NOT start layout
    layout.mode = "down"
    assistant_await_materials(svc, layout, "u1", ["p1"], True, None)
    assert runs.started == []

    # 3. Parser recovers -> parses once and clears text_first
    layout.mode = "ok"
    assistant_await_materials(svc, layout, "u1", ["p1"], True, None)
    assert len(runs.started) == 1
    with pool.connection() as conn:
        assert store.get_source(conn, "u1", "p1").text_first is False


def test_t06_61_unresumable_reading_becomes_retryable_and_retry_resubmits(c, monkeypatch):
    """when an unsubmitted `reading` source cannot be auto-resumed on startup, it becomes
    explicitly retryable (`can_retry=True`) and `POST /retry` actually re-submits it."""
    from evowiki.sources.uses import start_unstarted

    pool = c.app.state.services.pool
    with pool.connection() as conn:
        store.insert_source(
            conn,
            SourceRow(
                source_id="cant_resume", user_id="u1", kind="text", title="卡住的资料",
                sha256="cant_resume", bytes=12, pages=None, status="reading", error=None,
                unreadable_pages=(), toc_mode=None, progress={}, origin=None,
                created_at=T0, updated_at=T0, deleted_at=None,
            ),
            b"# hi\n\nbody",
            "text/plain",
        )

    class BrokenStartRuns:
        def exists(self, user_id, source_id, gen):
            return False

        def start(self, job):
            raise RuntimeError("broker down")

        def start_later(self, job):
            raise RuntimeError("broker down")

    assert start_unstarted(pool, BrokenStartRuns()) == 0
    detail = c.get("/wiki/sources/cant_resume", headers=H("u1")).json()
    assert detail["status"] == "failed" and detail["can_retry"] is True

    r = c.post("/wiki/sources/cant_resume/retry", headers=H("u1"))
    assert r.status_code == 202, r.text
    assert "source:u1:cant_resume:1" in c.app.state.services.sources.started
    after = c.get("/wiki/sources/cant_resume", headers=H("u1")).json()
    assert after["status"] == "ready" and after["can_retry"] is False
