"""G6.2 verification: `page_fit` 3-tier funnel (<=2 LLM calls for 5+ candidates, <=1 on coarse reject,
0 calls <20ms on cache/prefetch hit), v5 cache key/title/trash/archive invalidation, and bounded
single-flight coalesced `PageFitPrefetcher` (max_workers<=3, account-gen & mid-flight edit guards)."""

from __future__ import annotations

import hashlib
import threading
import time
from datetime import UTC, datetime

from evowiki.goals.contracts import OutlineSection, PageOutline, SectionRole, SectionText
from evowiki.goals.fold import Page
from evowiki.goals.page_fit import (
    FIT_VERSION,
    PageFit,
    PageFitCoarseOut,
    _FitOut,
)
from evowiki.goals.regions import GoalMap, MapNode
from evowiki.llm.models import LLMCall
from evowiki.wikiapp.events import GoalMapSaved, PageRecord, PageSaved, PageSummaryCard, WikiEvent
from evowiki.wikiapp.goal.planning import _reused_page
from evowiki.wikiapp.node_state import fit_current, fit_key
from evowiki.wikiapp.page_fit_prefetch import PageFitPrefetcher, prefetch_key
from evowiki.wikiapp.page_version import page_text_fingerprint, summary_content_version
from evowiki.wikiapp.repo import Commit, MemoryRepo
from evowiki.wikiapp.state import WikiState

NOW = datetime(2026, 12, 21, 12, 0, tzinfo=UTC)
NOW_ISO = NOW.isoformat()


def _written(pid: str, *, title: str = "鱼缸选择", goal: str = "黑壳虾 · 鱼缸选择",
             tgt: str = "c11", body: str = "黑壳虾需要22度恒温与细沙底床",
             with_card: bool = True) -> PageRecord:
    o = PageOutline(
        page_id=pid, goal=goal, concepts=(tgt,), targets=(tgt,),
        sections=(OutlineSection(id="s1", heading="核心要点", role=SectionRole.EXPLAIN),),
    )
    page = Page(
        outline=o, states={},
        texts={"s1": SectionText(section_id="s1", cache_key="k", body=body)},
        snapshot={},
    )
    rec = PageRecord(
        page_id=pid, title=title, goal=goal, concepts=(tgt,), targets=(tgt,),
        created_at=NOW, page=page,
    )
    if with_card:
        card = PageSummaryCard(
            summary=f"面向{goal.split(' · ')[0]}的{title}摘要：{body[:40]}",
            content_version=summary_content_version(rec),
            covered_concepts=(tgt,),
            section_count=1,
            generated_at=NOW,
            source="finish",
        )
        rec = rec.model_copy(update={"summary_card": card})
    return rec


def _map(map_id: str, goal: str, *nodes: MapNode, title: str = "") -> GoalMap:
    return GoalMap(map_id=map_id, goal=goal, title=title or goal, created_at=NOW_ISO, nodes=nodes)


class _FakeWork:
    def __init__(self, state: WikiState, llm_fn) -> None:
        self.state = state
        self._llm = llm_fn
        self.saved: list[PageFit] = []

    def llm(self):
        return self._llm

    def add(self, body) -> None:
        pf: PageFit = body.record
        self.saved.append(pf)
        self.state = self.state.model_copy(
            update={"page_fits": {**self.state.page_fits, f"{pf.map_id}:{pf.node_id}:{pf.page_id}": pf}}
        )


def _five_candidate_state() -> tuple[WikiState, GoalMap, MapNode]:
    point = MapNode(id="c11", kind="concept", name="鱼缸选择", parent="r1", scope="养孔雀鱼选多大的缸")
    fish = _map("m-fish", "孔雀鱼", MapNode(id="r1", kind="region", name="鱼缸"), point)
    pages: dict[str, PageRecord] = {}
    maps: dict[str, GoalMap] = {"m-fish": fish}
    order: list[str] = []
    for i in range(1, 6):
        pid = f"pg{i}"
        order.append(pid)
        rec = _written(
            pid,
            title=f"鱼缸选择_{i}",
            goal=f"生物{i} · 鱼缸选择",
            body=f"生物{i}的鱼缸尺寸与过滤系统详解",
            with_card=(i <= 3),  # Mix carded + legacy un-carded (deterministic fallback)
        )
        pages[pid] = rec
        maps[f"m-o{i}"] = _map(
            f"m-o{i}", f"生物{i}",
            MapNode(id="c11", kind="concept", name="鱼缸选择", page_id=pid),
        )
    state = WikiState(maps=maps, map_order=tuple(maps), pages=pages, page_order=tuple(order))
    return state, fish, point


