"""The page writer over HTTP and Postgres (migration 0022): organize written by the deep agent itself
(single writer), the explicit whole-page rewrite (202 + background run, latest job), assets with their
CSP / sandbox headers, the per-page limit setting."""

import pytest
from fastapi.testclient import TestClient

from evowiki.deep.contracts import AssetMeta, RefineJobOut
from evowiki.deep.render import ASSET_CSP
from evowiki.deep.store import PgAssetStore, PgJobStore
from evowiki.service.app import create_app
from evowiki.wikiapp.refine_service import DeepService
from evowiki.wikiapp.refine_spec import WikiSpecSource
from evowiki.wikiapp.repo import PgRepo
from evowiki.wikiapp.wiki_schemas import PageOut, SettingsIO
from tests.deep.fakes import DeepScript, FakeChecker, library, simple_round
from tests.runtime.helpers import T0
from tests.service.conftest import H, parse_sse
from tests.service.test_wiki_api import new_page, organize, organized_page
from tests.wikiapp.script import Script
from tests.wikiapp.test_organize import OUTLINE, add_page


@pytest.fixture
def wiki(services, client):
    script = Script()
    services.gateway = script.gateway()
    return client, script


@pytest.fixture
def deep(services, pool):
    ds = DeepScript()
    services.deep = DeepService(repo=PgRepo(pool), jobs=PgJobStore(pool),
                                assets=PgAssetStore(pool), specs=WikiSpecSource(PgRepo(pool)),
                                checker=FakeChecker(), llm=ds.llm(), clock=lambda: T0,
                                new_id=services.new_id, library=library())
    return ds


def plain_page(wiki, services) -> str:
    """An organized page (written by the scripted page writer of the fixture)."""
    return organized_page(wiki)


def test_post_refine_runs_in_the_background_and_serves_the_asset(wiki, services, deep):
    client, _ = wiki
    pid = plain_page(wiki, services)
    deep.plan().write(*simple_round(with_interactive=True))
    r = client.post(f"/wiki/pages/{pid}/refine", headers=H("u1"))
    assert r.status_code == 202, r.text
    started = RefineJobOut.model_validate(r.json())
    assert started.job.stage == "queued" and started.job.trigger == "user"

    r = client.get(f"/wiki/pages/{pid}/refine", headers=H("u1"))
    out = RefineJobOut.model_validate(r.json())
    assert out.job.job_id == started.job.job_id and out.job.stage == "done", out.job
    [meta] = out.assets
    assert meta.interactive_id == "pair-demo" and meta.check.ok

    r = client.get(f"/wiki/assets/{meta.asset_id}", headers=H("u1"))
    assert r.status_code == 200 and r.text.startswith("<!doctype html>")
    assert r.headers["content-type"].startswith("text/html")
    assert r.headers["content-security-policy"] == ASSET_CSP
    assert "sandbox allow-scripts" in ASSET_CSP and "connect-src 'none'" in ASSET_CSP
    assert r.headers["x-content-type-options"] == "nosniff"
    r = client.get(f"/wiki/assets/{meta.asset_id}/meta", headers=H("u1"))
    assert AssetMeta.model_validate(r.json()) == meta
    assert client.get(f"/wiki/assets/{meta.asset_id}", headers=H("u2")).status_code == 404
    assert client.get("/wiki/assets/ia_nope", headers=H("u1")).status_code == 404

    page = PageOut.model_validate(client.post(f"/wiki/pages/{pid}/open", headers=H("u1")).json())
    assert page.writer.model == "anthropic:claude-sonnet-5-5"
    body = next(s for s in page.sections if s.id == "s2").body
    assert f"asset: {meta.asset_id}\nkind: html" in body


