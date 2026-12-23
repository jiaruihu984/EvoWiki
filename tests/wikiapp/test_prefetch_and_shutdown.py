"""C6 permanent regression tests (R-12, R-13, R-14):
- R-12: Slow prefetch coalescing without duplicate LLM calls, bounded wait -> recoverable
  `PrefetchInProgress` (WikiConflict), plus failure & cancellation fallback.
- R-13: Commit coordination with `cancel_all` / `cancel_user` / `account_gen_fn` across
  `repo.load`, active `repo.commit`, and `WikiConflict` retry loops.
- R-14: Unified foreground/background page-fit context fingerprint including node `definition`
  with bumped version (`page-fit-ctx@v6`), covering cached and in-flight definition changes.
"""

from __future__ import annotations

import threading
import time

import pytest

from evowiki.goals.page_fit import PageFit, _FitOut
from evowiki.goals.regions import MapNode
from evowiki.nodes.model import NodeGraph, NodeRec, Relation
from evowiki.wikiapp.events import (
    ConceptName,
    ConceptsNamed,
    GoalMapSaved,
    GraphSaved,
    PageSaved,
    WikiEvent,
)
from evowiki.wikiapp.goal.planning import _reused_page, enter_region
from evowiki.wikiapp.node_state import FIT_CONTEXT_VERSION, fit_current, fit_key
from evowiki.wikiapp.page_fit_prefetch import (
    DEFAULT_JOIN_TIMEOUT,
    PageFitPrefetcher,
    PrefetchInProgress,
    prefetch_key,
)
from evowiki.wikiapp.page_version import page_text_fingerprint
from evowiki.wikiapp.repo import Commit, MemoryRepo, WikiConflict
from tests.wikiapp.test_page_fit_and_prefetch import (
    NOW,
    _FakeGateway,
    _FakeWork,
    _IdGen,
    _map,
    _multi_node_repo,
    _written,
)


def _ok_fit() -> _FitOut:
    return _FitOut.model_validate(
        {
            "same_answer": True,
            "definition": {"fits": True},
            "scope": {"fits": True},
            "examples": {"fits": True},
            "steps": {"fits": True},
            "own_object": {"fits": True},
            "remaining": "all",
            "why": "fit",
        }
    )


def _enter_region_repo(*, definition: str = "") -> MemoryRepo:
    repo = MemoryRepo(["u1"])
    g = NodeGraph(
        nodes=(
            NodeRec(id="r1", name="主块"),
            NodeRec(id="c1", name="知识点_1", definition=definition),
        ),
        relations=(Relation(kind="part_of", src="c1", dst="r1", source="intake"),),
    )
    pg1 = _written("pg1", title="页面_1", goal="其他目标 · 知识点_1", tgt="c1")
    other = _map(
        "m-other", "其他目标", MapNode(id="c1", kind="concept", name="知识点_1", page_id="pg1")
    )
    fish = _map("m-fish", "孔雀鱼", MapNode(id="r1", kind="region", name="主块"))
    repo.commit(
        repo.load("u1"),
        Commit(
            wiki=[
                WikiEvent(event_id="s1", ts=NOW, body=GraphSaved(graph=g, action="goal_nodes")),
                WikiEvent(
                    event_id="s2",
                    ts=NOW,
                    body=ConceptsNamed(
                        names=(
                            ConceptName(concept_id="r1", name="主块", atomic=False),
                            ConceptName(concept_id="c1", name="知识点_1", atomic=True),
                        )
                    ),
                ),
                WikiEvent(event_id="s3", ts=NOW, body=PageSaved(record=pg1, action="created")),
                WikiEvent(event_id="s4", ts=NOW, body=GoalMapSaved(record=other, action="planned")),
                WikiEvent(event_id="s5", ts=NOW, body=GoalMapSaved(record=fish, action="planned")),
            ]
        ),
    )
    return repo


# ---- R-12: bounded wait + coalescing without duplicate model calls ----