def test_five_candidates_cold_funnel_uses_at_most_2_calls_and_warm_cache_uses_0_calls():
    """5 uncached candidates -> 1 Listwise coarse screen + 1 full-text judge = 2 calls total.
    Second open -> 0 LLM calls and < 20ms latency."""
    state, fish, point = _five_candidate_state()
    calls: list[tuple[str, str]] = []

    def fake_llm(role, purpose, prompt, schema, **kw):
        calls.append((role, purpose))
        if schema is PageFitCoarseOut:
            # Verify both carded and deterministic-fallback summaries reached coarse screen
            assert "pg1" in prompt and "pg5" in prompt
            return PageFitCoarseOut(best_page_id="pg3", confidence="high", reason="pg3 最贴合")
        assert schema is _FitOut
        return _FitOut.model_validate({
            "same_answer": True,
            "definition": {"fits": True},
            "scope": {"fits": True},
            "examples": {"fits": True},
            "steps": {"fits": True},
            "own_object": {"fits": True},
            "remaining": "all",
            "why": "通用选缸方法完全适用",
        })

    w = _FakeWork(state, fake_llm)
    chosen = _reused_page(w, fish, point)
    assert chosen == "pg3"
    assert len(calls) == 2
    assert calls[0][1] == "goals.page_fit.coarse"
    assert calls[1][1] == "goals.page_fit"
    assert len(w.saved) == 5  # 4 coarse-rejected + 1 full-judged cached

    # Warm hit: 0 LLM calls and < 20ms
    t0 = time.perf_counter()
    chosen2 = _reused_page(w, fish, point)
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    assert chosen2 == "pg3"
    assert len(calls) == 2
    assert elapsed_ms < 20.0


def test_five_candidates_coarse_reject_all_uses_only_1_call_zero_full_text():
    """When coarse screen returns best_page_id=None, total LLM calls == 1 (no full-text reads)."""
    state, fish, point = _five_candidate_state()
    calls: list[str] = []

    def fake_llm(role, purpose, prompt, schema, **kw):
        calls.append(purpose)
        assert schema is PageFitCoarseOut
        return PageFitCoarseOut(best_page_id=None, confidence="none", reason="均针对其他物种")

    w = _FakeWork(state, fake_llm)
    assert _reused_page(w, fish, point) is None
    assert calls == ["goals.page_fit.coarse"]
    # Reopen on unchanged state -> 0 LLM calls
    assert _reused_page(w, fish, point) is None
    assert calls == ["goals.page_fit.coarse"]


def test_fit_version_v5_and_title_goal_trash_invalidation():
    """Legacy v4 PageFit, page title rename, goal title rename, and trashed page all invalidate."""
    assert FIT_VERSION == "page-fit@v5"
    state, fish, point = _five_candidate_state()
    pg = state.pages["pg1"]
    ver = page_text_fingerprint(pg)
    ctx = fit_key(fish, point)

    valid_fit = PageFit(
        map_id=fish.map_id, node_id=point.id, page_id="pg1",
        page_version=ver, context=ctx, verdict="full",
    )
    assert fit_current(state, fish, point, valid_fit) is True

    # Legacy v4 context hash is conservatively invalidated
    v4_ctx = hashlib.blake2b(
        "\n".join(("page-fit@v4", fish.title or fish.goal, point.name, point.scope, *fish.limits)).encode(),
        digest_size=8,
    ).hexdigest()
    legacy_fit = valid_fit.model_copy(update={"context": v4_ctx})
    assert fit_current(state, fish, point, legacy_fit) is False

    # Page title rename invalidates page_text_fingerprint
    renamed_page = pg.model_copy(update={"title": "改名后的鱼缸指南"})
    renamed_state = state.model_copy(update={"pages": {**state.pages, "pg1": renamed_page}})
    assert page_text_fingerprint(renamed_page) != ver
    assert fit_current(renamed_state, fish, point, valid_fit) is False

    # Goal title rename invalidates fit_key
    renamed_goal = fish.model_copy(update={"title": "热带观赏鱼"})
    assert fit_key(renamed_goal, point) != ctx
    assert fit_current(state, renamed_goal, point, valid_fit) is False

    # Trashed page invalidates fit_current
    trashed_state = state.model_copy(update={"trashed_pages": frozenset({"pg1"})})
    assert fit_current(trashed_state, fish, point, valid_fit) is False