def test_a_run_that_does_not_start_ends_its_queued_job_failed(wiki, services, deep):
    client, _ = wiki
    pid = plain_page(wiki, services)

    class Broken:
        store = services.runs.store

        def start(self, *a, **k):
            raise RuntimeError("DBOS is not launched")

    services.runs = Broken()
    with pytest.raises(RuntimeError, match="not launched"):
        TestClient(create_app(services), raise_server_exceptions=True, base_url="http://127.0.0.1").post(
            f"/wiki/pages/{pid}/refine", headers=H("u1"))
    out = RefineJobOut.model_validate(client.get(f"/wiki/pages/{pid}/refine",
                                                 headers=H("u1")).json())
    assert out.job.stage == "failed" and out.job.failure == "internal"
    assert services.deep.running("u1", pid) is None        # does not block the next refine


def test_refine_errors(wiki, services, deep):
    client, _ = wiki
    pid = plain_page(wiki, services)
    assert client.post("/wiki/pages/nope/refine", headers=H("u1")).status_code == 404
    assert client.get("/wiki/pages/nope/refine", headers=H("u1")).status_code == 404
    empty = RefineJobOut.model_validate(client.get(f"/wiki/pages/{pid}/refine",
                                                   headers=H("u1")).json())
    assert empty.job is None
    unorganized = add_page(PgRepo(services.pool), services.new_id)
    assert client.post(f"/wiki/pages/{unorganized}/refine", headers=H("u1")).status_code == 409
    services.deep = None
    assert client.post(f"/wiki/pages/{pid}/refine", headers=H("u1")).status_code == 503


def test_organize_is_written_by_the_deep_agent_and_streamed(wiki, services, deep):
    """No fake writer: the route builds the page writer from the deep service; every section
    streams as the agent writes it, then the page is committed once with its writer mark."""
    from tests.deep.fakes import finish, section, turn
    client, _ = wiki
    services.page_writing = None
    pid = new_page(wiki)
    deep.plan(outline=OUTLINE).write(
        turn(section("s1", role="organizer", depth="quick", heading="从你会的出发")),
                      turn(section("s2")),
                      turn(section("s3", role="recap", depth="quick", heading="标准差提醒")),
                      turn(finish()))
    events = parse_sse(organize(client, pid).text)
    # one planning event first, then the writer outlines (plan_page) and writes the page
    planning = [d for e, d in events if e == "planning"]
    assert planning and [e for e, _ in events[:len(planning)]] == ["planning"] * len(planning)
    events = events[len(planning):]
    stages = [d["stage"] for e, d in events if e == "stage"]
    assert stages == ["outline", "section_delta", "section_delta", "section_delta"]
    events = [(e, d) for e, d in events if e != "stage"]
    assert [e for e, _ in events] == ["outline", "writer", "section_delta", "section_done",
                                      "section_delta", "section_done", "section_delta",
                                      "section_done", "done"]
    assert events[1][1] == {"model": "anthropic:claude-sonnet-5-5", "fallback": False, "reason": ""}
    assert [d["section_id"] for e, d in events if e == "section_delta"] == ["s1", "s2", "s3"]
    done = events[-1][1]
    assert "refine_queued" not in done and done["model"] == "anthropic:claude-sonnet-5-5"
    assert done["cost_usd"] > 0 and not done["fallback"]
    page = PageOut.model_validate(client.post(f"/wiki/pages/{pid}/open", headers=H("u1")).json())
    assert page.writer.cost_usd == done["cost_usd"] and page.writer.fallback_reason is None
    assert next(x for x in page.sections if x.id == "s2").body == "s2 精修正文：先从印章讲起。"
    assert client.get(f"/wiki/pages/{pid}/refine", headers=H("u1")).json()["job"] is None
    assert deep.pending() == {}


def test_page_limit_setting_round_trip(wiki):
    client, _ = wiki
    new_page(wiki)
    got = SettingsIO.model_validate(client.get("/wiki/settings", headers=H("u1")).json())
    assert got.page_limit_usd is None                          # no per-page cap by default
    r = client.put("/wiki/settings", headers=H("u1"), json={"page_limit_usd": 1.0})
    assert SettingsIO.model_validate(r.json()).page_limit_usd == 1.0
    r = client.put("/wiki/settings", headers=H("u1"), json={"review_per_day": 7})
    assert SettingsIO.model_validate(r.json()).page_limit_usd == 1.0   # kept
    r = client.put("/wiki/settings", headers=H("u1"), json={"refine": {"auto": "all"}})
    assert r.status_code == 422                                        # an old field: refused
    r = client.put("/wiki/settings", headers=H("u1"), json={"page_limit_usd": 9})
    assert r.status_code == 200 and SettingsIO.model_validate(r.json()).page_limit_usd == 9   # no upper bound
    r = client.put("/wiki/settings", headers=H("u1"), json={"page_limit_usd": 0.01})
    assert r.status_code == 422