def test_r12_slow_prefetch_coalesces_within_bounded_timeout():
    """Slow background prefetch (>5s would previously time out) coalesces cleanly onto 1 call."""
    assert DEFAULT_JOIN_TIMEOUT >= 15.0
    repo = _enter_region_repo()
    started = threading.Event()
    proceed = threading.Event()

    def slow_fit(role, req, schema):
        started.set()
        proceed.wait(timeout=5.0)
        return _ok_fit()

    gw = _FakeGateway(slow_fit)
    pf = PageFitPrefetcher(max_workers=2, enabled=True, join_timeout=2.0)
    ids = _IdGen()
    try:
        exp = enter_region(repo, gw, "u1", "m-fish", "r1", now=NOW, new_id=ids, prefetcher=pf)
        assert exp.map_id == "m-fish"
        assert started.wait(timeout=3.0)

        timer = threading.Timer(0.15, proceed.set)
        timer.start()
        opened = enter_region(repo, gw, "u1", "m-fish", "c1", now=NOW, new_id=ids, prefetcher=pf)
        timer.join()
        assert opened.page_id == "pg1"
        assert opened.calls == 0
        assert gw.calls == 1
    finally:
        proceed.set()
        pf.shutdown(wait=True)


def test_r12_timeout_returns_recoverable_in_progress_without_duplicate_llm_call():
    """When bounded wait expires while prefetch is still running, foreground raises recoverable
    `PrefetchInProgress` (WikiConflict) with 0 duplicate LLM calls; retry reuses cached result."""
    repo = _enter_region_repo()
    started = threading.Event()
    proceed = threading.Event()

    def very_slow_fit(role, req, schema):
        started.set()
        proceed.wait(timeout=5.0)
        return _ok_fit()

    gw = _FakeGateway(very_slow_fit)
    pf = PageFitPrefetcher(max_workers=2, enabled=True, join_timeout=0.05)
    ids = _IdGen()
    try:
        exp = enter_region(repo, gw, "u1", "m-fish", "r1", now=NOW, new_id=ids, prefetcher=pf)
        assert exp.map_id == "m-fish"
        assert started.wait(timeout=3.0)

        t0 = time.monotonic()
        with pytest.raises(PrefetchInProgress) as exc_info:
            enter_region(repo, gw, "u1", "m-fish", "c1", now=NOW, new_id=ids, prefetcher=pf)
        elapsed = time.monotonic() - t0
        assert isinstance(exc_info.value, WikiConflict)
        assert exc_info.value.error_code == "prefetch_in_progress"
        assert elapsed < 1.0  # bounded wait returned promptly
        assert gw.calls == 1  # NO duplicate LLM call launched!

        # Background prefetch finishes and commits -> subsequent retry hits cache with 0 calls
        proceed.set()
        deadline = time.monotonic() + 3.0
        while pf.inflight_count() > 0 and time.monotonic() < deadline:
            time.sleep(0.01)

        opened = enter_region(repo, gw, "u1", "m-fish", "c1", now=NOW, new_id=ids, prefetcher=pf)
        assert opened.page_id == "pg1"
        assert opened.calls == 0
        assert gw.calls == 1
    finally:
        proceed.set()
        pf.shutdown(wait=True)


def test_r12_background_failure_falls_back_cleanly_to_foreground():
    """When background prefetch fails, foreground wakes up and succeeds on demand."""
    repo = _enter_region_repo()
    started = threading.Event()
    proceed = threading.Event()

    def fail_then_ok(role, req, schema):
        if gw.calls == 1:
            started.set()
            proceed.wait(timeout=5.0)
            raise RuntimeError("transient provider error")
        return _ok_fit()

    gw = _FakeGateway(fail_then_ok)
    pf = PageFitPrefetcher(max_workers=2, enabled=True, join_timeout=5.0)
    ids = _IdGen()
    try:
        enter_region(repo, gw, "u1", "m-fish", "r1", now=NOW, new_id=ids, prefetcher=pf)
        assert started.wait(timeout=3.0)

        timer = threading.Timer(0.05, proceed.set)
        timer.start()
        opened = enter_region(repo, gw, "u1", "m-fish", "c1", now=NOW, new_id=ids, prefetcher=pf)
        timer.join()
        assert opened.page_id == "pg1"
        assert opened.calls == 1
        assert gw.calls == 2
    finally:
        proceed.set()
        pf.shutdown(wait=True)