class _FakeGateway:
    """Thread-safe scripted Gateway-compatible stub for PageFitPrefetcher tests."""

    metered = False

    def __init__(self, handler) -> None:
        self._handler = handler
        self.calls = 0
        self.cost = 0.0
        self._lock = threading.Lock()
        self.active = 0
        self.peak_active = 0

    def call(self, role, request, schema):
        with self._lock:
            self.calls += 1
            self.active += 1
            self.peak_active = max(self.peak_active, self.active)
        try:
            out = self._handler(role, request, schema)
            c = LLMCall(
                id=f"c-{self.calls}", input_hash="h", purpose=request.purpose,
                prompt_version=request.prompt_version, subject=request.subject,
                provider="fake", model="m", model_version=None, params={},
                raw_output="", parsed_output=None, cost=0.0, latency=0.01, ts=NOW,
            )
            return out, c
        finally:
            with self._lock:
                self.active -= 1

    def refuse(self, call) -> None:
        pass


class _IdGen:
    def __init__(self) -> None:
        self._n = 0
        self._lock = threading.Lock()

    def __call__(self, prefix: str) -> str:
        with self._lock:
            self._n += 1
            return f"{prefix}-{self._n}"


def _multi_node_repo(node_count: int = 6) -> tuple[MemoryRepo, str, list[str]]:
    repo = MemoryRepo(["u1"])
    nodes = [MapNode(id="r1", kind="region", name="主块")]
    events: list[WikiEvent] = []
    other_nodes: list[MapNode] = []
    node_ids: list[str] = []
    seq = 0
    for i in range(1, node_count + 1):
        cid = f"c{i}"
        pid = f"pg{i}"
        node_ids.append(cid)
        nodes.append(MapNode(id=cid, kind="concept", name=f"知识点_{i}", parent="r1"))
        rec = _written(pid, title=f"页面_{i}", goal=f"其他目标 · 知识点_{i}", tgt=cid)
        seq += 1
        events.append(WikiEvent(event_id=f"seed-{seq}", ts=NOW, body=PageSaved(record=rec, action="created")))
        other_nodes.append(MapNode(id=cid, kind="concept", name=f"知识点_{i}", page_id=pid))
    fish = _map("m-fish", "孔雀鱼", *nodes)
    other = _map("m-other", "其他目标", *other_nodes)
    seq += 1
    events.append(WikiEvent(event_id=f"seed-{seq}", ts=NOW, body=GoalMapSaved(record=other, action="planned")))
    seq += 1
    events.append(WikiEvent(event_id=f"seed-{seq}", ts=NOW, body=GoalMapSaved(record=fish, action="planned")))
    snap = repo.load("u1")
    repo.commit(snap, Commit(wiki=events))
    assert len(repo.load("u1").state.pages) == node_count
    return repo, "m-fish", node_ids


def test_prefetcher_bounds_workers_to_3_coalesces_duplicates_and_respects_disabled_flag():
    """Bounded concurrency <=3, single-flight coalescing, and enabled=False on-demand fallback."""
    repo, mid, nids = _multi_node_repo(6)

    def slow_full(role, req, schema):
        time.sleep(0.04)
        return _FitOut.model_validate({
            "same_answer": True,
            "definition": {"fits": True}, "scope": {"fits": True},
            "examples": {"fits": True}, "steps": {"fits": True},
            "own_object": {"fits": True}, "remaining": "all",
            "why": "fit",
        })

    gw = _FakeGateway(slow_full)
    # Disabled toggle schedules zero work
    disabled = PageFitPrefetcher(max_workers=3, enabled=False)
    assert disabled.schedule_for_nodes(repo, gw, "u1", mid, nids, now_fn=lambda: NOW, new_id=_IdGen()) == []
    assert gw.calls == 0

    # Request max_workers=10 -> hard-clamped to 3!
    pf = PageFitPrefetcher(max_workers=10, enabled=True)
    assert pf.max_workers == 3
    try:
        ids = _IdGen()
        futs1 = pf.schedule_for_nodes(repo, gw, "u1", mid, nids, now_fn=lambda: NOW, new_id=ids)
        # Duplicate concurrent trigger coalesces to the exact same Futures (no duplicate calls!)
        futs2 = pf.schedule_for_nodes(repo, gw, "u1", mid, nids, now_fn=lambda: NOW, new_id=ids)
        assert futs1 == futs2
        outcomes = [f.result(timeout=5.0) for f in futs1]
        assert len(outcomes) == 6
        assert gw.peak_active <= 3
        assert gw.calls == 6  # Exactly 1 call per node, zero duplicates

        # Warm state now has all 6 PageFit entries persisted -> foreground _reused_page = 0 calls!
        warm_state = repo.load("u1").state
        m = warm_state.maps[mid]
        for i, cid in enumerate(nids, 1):
            node = m.node(cid)
            assert node is not None
            assert prefetch_key("u1", warm_state, m, node) is None
            w = _FakeWork(warm_state, lambda *a, **k: (_ for _ in ()).throw(AssertionError("should be cached")))
            t0 = time.perf_counter()
            assert _reused_page(w, m, node) == f"pg{i}"
            assert (time.perf_counter() - t0) * 1000.0 < 20.0
    finally:
        pf.shutdown(wait=True)