def test_an_evoui_block_asset_is_json_or_its_harness_page(wiki, services, deep):
    from tests.deep.test_evoui_parity import BASE
    from tests.deep.test_service import _block_round
    client, _ = wiki
    pid = plain_page(wiki, services)
    deep.plan().write(*_block_round())
    assert client.post(f"/wiki/pages/{pid}/refine", headers=H("u1")).status_code == 202
    out = RefineJobOut.model_validate(client.get(f"/wiki/pages/{pid}/refine", headers=H("u1")).json())
    [meta] = out.assets
    assert meta.kind == "evoui" and meta.interactive_id == "proj"

    r = client.get(f"/wiki/assets/{meta.asset_id}", headers=H("u1"))         # Pg kept the kind
    assert r.status_code == 200 and r.headers["content-type"].startswith("application/json")
    assert r.json()["title"] == BASE["title"]
    r = client.get(f"/wiki/assets/{meta.asset_id}?view=html", headers=H("u1"))
    assert r.headers["content-type"].startswith("text/html") and 'id="evoui-block"' in r.text
    assert r.headers["content-security-policy"] == ASSET_CSP
    page = PageOut.model_validate(client.post(f"/wiki/pages/{pid}/open", headers=H("u1")).json())
    assert "```evoui\n" in next(s for s in page.sections if s.id == "s2").body

    for name, kind in (("evoui.js", "javascript"), ("evoui.css", "text/css"), ("spec.md", "markdown")):
        r = client.get(f"/wiki/evoui/{name}")
        assert r.status_code == 200 and kind in r.headers["content-type"], (name, r.headers)
    assert client.get("/wiki/evoui/secret.py").status_code in (404, 422)     # only the three files


def test_an_image_asset_is_stored_on_postgres_and_served_as_its_base64(wiki, services, deep):
    """Migration 0076: wiki_asset.kind takes "image"; GET /wiki/assets/{id} is the WebP as base64 text."""
    import base64

    from tests.deep.fakes import call, finish, section, turn
    from tests.deep.test_images import FakeImages
    client, _ = wiki
    pid = plain_page(wiki, services)
    services.deep.images = FakeImages()
    deep.plan().write(
        turn(call("find_image", 1, query="human heart", purpose="看清四个腔")),
        turn(section("s2", 1, body="先看图。\n\n{{image:heart}}"),
             call("place_image", 1, candidate="img1", image_id="heart", section_id="s2", alt="心脏剖面")),
        turn(finish()))
    assert client.post(f"/wiki/pages/{pid}/refine", headers=H("u1")).status_code == 202
    out = RefineJobOut.model_validate(client.get(f"/wiki/pages/{pid}/refine", headers=H("u1")).json())
    assert out.job.stage == "done", out.job
    [meta] = out.assets
    assert meta.kind == "image" and meta.interactive_id == "heart"
    r = client.get(f"/wiki/assets/{meta.asset_id}", headers=H("u1"))
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/plain")
    assert base64.b64decode(r.text)[8:12] == b"WEBP"
    page = PageOut.model_validate(client.post(f"/wiki/pages/{pid}/open", headers=H("u1")).json())
    assert f"```evowiki-image\nasset: {meta.asset_id}\n" in next(s for s in page.sections if s.id == "s2").body