def test_r12_cancel_while_waiting_wakes_foreground_promptly_and_falls_back():
    """Cancelling an in-flight prefetch while foreground is waiting wakes foreground immediately
    (without blocking for the full join_timeout) and allows clean foreground fallback."""
    repo = _enter_region_repo()
    started = threading.Event()
    release_bg = threading.Event()

    def block_first_ok_second(role, req, schema):
        if gw.calls == 1:
            started.set()
            release_bg.wait(timeout=5.0)
        return _ok_fit()

    gw = _FakeGateway(block_first_ok_second)
    pf = PageFitPrefetcher(max_workers=2, enabled=True, join_timeout=10.0)
    ids = _IdGen()
    try:
        enter_region(repo, gw, "u1", "m-fish", "r1", now=NOW, new_id=ids, prefetcher=pf)
        assert started.wait(timeout=3.0)

        timer = threading.Timer(0.05, pf.cancel_all)
        timer.start()
        t0 = time.monotonic()
        opened = enter_region(repo, gw, "u1", "m-fish", "c1", now=NOW, new_id=ids, prefetcher=pf)
        elapsed = time.monotonic() - t0
        timer.join()
        assert elapsed < 2.0  # did NOT wait for the 10s join_timeout
        assert opened.page_id == "pg1"
        assert opened.calls == 1
        assert gw.calls == 2
    finally:
        release_bg.set()
        pf.shutdown(wait=True)


# ---- R-13: commit vs cancel_all / cancel_user / account switch coordination ----


def test_r13_cancel_all_during_repo_load_prevents_commit(monkeypatch):
    """Ported repro: cancel_all() inside repo.load() after LLM finishes prevents stale commit."""
    repo, mid, nids = _multi_node_repo(1)
    pf = PageFitPrefetcher()
    real_load = repo.load

    def wrapped_load(uid):
        snapshot = real_load(uid)
        if gw.calls:
            pf.cancel_all()
        return snapshot

    gw = _FakeGateway(lambda *a: _ok_fit())
    monkeypatch.setattr(repo, "load", wrapped_load)
    try:
        outcome = pf.schedule_for_nodes(
            repo, gw, "u1", mid, nids, now_fn=lambda: NOW, new_id=_IdGen()
        )[0].result(timeout=4.0)
        assert outcome.discarded_reason == "cancelled_before_commit"
        assert outcome.committed_pages == ()
        assert not real_load("u1").state.page_fits
    finally:
        pf.shutdown(wait=True)


def test_r13_cancel_all_during_conflict_retry_prevents_second_commit(monkeypatch):
    """During a WikiConflict retry loop, cancel_all() (reload) stops any subsequent retry commit."""
    repo, mid, nids = _multi_node_repo(1)
    pf = PageFitPrefetcher()
    real_commit = repo.commit
    commit_attempts = [0]
    in_conflict_commit = threading.Event()
    allow_conflict_return = threading.Event()

    def wrapped_commit(snap, commit):
        commit_attempts[0] += 1
        if commit_attempts[0] == 1:
            in_conflict_commit.set()
            allow_conflict_return.wait(timeout=5.0)
            raise WikiConflict("concurrent sibling write")
        return real_commit(snap, commit)

    gw = _FakeGateway(lambda *a: _ok_fit())
    monkeypatch.setattr(repo, "commit", wrapped_commit)
    try:
        fut = pf.schedule_for_nodes(
            repo, gw, "u1", mid, nids, now_fn=lambda: NOW, new_id=_IdGen()
        )[0]
        assert in_conflict_commit.wait(timeout=3.0)

        cancel_done = threading.Event()

        def do_cancel():
            pf.cancel_all()
            cancel_done.set()

        t = threading.Thread(target=do_cancel)
        t.start()
        # cancel_all must wait for the in-progress commit attempt to finish before returning
        time.sleep(0.05)
        assert not cancel_done.is_set()

        allow_conflict_return.set()
        t.join(timeout=3.0)
        assert cancel_done.is_set()

        outcome = fut.result(timeout=4.0)
        assert outcome.discarded_reason == "cancelled_before_commit"
        assert outcome.committed_pages == ()
        assert commit_attempts[0] == 1  # ZERO retries started after cancel_all!
        assert not repo.load("u1").state.page_fits
    finally:
        allow_conflict_return.set()
        pf.shutdown(wait=True)