def test_prefetcher_discards_late_results_on_account_switch_or_mid_flight_page_edit():
    """Account switch (A->B->A gen bump) or mid-flight page edit/trash prevents stale commit."""
    repo, mid, _nids = _multi_node_repo(2)
    started = threading.Event()
    proceed = threading.Event()
    gen = [1]

    def gated_handler(role, req, schema):
        started.set()
        proceed.wait(timeout=5.0)
        return _FitOut.model_validate({
            "same_answer": True,
            "definition": {"fits": True}, "scope": {"fits": True},
            "examples": {"fits": True}, "steps": {"fits": True},
            "own_object": {"fits": True}, "remaining": "all",
            "why": "fit",
        })

    gw = _FakeGateway(gated_handler)
    pf = PageFitPrefetcher(max_workers=2, enabled=True)
    try:
        # Case 1: Account switches A -> B -> A (generation bumps 1 -> 2) while c1 prefetch is in flight
        futs = pf.schedule_for_nodes(
            repo, gw, "u1", mid, ["c1"],
            now_fn=lambda: NOW, new_id=_IdGen(), account_gen_fn=lambda: gen[0],
        )
        assert started.wait(timeout=3.0)
        gen[0] = 2  # A -> B -> A switch occurred!
        proceed.set()
        outcome = futs[0].result(timeout=5.0)
        assert outcome.discarded_reason == "account_switched_before_commit"
        assert outcome.committed_pages == ()
        assert f"{mid}:c1:pg1" not in repo.load("u1").state.page_fits

        # Case 2: Page pg2 is hand-edited mid-flight -> stale PageFit is discarded, never committed!
        started.clear()
        proceed.clear()
        futs2 = pf.schedule_for_nodes(
            repo, gw, "u1", mid, ["c2"],
            now_fn=lambda: NOW, new_id=_IdGen(), account_gen_fn=lambda: gen[0],
        )
        assert started.wait(timeout=3.0)
        # User hand-edits pg2 while prefetch LLM call is in flight (committed via real WikiEvent)
        cur_snap = repo.load("u1")
        edited_pg2 = _written("pg2", title="页面_2", goal="其他目标 · 知识点_2", tgt="c2",
                              body="用户刚刚手改了正文")
        repo.commit(
            cur_snap,
            Commit(wiki=[WikiEvent(event_id="hand-edit-1", ts=NOW,
                                   body=PageSaved(record=edited_pg2, action="edited"))]),
        )
        proceed.set()
        outcome2 = futs2[0].result(timeout=5.0)
        assert outcome2.discarded_reason == "all_candidates_stale_or_trashed"
        assert outcome2.committed_pages == ()
        assert f"{mid}:c2:pg2" not in repo.load("u1").state.page_fits
    finally:
        pf.shutdown(wait=True)