def test_a_refine_run_the_startup_sweep_closed_ends_its_job(wiki, services, deep):
    """Its job would otherwise show a running stage and refuse the page's next refine for half an
    hour."""
    from evowiki.service.refine_runs import fail_swept_job
    from evowiki.wikiapp.page_run_store import PageRunRow
    pid = plain_page(wiki, services)
    job = services.deep.start("u1", pid, "user")
    services.deep.jobs.save("u1", job.model_copy(update={"stage": "write"}))
    row = PageRunRow(run_id="run1", user_id="u1", page_id=pid, n=1, kind="refine", origin="background",
                     status="writing", job={"refine": {"job": job.model_dump(mode="json")}},
                     started_at=T0)
    fail_swept_job(services, row)
    assert services.deep.jobs.latest("u1", pid).stage == "failed"
    assert services.deep.running("u1", pid) is None


def test_concurrent_same_page_refine_on_real_postgres_enqueues_once(db_url, app_db_url, pool):
    """TWO independent PG connections race POST /wiki/pages/{id}/refine after both read old
    state. Exactly one succeeds (202), one conflicts (409), enqueue count == 1, live rows == 1,
    and final page body is committed cleanly. Controls: different pages CAN refine concurrently."""
    import threading

    from evowiki.retrieval.embed import HashingEmbedder
    from evowiki.service.deps import Services
    from evowiki.store.db import make_pool
    from evowiki.wikiapp.page_run_store import PgPageRunStore
    from evowiki.wikiapp.page_runs import InlinePageRuns
    from tests.runtime.helpers import FixedClock, seed_runtime
    from tests.service.conftest import Ids
    from tests.wikiapp.fake_writer import writing

    ctx = seed_runtime(pool)
    pool_a = make_pool(app_db_url, min_size=1, max_size=4)
    pool_b = make_pool(app_db_url, min_size=1, max_size=4)
    try:
        enqueued: list[tuple[str, str]] = []
        enq_lock = threading.Lock()
        deferred: list = []

        def make_svc(p, ds, ids):
            def defer(work):
                with enq_lock:
                    deferred.append(work)

            runs = InlinePageRuns(spawn=defer, store=PgPageRunStore(p))
            orig_start = runs.start

            def spy_start(job, deps, *, attach):
                with enq_lock:
                    enqueued.append((job.page_id, job.kind))
                return orig_start(job, deps, attach=attach)

            runs.start = spy_start  # type: ignore[method-assign]
            sc = Script()
            svc = Services(
                enable_lab=True, pool=p, ctx=ctx, clock=FixedClock(T0),
                embedder=HashingEmbedder(), gateway=sc.gateway(), new_id=ids,
                runs=runs, page_writing=writing(PgRepo(p)))
            svc.deep = DeepService(
                repo=PgRepo(p), jobs=PgJobStore(p), assets=PgAssetStore(p),
                specs=WikiSpecSource(PgRepo(p)), checker=FakeChecker(), llm=ds.llm(),
                clock=lambda: T0, new_id=ids, library=library())
            return svc, sc

        ds_a, ds_b = DeepScript(), DeepScript()
        # Separate id prefixes so neither collides on job_id
        ids_a, ids_b = Ids(), Ids()
        ids_b.n = 500
        svc_a, sc_a = make_svc(pool_a, ds_a, ids_a)
        svc_b, _ = make_svc(pool_b, ds_b, ids_b)
        client_a = TestClient(create_app(svc_a), base_url="http://127.0.0.1")
        client_b = TestClient(create_app(svc_b), base_url="http://127.0.0.1")

        # Create two organized pages p1 and p2
        svc_setup = Services(
            enable_lab=True, pool=pool, ctx=ctx, clock=FixedClock(T0),
            embedder=HashingEmbedder(), gateway=sc_a.gateway(), new_id=ids_a,
            runs=InlinePageRuns(store=PgPageRunStore(pool)), page_writing=writing(PgRepo(pool), sc_a))
        client_setup = TestClient(create_app(svc_setup), base_url="http://127.0.0.1")
        p1 = organized_page((client_setup, sc_a))
        p2 = add_page(PgRepo(pool), ids_a)
        from tests.wikiapp.test_organize import script_page
        script_page(sc_a)
        assert parse_sse(organize(client_setup, p2).text)[-1][0] == "done"

        # Force both connections to read old state (`running()` -> None) before synchronizing at barrier
        barrier = threading.Barrier(2)
        orig_a = svc_a.deep.running
        orig_b = svc_b.deep.running

        def barrier_running(orig):
            def wrapped(uid, page_id):
                res = orig(uid, page_id)
                if page_id == p1:
                    barrier.wait(timeout=5)
                return res
            return wrapped

        svc_a.deep.running = barrier_running(orig_a)  # type: ignore[method-assign]
        svc_b.deep.running = barrier_running(orig_b)  # type: ignore[method-assign]

        ds_a.plan().write(*simple_round(with_interactive=False))
        ds_b.plan().write(*simple_round(with_interactive=False))

        responses: list[tuple[str, int]] = []

        def fire(tag, c):
            r = c.post(f"/wiki/pages/{p1}/refine", headers=H("u1"))
            responses.append((tag, r.status_code))

        t1 = threading.Thread(target=fire, args=("a", client_a))
        t2 = threading.Thread(target=fire, args=("b", client_b))
        t1.start()
        t2.start()
        t1.join(timeout=10)
        t2.join(timeout=10)

        codes = sorted(code for _, code in responses)
        assert codes == [202, 409], f"expected [202, 409], got {responses}"
        assert len([x for x in enqueued if x[0] == p1]) == 1
        store = PgPageRunStore(pool)
        live_p1 = [r for r in store.live_of("u1") if r.page_id == p1]
        assert len(live_p1) == 1
        with pool.connection() as conn:
            cnt = conn.execute(
                "select count(distinct job_id) as c from refine_job where user_id = %s and page_id = %s",
                ("u1", p1)).fetchone()["c"]
        assert cnt == 1

        # Control: different page p2 CAN refine concurrently while p1 is live
        r_p2 = client_a.post(f"/wiki/pages/{p2}/refine", headers=H("u1"))
        assert r_p2.status_code == 202, r_p2.text
        live_pages = {r.page_id for r in store.live_of("u1")}
        assert live_pages == {p1, p2}

        # Run p1's deferred refine to completion and check final page body
        deferred[0]()
        page = PageOut.model_validate(client_setup.post(f"/wiki/pages/{p1}/open", headers=H("u1")).json())
        assert "精修正文" in next(s for s in page.sections if s.id == "s2").body
    finally:
        pool_a.close()
        pool_b.close()