def test_r13_account_switch_during_conflict_retry_aborts_commit(monkeypatch):
    """Account generation bump during a WikiConflict retry aborts before the retry commits."""
    repo, mid, nids = _multi_node_repo(1)
    pf = PageFitPrefetcher()
    real_commit = repo.commit
    gen = [1]
    commit_attempts = [0]

    def wrapped_commit(snap, commit):
        commit_attempts[0] += 1
        if commit_attempts[0] == 1:
            gen[0] = 2  # Account switched mid-conflict!
            raise WikiConflict("conflict")
        return real_commit(snap, commit)

    gw = _FakeGateway(lambda *a: _ok_fit())
    monkeypatch.setattr(repo, "commit", wrapped_commit)
    try:
        outcome = pf.schedule_for_nodes(
            repo,
            gw,
            "u1",
            mid,
            nids,
            now_fn=lambda: NOW,
            new_id=_IdGen(),
            account_gen_fn=lambda: gen[0],
        )[0].result(timeout=4.0)
        assert outcome.discarded_reason == "account_switched_before_commit"
        assert outcome.committed_pages == ()
        assert commit_attempts[0] == 1
        assert not repo.load("u1").state.page_fits
    finally:
        pf.shutdown(wait=True)


# ---- R-14: unified context fingerprint including node definition ----


def test_r14_definition_change_invalidates_cached_fit_and_v5_cache():
    """Ported repro + v5 invalidation: changing ONLY node definition invalidates `fit_current`,
    and an older context fingerprint are also invalidated by the bumped v6 fingerprint."""
    repo, mid, nids = _multi_node_repo(1)

    def define(text: str) -> None:
        g = NodeGraph(nodes=(NodeRec(id="c1", name="Knowledge", definition=text),))
        repo.commit(
            repo.load("u1"),
            Commit(
                wiki=[
                    WikiEvent(
                        event_id=f"def-{text}",
                        ts=NOW,
                        body=GraphSaved(graph=g, action="goal_nodes"),
                    )
                ]
            ),
        )

    define("first definition")
    gw = _FakeGateway(lambda *a: _ok_fit())
    pf = PageFitPrefetcher()
    try:
        outcome = pf.schedule_for_nodes(
            repo, gw, "u1", mid, nids, now_fn=lambda: NOW, new_id=_IdGen()
        )[0].result(timeout=4.0)
        assert outcome.committed_pages == ("pg1",)

        state1 = repo.load("u1").state
        m1 = state1.maps[mid]
        c1 = m1.node("c1")
        assert c1 is not None
        cached_fit = next(iter(state1.page_fits.values()))
        assert fit_current(state1, m1, c1, cached_fit) is True
        assert cached_fit.context == fit_key(m1, c1, state1)
        assert FIT_CONTEXT_VERSION == "page-fit-ctx@v6"

        # Foreground _reused_page hits the prefetched cache with 0 LLM calls (unified fingerprint!)
        w_fg = _FakeWork(
            state1,
            lambda *a, **k: (_ for _ in ()).throw(AssertionError("should reuse prefetched cache")),
        )
        assert _reused_page(w_fg, m1, c1) == "pg1"

        # Legacy v5 context hash (without definition) is invalidated cleanly
        v5_ctx = "0123456789abcdef"
        legacy_v5_fit = PageFit(
            map_id=m1.map_id,
            node_id=c1.id,
            page_id="pg1",
            page_version=page_text_fingerprint(state1.pages["pg1"]),
            context=v5_ctx,
            verdict="full",
        )
        assert fit_current(state1, m1, c1, legacy_v5_fit) is False

        # Changing ONLY node definition invalidates fit_current and forces fresh prefetch_key
        define("different definition")
        state2 = repo.load("u1").state
        assert state2.graph.node("c1").definition == "different definition"
        m2 = state2.maps[mid]
        c2 = m2.node("c1")
        assert c2 is not None
        assert fit_key(m2, c2, state2) != fit_key(m1, c1, state1)
        assert fit_current(state2, m2, c2, cached_fit) is False
        assert prefetch_key("u1", state2, m2, c2) is not None
    finally:
        pf.shutdown(wait=True)