def test_prefetcher_new_generation_launches_fresh_flight_and_old_cleanup_preserves_new():
    """A->B->A generation bump launches a fresh flight for the new generation without
    coalescing onto gen 1; when gen 1 finishes FIRST it discards safely and NEVER deletes gen 2's
    in-flight entry."""
    repo, mid, _ = _multi_node_repo(2)
    gen1_started = threading.Event()
    gen1_release = threading.Event()
    gen2_started = threading.Event()
    gen2_release = threading.Event()
    call_idx = [0]
    call_lock = threading.Lock()
    gen = [1]

    def handler(role, req, schema):
        with call_lock:
            call_idx[0] += 1
            mine = call_idx[0]
        if mine == 1:
            gen1_started.set()
            gen1_release.wait(timeout=5.0)
        else:
            gen2_started.set()
            gen2_release.wait(timeout=5.0)
        return _FitOut.model_validate({
            "same_answer": True,
            "definition": {"fits": True}, "scope": {"fits": True},
            "examples": {"fits": True}, "steps": {"fits": True},
            "own_object": {"fits": True}, "remaining": "all",
            "why": "fit",
        })

    gw = _FakeGateway(handler)
    pf = PageFitPrefetcher(max_workers=2, enabled=True)
    ids = _IdGen()
    try:
        f1 = pf.schedule_for_nodes(
            repo, gw, "u1", mid, ["c1"],
            now_fn=lambda: NOW, new_id=ids, account_gen_fn=lambda: gen[0],
        )[0]
        assert gen1_started.wait(timeout=3.0)

        # Generation bumps 1 -> 2 while gen 1 is in flight
        gen[0] = 2
        f2 = pf.schedule_for_nodes(
            repo, gw, "u1", mid, ["c1"],
            now_fn=lambda: NOW, new_id=ids, account_gen_fn=lambda: gen[0],
        )[0]
        assert f1 is not f2
        assert gen2_started.wait(timeout=3.0)

        # Gen 1 finishes FIRST -> discards safely and MUST NOT remove gen 2 from _inflight
        gen1_release.set()
        o1 = f1.result(timeout=5.0)
        assert o1.discarded_reason == "account_switched_before_commit"
        assert o1.committed_pages == ()
        assert f"{mid}:c1:pg1" not in repo.load("u1").state.page_fits

        # Duplicate gen 2 submit STILL coalesces onto f2 (proving f1 cleanup didn't delete f2!)
        f2_dup = pf.schedule_for_nodes(
            repo, gw, "u1", mid, ["c1"],
            now_fn=lambda: NOW, new_id=ids, account_gen_fn=lambda: gen[0],
        )[0]
        assert f2_dup is f2
        assert pf.inflight_count() == 1

        # Release gen 2 -> commits cleanly!
        gen2_release.set()
        o2 = f2.result(timeout=5.0)
        assert o2.discarded_reason == ""
        assert o2.committed_pages == ("pg1",)
        assert o2.reused_page_id == "pg1"
        assert f"{mid}:c1:pg1" in repo.load("u1").state.page_fits
        assert pf.inflight_count() == 0
    finally:
        gen1_release.set()
        gen2_release.set()
        pf.shutdown(wait=True)


def test_prefetcher_cancel_user_does_not_coalesce_or_delete_resubmitted_flight():
    """After cancel_user(uid), a resubmitted flight with the same key & gen launches fresh, and
    the cancelled old flight finishing NEVER deletes the new flight's in-flight entry."""
    repo, mid, _ = _multi_node_repo(1)
    f1_started, f1_release = threading.Event(), threading.Event()
    f2_started, f2_release = threading.Event(), threading.Event()
    seq = [0]
    lock = threading.Lock()

    def handler(role, req, schema):
        with lock:
            seq[0] += 1
            mine = seq[0]
        if mine == 1:
            f1_started.set()
            f1_release.wait(timeout=5.0)
        else:
            f2_started.set()
            f2_release.wait(timeout=5.0)
        return _FitOut.model_validate({
            "same_answer": True,
            "definition": {"fits": True}, "scope": {"fits": True},
            "examples": {"fits": True}, "steps": {"fits": True},
            "own_object": {"fits": True}, "remaining": "all",
            "why": "fit",
        })

    gw = _FakeGateway(handler)
    pf = PageFitPrefetcher(max_workers=2, enabled=True)
    ids = _IdGen()
    try:
        f1 = pf.schedule_for_nodes(repo, gw, "u1", mid, ["c1"], now_fn=lambda: NOW, new_id=ids)[0]
        assert f1_started.wait(timeout=3.0)
        pf.cancel_user("u1")

        # Same key & expected_gen=None must NOT coalesce onto cancelled f1!
        f2 = pf.schedule_for_nodes(repo, gw, "u1", mid, ["c1"], now_fn=lambda: NOW, new_id=ids)[0]
        assert f2 is not f1
        assert f2_started.wait(timeout=3.0)

        # Old cancelled flight finishes first -> must NOT remove f2
        f1_release.set()
        o1 = f1.result(timeout=5.0)
        assert o1.discarded_reason == "cancelled_before_commit"
        f2_again = pf.schedule_for_nodes(repo, gw, "u1", mid, ["c1"], now_fn=lambda: NOW, new_id=ids)[0]
        assert f2_again is f2

        f2_release.set()
        o2 = f2.result(timeout=5.0)
        assert o2.discarded_reason == ""
        assert o2.committed_pages == ("pg1",)
    finally:
        f1_release.set()
        f2_release.set()
        pf.shutdown(wait=True)