def test_cancel_queued_refine_settles_both_prevents_late_writeback_and_allows_retry(wiki, services, deep):
    """cancelling a queued refine must settle BOTH page_run and refine_job so immediate retry
    works; double-click stop is safe; late worker writeback from old job cannot overwrite new job
    or double-bill."""
    from evowiki.wikiapp.page_run_store import PgPageRunStore
    from evowiki.wikiapp.page_runs import InlinePageRuns

    client, _ = wiki
    pid = plain_page(wiki, services)
    deferred: list = []
    services.runs = InlinePageRuns(spawn=deferred.append, store=PgPageRunStore(services.pool))

    # 1. Start refine rf_1 (queued, not yet executed)
    r1 = client.post(f"/wiki/pages/{pid}/refine", headers=H("u1"))
    assert r1.status_code == 202, r1.text
    job1 = RefineJobOut.model_validate(r1.json()).job
    assert job1 is not None and job1.stage == "queued"
    [run1] = [r for r in services.runs.store.live_of("u1") if r.page_id == pid]

    # 2. Cancel queued refine -> 204, BOTH page_run and refine_job settled
    rc = client.post(f"/wiki/pages/{pid}/run/cancel", headers=H("u1"))
    assert rc.status_code == 204, rc.text
    row1 = services.runs.store.get(run1.run_id)
    assert row1.status == "failed" and row1.failure == "cancelled" and row1.discarded_at is not None
    after_cancel = RefineJobOut.model_validate(client.get(f"/wiki/pages/{pid}/refine", headers=H("u1")).json()).job
    assert after_cancel is not None and after_cancel.job_id == job1.job_id
    assert after_cancel.stage == "cancelled" and after_cancel.failure == "cancelled"
    assert services.deep.running("u1", pid) is None

    # 3. Double-click stop -> 404 (idempotent)
    assert client.post(f"/wiki/pages/{pid}/run/cancel", headers=H("u1")).status_code == 404

    # 4. Immediate retry succeeds (202) and opens job2
    deep.plan().write(*simple_round(with_interactive=False))
    r2 = client.post(f"/wiki/pages/{pid}/refine", headers=H("u1"))
    assert r2.status_code == 202, r2.text
    job2 = RefineJobOut.model_validate(r2.json()).job
    assert job2 is not None and job2.job_id != job1.job_id

    # 5. Late worker writeback from cancelled job1 MUST NOT overwrite job2 or spend LLM calls
    services.deep.jobs.save("u1", job1.model_copy(update={"stage": "write"}))
    assert services.deep.jobs.latest("u1", pid).job_id == job2.job_id
    assert services.deep.jobs.get("u1", job1.job_id).stage == "cancelled"
    # Running old job1 directly via durable_copy must exit without spending LLM calls
    res_old = services.deep.durable_copy(page_run_id=run1.run_id).run("u1", job1)
    assert res_old.job.stage == "cancelled"
    assert deep.pending() != {}  # job2's scripted LLM responses were NOT consumed by old job1!

    # 6. Drain deferred queue: old run1 skips, new run2 completes and commits cleanly
    while deferred:
        deferred.pop(0)()
    final = RefineJobOut.model_validate(client.get(f"/wiki/pages/{pid}/refine", headers=H("u1")).json()).job
    assert final is not None and final.job_id == job2.job_id and final.stage == "done"
    assert deep.pending() == {}


