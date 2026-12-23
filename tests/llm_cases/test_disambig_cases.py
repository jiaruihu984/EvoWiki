"""goals.disambiguate (disambig@v1, src/evowiki/goals/disambig.py) offline cases, fakes only.

Information flow & invariants:
- Empty items or items with no blocking candidates return `{}` with zero LLM calls.
- Non-empty items execute ONE batched `generator` call with `purpose == "goals.disambiguate"`
  (which routes to the `planner` Area), capping candidates per node to `TOP_K_CANDIDATES` and
  carrying cross-domain homonym protection.
- Every returned `existing_id` is validated strictly against BOTH that item's own candidate set
  AND `live_ids`; unknown, cross-item, stale/deleted, or missing decisions fail closed to `"new"`.
"""

from __future__ import annotations

from evowiki.goals.disambig import (
    DISAMBIG_PURPOSE,
    TOP_K_CANDIDATES,
    CandidateNode,
    PendingNode,
    _DisambigBatchOut,
    _RawDecision,
    disambiguate_batch,
)


def _llm(reply: _DisambigBatchOut):
    calls: list[tuple[str, str, str]] = []

    def call(role, purpose, prompt, schema, *, params=None):
        calls.append((role, purpose, prompt))
        assert schema is _DisambigBatchOut
        return reply

    call.calls = calls  # type: ignore[attr-defined]
    return call


def test_empty_or_no_candidates_makes_zero_llm_calls():
    assert DISAMBIG_PURPOSE == "goals.disambiguate"
    llm = _llm(_DisambigBatchOut())
    assert disambiguate_batch(llm, goal="Java 并发", items=(), live_ids=("c1",)) == {}
    p = PendingNode(key="k1", name="锁", definition="线程互斥锁", goal_context="Java 并发")
    assert disambiguate_batch(llm, goal="Java 并发", items=((p, ()),), live_ids=("c1",)) == {}
    assert llm.calls == []


def test_disambiguate_batch_reuses_valid_live_candidate_and_caps_top_k():
    p1 = PendingNode(key="k1", name="互斥锁", definition="线程同步互斥", goal_context="Java 并发")
    p2 = PendingNode(key="k2", name="繁殖", definition="斗鱼繁殖", goal_context="养斗鱼")
    cands1 = tuple(
        CandidateNode(id=f"c{i}", name=f"锁_{i}", definition="线程互斥", goal_context="并发编程")
        for i in range(TOP_K_CANDIDATES + 2)
    )
    cands2 = (CandidateNode(id="c_shrimp", name="繁殖", definition="黑壳虾繁殖", goal_context="黑壳虾"),)
    llm = _llm(
        _DisambigBatchOut(
            decisions=[
                _RawDecision(key="k1", decision="c0", reason="同一并发概念"),
                _RawDecision(key="k2", decision="NEW", reason="不同生物对象"),
            ]
        )
    )

    out = disambiguate_batch(
        llm,
        goal="Java 并发",
        items=((p1, cands1), (p2, cands2)),
        live_ids=("c0", "c1", "c2", "c_shrimp"),
    )
    assert len(llm.calls) == 1
    role, purpose, prompt = llm.calls[0]
    assert role == "generator" and purpose == "goals.disambiguate"
    assert "跨目标同名劫持" in prompt
    assert f"c{TOP_K_CANDIDATES}" not in prompt  # capped to TOP_K_CANDIDATES
    assert out["k1"].action == "reuse" and out["k1"].existing_id == "c0"
    assert out["k2"].action == "new" and out["k2"].existing_id is None


def test_invalid_cross_item_stale_and_missing_decisions_fail_closed_to_new():
    p1 = PendingNode(key="k1", name="A")
    p2 = PendingNode(key="k2", name="B")
    p3 = PendingNode(key="k3", name="C")
    p4 = PendingNode(key="k4", name="D")
    items = (
        (p1, (CandidateNode(id="c1", name="A"),)),
        (p2, (CandidateNode(id="c2", name="B"),)),
        (p3, (CandidateNode(id="c_deleted", name="C"),)),
        (p4, (CandidateNode(id="c4", name="D"),)),
    )
    llm = _llm(
        _DisambigBatchOut(
            decisions=[
                _RawDecision(key="k1", decision="c_hallucinated", reason="编造"),
                _RawDecision(key="k2", decision="c1", reason="跨项 id"),
                _RawDecision(key="k3", decision="c_deleted", reason="已删节点"),
                # k4 omitted
            ]
        )
    )

    out = disambiguate_batch(llm, goal="图论", items=items, live_ids=("c1", "c2", "c4"))
    assert all(d.action == "new" and d.existing_id is None for d in out.values())
    assert "invalid_candidate_id_fallback_new" in out["k1"].reason
    assert "invalid_candidate_id_fallback_new" in out["k2"].reason
    assert "stale_or_deleted_node_fallback_new" in out["k3"].reason
    assert out["k4"].reason == "missing_decision_fallback_new"