def test_prefetcher_guards_archived_goal_trashed_page_budget_exceeded_and_disabled_fallback():
    """Archived goal (GoalSettingsSet), trashed page mid-flight, BudgetExceededError, and
    disabled-prefetcher on-demand fallback all behave safely."""
    from evowiki.llm.usage import Account, BudgetExceededError
    from evowiki.wikiapp.events import GoalSettings, GoalSettingsSet, PagesTrashed

    # 1. BudgetExceededError is caught and reported cleanly without crashing
    repo_b, mid_b, _ = _multi_node_repo(1)

    def over_budget(role, req, schema):
        raise BudgetExceededError(Account(user_id="u1", group="planner"), "day", 1.0)

    pf_b = PageFitPrefetcher(max_workers=1, enabled=True)
    try:
        out_b = pf_b.schedule_for_nodes(
            repo_b, _FakeGateway(over_budget), "u1", mid_b, ["c1"],
            now_fn=lambda: NOW, new_id=_IdGen(),
        )[0].result(timeout=5.0)
        assert out_b.discarded_reason == "budget_exceeded"
        assert repo_b.load("u1").state.page_fits == {}
    finally:
        pf_b.shutdown(wait=True)

    # 2. Goal archived mid-flight via GoalSettingsSet -> discarded before commit; pre-archived -> []
    repo_a, mid_a, _ = _multi_node_repo(1)
    started, proceed = threading.Event(), threading.Event()

    def gated(role, req, schema):
        started.set()
        proceed.wait(timeout=5.0)
        return _FitOut.model_validate({
            "same_answer": True,
            "definition": {"fits": True}, "scope": {"fits": True},
            "examples": {"fits": True}, "steps": {"fits": True},
            "own_object": {"fits": True}, "remaining": "all",
            "why": "fit",
        })

    pf_a = PageFitPrefetcher(max_workers=1, enabled=True)
    try:
        fut = pf_a.schedule_for_nodes(
            repo_a, _FakeGateway(gated), "u1", mid_a, ["c1"],
            now_fn=lambda: NOW, new_id=_IdGen(),
        )[0]
        assert started.wait(timeout=3.0)
        snap = repo_a.load("u1")
        repo_a.commit(
            snap,
            Commit(wiki=[WikiEvent(
                event_id="arch-1", ts=NOW,
                body=GoalSettingsSet(settings=GoalSettings(goal_id=mid_a, archived=True)),
            )]),
        )
        proceed.set()
        out_a = fut.result(timeout=5.0)
        assert out_a.discarded_reason == "goal_or_node_gone_before_commit"
        assert repo_a.load("u1").state.page_fits == {}
        # Subsequent schedule on already-archived goal schedules 0 work
        assert pf_a.schedule_for_nodes(
            repo_a, _FakeGateway(gated), "u1", mid_a, ["c1"],
            now_fn=lambda: NOW, new_id=_IdGen(),
        ) == []
    finally:
        proceed.set()
        pf_a.shutdown(wait=True)

    # 3. Trashed page mid-flight -> discarded before commit
    repo_t, mid_t, _ = _multi_node_repo(1)
    started.clear()
    proceed.clear()
    pf_t = PageFitPrefetcher(max_workers=1, enabled=True)
    try:
        fut_t = pf_t.schedule_for_nodes(
            repo_t, _FakeGateway(gated), "u1", mid_t, ["c1"],
            now_fn=lambda: NOW, new_id=_IdGen(),
        )[0]
        assert started.wait(timeout=3.0)
        snap_t = repo_t.load("u1")
        repo_t.commit(
            snap_t,
            Commit(wiki=[WikiEvent(event_id="trash-1", ts=NOW, body=PagesTrashed(page_ids=("pg1",)))]),
        )
        proceed.set()
        out_t = fut_t.result(timeout=5.0)
        assert out_t.discarded_reason == "all_candidates_stale_or_trashed"
        assert repo_t.load("u1").state.page_fits == {}
    finally:
        proceed.set()
        pf_t.shutdown(wait=True)

    # 4. Disabled prefetcher -> 0 background calls; foreground _reused_page falls back on demand
    state, fish, point = _five_candidate_state()
    calls: list[str] = []

    def on_demand_llm(role, purpose, prompt, schema, **kw):
        calls.append(purpose)
        if schema is PageFitCoarseOut:
            return PageFitCoarseOut(best_page_id="pg2", confidence="high", reason="pg2")
        return _FitOut.model_validate({
            "same_answer": True,
            "definition": {"fits": True}, "scope": {"fits": True},
            "examples": {"fits": True}, "steps": {"fits": True},
            "own_object": {"fits": True}, "remaining": "all",
            "why": "fit",
        })

    disabled = PageFitPrefetcher(max_workers=2, enabled=False)
    assert disabled.schedule_for_nodes(repo_b, _FakeGateway(gated), "u1", mid_b, ["c1"],
                                       now_fn=lambda: NOW, new_id=_IdGen()) == []
    w = _FakeWork(state, on_demand_llm)
    assert _reused_page(w, fish, point) == "pg2"
    assert calls == ["goals.page_fit.coarse", "goals.page_fit"]