def test_cancel_unconfirmed_dbos_reports_cancelling_then_sweep_settles(wiki, services, deep, monkeypatch):
    """if DBOS cancellation is not yet confirmed terminated (timeout / still PENDING),
    cancel route reports 202 cancelling instead of fake 204, fences commits, and later sweep
    settles both page_run and refine_job once DBOS confirms termination."""
    from types import SimpleNamespace

    from dbos import DBOS

    from evowiki.agent import dbos_app
    from evowiki.service.refine_runs import fail_swept_job
    from evowiki.wikiapp.page_run_store import PgPageRunStore
    from evowiki.wikiapp.page_runs import DbosPageRuns

    client, _ = wiki
    pid = plain_page(wiki, services)
    store = PgPageRunStore(services.pool)
    dbos_runs = DbosPageRuns(store, clock=services.clock)
    services.runs = dbos_runs

    # Stub DBOS launch + enqueue
    class FakeQueue:
        def enqueue(self, *a, **k):
            pass

    monkeypatch.setattr(dbos_app, "launched", lambda: True)
    monkeypatch.setattr(dbos_app, "app_version", lambda: "t")
    monkeypatch.setattr("evowiki.wikiapp.page_runs.page_queue", lambda: FakeQueue())

    r1 = client.post(f"/wiki/pages/{pid}/refine", headers=H("u1"))
    assert r1.status_code == 202, r1.text
    job1 = RefineJobOut.model_validate(r1.json()).job
    [run1] = [r for r in store.live_of("u1") if r.page_id == pid]

    # DBOS cancel fails with timeout -> cancellation NOT confirmed terminated
    wf_state = {"status": "PENDING"}

    def fake_get_status(wf_id):
        assert wf_id == run1.run_id
        return SimpleNamespace(status=wf_state["status"], app_version="t")

    def fail_cancel(wf_id):
        raise TimeoutError("dbos cancel timed out")

    monkeypatch.setattr(DBOS, "get_workflow_status", fake_get_status)
    monkeypatch.setattr(DBOS, "cancel_workflow", fail_cancel)

    rc = client.post(f"/wiki/pages/{pid}/run/cancel", headers=H("u1"))
    assert rc.status_code == 202, rc.text
    assert rc.json()["status"] == "cancelling"
    # Commit is fenced (discarded_at set), but row stays writing until termination confirmed
    row = store.get(run1.run_id)
    assert row.discarded_at is not None and row.status == "writing"
    # Refine job is NOT falsely completed yet (prevents concurrent retry double-billing)
    assert services.deep.jobs.get("u1", job1.job_id).stage == "queued"

    # Now DBOS confirms CANCELLED; restart sweep settles BOTH page_run and refine_job
    wf_state["status"] = "CANCELLED"
    assert dbos_runs.sweep(on_closed=lambda r: fail_swept_job(services, r)) == 1
    row_after = store.get(run1.run_id)
    assert row_after.status == "failed" and row_after.failure == "cancelled"
    assert services.deep.jobs.get("u1", job1.job_id).stage == "cancelled"
    assert services.deep.running("u1", pid) is None
    # Immediate retry now succeeds
    r2 = client.post(f"/wiki/pages/{pid}/refine", headers=H("u1"))
    assert r2.status_code == 202, r2.text