def test_r14_inflight_definition_change_discards_before_commit():
    """Changing ONLY a node's definition while prefetch is in flight discards the stale result."""
    repo, mid, nids = _multi_node_repo(1)

    def define(text: str) -> None:
        g = NodeGraph(nodes=(NodeRec(id="c1", name="Knowledge", definition=text),))
        repo.commit(
            repo.load("u1"),
            Commit(
                wiki=[
                    WikiEvent(
                        event_id=f"def-{text}",
                        ts=NOW,
                        body=GraphSaved(graph=g, action="goal_nodes"),
                    )
                ]
            ),
        )

    define("initial definition")
    started = threading.Event()
    proceed = threading.Event()

    def gated_fit(role, req, schema):
        started.set()
        proceed.wait(timeout=5.0)
        return _ok_fit()

    gw = _FakeGateway(gated_fit)
    pf = PageFitPrefetcher(max_workers=1, enabled=True)
    try:
        fut = pf.schedule_for_nodes(
            repo, gw, "u1", mid, nids, now_fn=lambda: NOW, new_id=_IdGen()
        )[0]
        assert started.wait(timeout=3.0)

        # Mutate ONLY c1's definition while LLM is running
        define("updated definition mid-flight")
        proceed.set()

        outcome = fut.result(timeout=4.0)
        assert outcome.discarded_reason == "context_changed_before_commit"
        assert outcome.committed_pages == ()
        assert not repo.load("u1").state.page_fits
    finally:
        proceed.set()
        pf.shutdown(wait=True)


@pytest.mark.parametrize("reload", [True, False])
def test_reload_before_schedule(monkeypatch, reload):
    from types import SimpleNamespace

    from evowiki.service import routes_graph as routes
    from evowiki.service import routes_wiki as wiki

    repo = _enter_region_repo()
    gw = _FakeGateway(lambda *_: _ok_fit())
    pf = PageFitPrefetcher(max_workers=1, enabled=True)
    svc = SimpleNamespace(
        gateway=gw, page_fit_prefetcher=pf, clock=lambda: NOW, new_id=_IdGen(), pool=None,
        memory_files=None, assistant=None,
    )
    monkeypatch.setattr(wiki, "PgRepo", lambda _: repo)
    monkeypatch.setattr(routes, "_draft_out", lambda s, u, res: res)
    commit = repo.commit
    history = []

    def save(*args, **kw):
        out = commit(*args, **kw)
        if not history and reload:
            pf.cancel_all()
            svc.gateway = None
            pf.cancel_all()
            history.append(gw.calls)
        return out

    monkeypatch.setattr(repo, "commit", save)
    futures = []
    real = pf.schedule_for_nodes

    def capture(*a, **kw):
        result = real(*a, **kw)
        futures.extend(result)
        return result

    monkeypatch.setattr(pf, "schedule_for_nodes", capture)
    try:
        routes.post_enter_region("m-fish", "r1", svc, "u1")
        for future in futures:
            future.result(timeout=5)
        assert len(futures) == (0 if reload else 1)
        assert gw.calls == (0 if reload else 1)
    finally:
        pf.shutdown()