def test_b7_secondary_candidates_rechecked_after_top1_fails_full_text():
    """B7: Distinguish coarse_unselected vs full_text none vs coarse_rejected:
    - Cold call stays <= 2 calls even when top-1 fails full-text.
    - Subsequent open re-screens remaining coarse_unselected candidates (excluding failed top-1)
      within budget, finds secondary winner `pg2`, and warm reopen hits cache in 0 calls.
    - When secondary coarse screen rejects all remaining, they become coarse_rejected -> 0 calls."""
    state, fish, point = _five_candidate_state()
    coarse_prompts: list[str] = []
    judged_titles: list[str] = []

    def llm_find_secondary(role, purpose, prompt, schema, **kw):
        if schema is PageFitCoarseOut:
            coarse_prompts.append(prompt)
            if len(coarse_prompts) == 1:
                return PageFitCoarseOut(best_page_id="pg3", confidence="medium", reason="先试 pg3")
            # Second screen must NOT include settled full-text-rejected pg3!
            assert "pg3" not in prompt
            assert "pg2" in prompt
            return PageFitCoarseOut(best_page_id="pg2", confidence="high", reason="次选 pg2")
        assert schema is _FitOut
        judged_titles.append(prompt)
        if "鱼缸选择_3" in prompt:
            # Top-1 pg3 fails full-text verification!
            return _FitOut.model_validate({
                "same_answer": False, "remaining": "little", "why": "pg3 实际讲另一种鱼",
            })
        return _FitOut.model_validate({
            "same_answer": True,
            "definition": {"fits": True}, "scope": {"fits": True},
            "examples": {"fits": True}, "steps": {"fits": True},
            "own_object": {"fits": True}, "remaining": "all",
            "why": "pg2 通用适用",
        })

    w = _FakeWork(state, llm_find_secondary)
    # Call 1 (cold): <= 2 calls (1 coarse + 1 full-text on pg3 -> fails)
    assert _reused_page(w, fish, point) is None
    assert len(coarse_prompts) == 1 and len(judged_titles) == 1
    assert w.state.page_fits["m-fish:c11:pg3"].stage == "full_text"
    assert w.state.page_fits["m-fish:c11:pg3"].verdict == "none"
    for other in ("pg1", "pg2", "pg4", "pg5"):
        assert w.state.page_fits[f"m-fish:c11:{other}"].stage == "coarse_unselected"

    # Call 2 (secondary re-check within budget): screens remaining 4, picks pg2, full-text passes!
    assert _reused_page(w, fish, point) == "pg2"
    assert len(coarse_prompts) == 2 and len(judged_titles) == 2
    assert w.state.page_fits["m-fish:c11:pg2"].stage == "full_text"
    assert w.state.page_fits["m-fish:c11:pg2"].verdict == "full"

    # Call 3 (warm hit): 0 LLM calls!
    assert _reused_page(w, fish, point) == "pg2"
    assert len(coarse_prompts) == 2 and len(judged_titles) == 2

    # Separate case: secondary coarse screen rejects all remaining -> becomes coarse_rejected -> 0 calls
    calls_reject: list[str] = []

    def llm_reject_secondary(role, purpose, prompt, schema, **kw):
        calls_reject.append(purpose)
        if schema is PageFitCoarseOut:
            if len(calls_reject) == 1:
                return PageFitCoarseOut(best_page_id="pg3", confidence="medium", reason="试 pg3")
            return PageFitCoarseOut(best_page_id=None, confidence="none", reason="其余均不适用")
        return _FitOut.model_validate({"same_answer": False, "remaining": "little", "why": "不适用"})

    w2 = _FakeWork(state, llm_reject_secondary)
    assert _reused_page(w2, fish, point) is None
    assert calls_reject == ["goals.page_fit.coarse", "goals.page_fit"]
    assert _reused_page(w2, fish, point) is None
    assert calls_reject == ["goals.page_fit.coarse", "goals.page_fit", "goals.page_fit.coarse"]
    for other in ("pg1", "pg2", "pg4", "pg5"):
        assert w2.state.page_fits[f"m-fish:c11:{other}"].stage == "coarse_rejected"
    # Third call: all settled -> 0 additional calls!
    assert _reused_page(w2, fish, point) is None
    assert len(calls_reject) == 3