def test_grace_skipped_refine_rechecked_unblocks_hand_edit_and_retry(wiki, services, deep, monkeypatch):
    """refine row committed before crash (no DBOS workflow). Restart sweep at +20s skips it
    within 60s grace; once clock passes grace, scheduled recheck closes both page_run and
    refine_job, unblocking hand-edit and new refine without another server restart."""
    from datetime import timedelta

    from dbos import DBOS

    from evowiki.agent import dbos_app
    from evowiki.service.refine_runs import fail_swept_job
    from evowiki.wikiapp.page_run_store import PgPageRunStore
    from evowiki.wikiapp.page_runs import DbosPageRuns, PageJob, RefineArgs, _row_args

    client, _ = wiki
    pid = plain_page(wiki, services)
    store = PgPageRunStore(services.pool)
    clock_now = [T0]
    scheduled: list[object] = []

    class FakeTimer:
        def __init__(self, delay, fn):
            self.delay, self.fn = delay, fn
            scheduled.append(self)

        def start(self):
            pass

        def cancel(self):
            pass

    dbos_runs = DbosPageRuns(store, clock=lambda: clock_now[0], scheduler=FakeTimer)
    services.runs = dbos_runs
    services.clock = lambda: clock_now[0]
    services.deep.clock = lambda: clock_now[0]

    # Crash right after refine_job + page_run committed, BEFORE DBOS enqueue
    job = services.deep.start("u1", pid, "user")
    pjob = PageJob(kind="refine", user_id="u1", page_id=pid, now=T0, origin="background",
                   refine=RefineArgs(job=job.model_dump(mode="json")))
    row, _ = store.open_run(attach=False, **_row_args(pjob))

    monkeypatch.setattr(dbos_app, "app_version", lambda: "t")
    monkeypatch.setattr(DBOS, "get_workflow_status", lambda _wf: None)

    # Restart 20s later: within grace -> skipped, recheck scheduled
    clock_now[0] = T0 + timedelta(seconds=20)
    assert dbos_runs.sweep(on_closed=lambda r: fail_swept_job(services, r)) == 0
    assert store.get(row.run_id).status == "writing"
    assert len(scheduled) == 1

    # Advance clock past grace (65s) and run the scheduled recheck
    clock_now[0] = T0 + timedelta(seconds=65)
    scheduled[0].fn()
    assert store.get(row.run_id).status == "failed"
    assert services.deep.jobs.get("u1", job.job_id).stage == "failed"
    assert services.deep.running("u1", pid) is None

    # Hand-edit is no longer blocked by the dead refine row
    page = PageOut.model_validate(client.post(f"/wiki/pages/{pid}/open", headers=H("u1")).json())
    s2 = next(s for s in page.sections if s.id == "s2")
    edited_body = s2.body + "\n手改笔记"
    he = client.post(f"/wiki/pages/{pid}/hand-edit", headers=H("u1"), json={
        "sections": [{"section_id": "s2", "heading": s2.heading, "body": edited_body,
                      "note_body": edited_body, "fingerprint": s2.fingerprint}],
        "summary": "补充手改笔记"})
    assert he.status_code == 200, he.text