def test_enter_region_schedules_prefetch_and_foreground_open_coalesces_inflight():
    """Expanding a region via enter_region schedules Tier-2 prefetch for revealed children, and
    opening a child point while its prefetch is in flight coalesces to 1 total LLM call."""
    from evowiki.nodes.model import NodeGraph, NodeRec, Relation
    from evowiki.wikiapp.events import ConceptName, ConceptsNamed, GraphSaved
    from evowiki.wikiapp.goal.planning import enter_region

    repo = MemoryRepo(["u1"])
    g = NodeGraph(
        nodes=(
            NodeRec(id="r1", name="主块"),
            NodeRec(id="c1", name="知识点_1"),
        ),
        relations=(Relation(kind="part_of", src="c1", dst="r1", source="intake"),),
    )
    pg1 = _written("pg1", title="页面_1", goal="其他目标 · 知识点_1", tgt="c1")
    other = _map("m-other", "其他目标", MapNode(id="c1", kind="concept", name="知识点_1", page_id="pg1"))
    fish = _map("m-fish", "孔雀鱼", MapNode(id="r1", kind="region", name="主块"))
    repo.commit(
        repo.load("u1"),
        Commit(wiki=[
            WikiEvent(event_id="s1", ts=NOW, body=GraphSaved(graph=g, action="goal_nodes")),
            WikiEvent(event_id="s2", ts=NOW, body=ConceptsNamed(names=(
                ConceptName(concept_id="r1", name="主块", atomic=False),
                ConceptName(concept_id="c1", name="知识点_1", atomic=True),
            ))),
            WikiEvent(event_id="s3", ts=NOW, body=PageSaved(record=pg1, action="created")),
            WikiEvent(event_id="s4", ts=NOW, body=GoalMapSaved(record=other, action="planned")),
            WikiEvent(event_id="s5", ts=NOW, body=GoalMapSaved(record=fish, action="planned")),
        ]),
    )

    started = threading.Event()
    proceed = threading.Event()

    def slow_fit(role, req, schema):
        started.set()
        proceed.wait(timeout=5.0)
        return _FitOut.model_validate({
            "same_answer": True,
            "definition": {"fits": True}, "scope": {"fits": True},
            "examples": {"fits": True}, "steps": {"fits": True},
            "own_object": {"fits": True}, "remaining": "all",
            "why": "fit",
        })

    gw = _FakeGateway(slow_fit)
    pf = PageFitPrefetcher(max_workers=2, enabled=True)
    ids = _IdGen()
    try:
        # Expanding r1 reveals c1 and automatically schedules background prefetch for c1
        exp = enter_region(repo, gw, "u1", "m-fish", "r1", now=NOW, new_id=ids, prefetcher=pf)
        assert exp.map_id == "m-fish"
        assert started.wait(timeout=3.0)

        # Release prefetch shortly after foreground enter_region starts waiting via join_if_inflight
        timer = threading.Timer(0.05, proceed.set)
        timer.start()
        opened = enter_region(repo, gw, "u1", "m-fish", "c1", now=NOW, new_id=ids, prefetcher=pf)
        timer.join()
        assert opened.page_id == "pg1"
        assert opened.calls == 0  # Reused prefetched cache, 0 foreground LLM calls!
        assert gw.calls == 1      # Single-flight coalesced: 1 total LLM call, zero duplicates!
    finally:
        proceed.set()
        pf.shutdown(wait=True)
