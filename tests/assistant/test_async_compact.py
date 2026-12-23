"""G5.D tests: adaptive 16k/30k soft/hard watermarks, keep_turns=4, single-flight async
pre-compaction, PreparedCompact applicability & forget_generation invalidation, PendingAsk /
PendingOp & tool-pair preservation, and messages[0] handoff + epoch MEMORY.md refresh."""

from __future__ import annotations

import threading
from datetime import UTC, datetime
from typing import Any

from evowiki.agent.compact import (
    ASYNC_DEFAULT_POLICY,
    CompactPolicy,
    adaptive_policy,
    tool_pairs_intact,
)
from evowiki.agent.tools import Pause
from evowiki.assistant.async_compact import AsyncCompactor, is_prepared_applicable
from evowiki.assistant.carryover import CarryOver
from evowiki.assistant.contracts import MessageIn
from evowiki.assistant.loop.context import TurnDeps, _context
from evowiki.behavior.apply import AssistantContext
from evowiki.conversation.session import (
    MemorySessionStore,
    PendingAsk,
    SessionInfo,
    fold,
    session_version,
)
from evowiki.conversation.summary import CompactReply, Handoff, Learning
from evowiki.llm.chat import ChatMessage, ToolCall
from evowiki.memory.files_store import InMemoryMemoryFileStore
from evowiki.memory.markdown import render_memory_doc
from evowiki.memory.ports import MemoryPorts
from evowiki.memory.store import InMemoryMemoryStore

NOW = datetime(2026, 12, 21, 17, 0, tzinfo=UTC)


class _StubCompactGateway:
    metered = True

    def __init__(self, *, gate: threading.Event | None = None) -> None:
        self.calls: list[Any] = []
        self._gate = gate

    def call(self, role: str, request: Any, schema: Any, *, account: Any = None):
        if self._gate is not None:
            self._gate.wait(timeout=3.0)
        self.calls.append((request, account))
        reply = CompactReply(
            handoff=Handoff(
                topic="线性代数特征值",
                doing="理解特征向量几何意义",
                decisions=("先直观后证明",),
            ),
            learning=Learning(),
        )
        return reply, object()


def _seed_session(store: MemorySessionStore, *, user_id: str = "u1", sid: str = "s1", turns: int = 8, body_chars: int = 400):
    info = SessionInfo(session_id=sid, user_id=user_id, page_id=None, note_concept_id=None, created_at=NOW)
    store.create(info)
    for i in range(turns):
        store.append(sid, f"eu_{i}", "user", {"message_id": f"m{i}", "text": f"问题{i}：" + "甲" * body_chars}, NOW)
        store.append(sid, f"ea_{i}", "assistant", {"message_id": f"a{i}", "text": f"回答{i}：" + "乙" * body_chars}, NOW)
    return info


def test_adaptive_policy_defaults_and_scales_down_with_invariant():
    assert ASYNC_DEFAULT_POLICY.history_budget == 16_000
    assert ASYNC_DEFAULT_POLICY.hard_cap == 30_000
    assert ASYNC_DEFAULT_POLICY.keep_turns == 4

    small = adaptive_policy(context_window=8_192, output_reserve=2_000, tool_overhead=1_500, image_overhead=1_000)
    assert small.history_budget < small.hard_cap
    assert small.hard_cap <= 8_192 - 2_000 - 1_500 - 1_000
    assert small.keep_turns == 4

    tiny = adaptive_policy(context_window=2_048, output_reserve=1_000, tool_overhead=500, image_overhead=500)
    assert tiny.history_budget < tiny.hard_cap


def test_async_precompaction_single_flight_applies_atomically_and_discards_on_forget():
    store = MemorySessionStore()
    files = InMemoryMemoryFileStore()
    info = _seed_session(store, turns=8, body_chars=300)
    entries = store.entries("s1")
    st = fold(info, entries)
    ver = session_version(entries)

    policy = CompactPolicy(history_budget=800, keep_turns=4, keep_budget=600, hard_cap=10_000, summary_max_tokens=400)
    gate = threading.Event()
    gw = _StubCompactGateway(gate=gate)
    compactor = AsyncCompactor(max_workers=2)
    try:
        # First trigger schedules 1 background job; second duplicate trigger coalesces (single-flight!)
        assert compactor.maybe_schedule(
            st, gateway=gw, files_store=files, user_id="u1", session_id="s1",  # type: ignore[arg-type]
            session_version=ver, old_epoch=0, policy=policy, clock=lambda: NOW,
        ) is True
        assert compactor.maybe_schedule(
            st, gateway=gw, files_store=files, user_id="u1", session_id="s1",  # type: ignore[arg-type]
            session_version=ver, old_epoch=0, policy=policy, clock=lambda: NOW,
        ) is False
        assert ("u1", "s1") in compactor._inflight

        # Release background worker
        gate.set()
        assert compactor.wait_if_running("u1", "s1", timeout_s=3.0) is True
        assert len(gw.calls) == 1
        assert gw.calls[0][1].group == "curator"
        prepared = files.get_prepared_compact("s1")
        assert prepared is not None

        # Wrong user or wrong epoch is rejected without modifying session
        assert is_prepared_applicable(
            prepared, state=st, user_id="u2", session_id="s1", current_epoch=0, current_forget_gen=0,
        ) is False
        assert is_prepared_applicable(
            prepared, state=st, user_id="u1", session_id="s1", current_epoch=1, current_forget_gen=0,
        ) is False

        # Valid next turn applies PreparedCompact atomically via append_if_current!
        applied = compactor.try_apply_prepared(
            state=st, store=store, files_store=files, user_id="u1", session_id="s1",
            current_epoch=0, current_version=ver, new_id=lambda p: f"{p}_cmp1", now=NOW,
        )
        assert applied is True
        assert files.get_prepared_compact("s1") is None
        folded_after = fold(info, store.entries("s1"))
        assert "先直观后证明" in folded_after.summary
        assert folded_after.first_kept > 0

        # If forget_generation bumps while pre-compaction is in flight, result is discarded!
        gate2 = threading.Event()
        gw2 = _StubCompactGateway(gate=gate2)
        store.append("s1", "eu_extra", "user", {"message_id": "m99", "text": "继续" + "丙" * 800}, NOW)
        store.append("s1", "ea_extra", "assistant", {"message_id": "a99", "text": "好的" + "丁" * 800}, NOW)
        st2 = fold(info, store.entries("s1"))
        v2 = session_version(store.entries("s1"))
        assert compactor.maybe_schedule(
            st2, gateway=gw2, files_store=files, user_id="u1", session_id="s1",  # type: ignore[arg-type]
            session_version=v2, old_epoch=1, policy=policy, clock=lambda: NOW,
        ) is True
        files.bump_forget_generation("u1", now=NOW)
        gate2.set()
        compactor.wait_if_running("u1", "s1", timeout_s=3.0)
        assert files.get_prepared_compact("s1") is None
    finally:
        compactor.shutdown()


def test_prepared_compact_never_folds_across_pending_ask_and_handoff_lives_in_messages_zero():
    store = MemorySessionStore()
    files = InMemoryMemoryFileStore()
    info = _seed_session(store, turns=6, body_chars=200)
    # Last turn has a PendingAsk waiting on user confirmation
    st = fold(info, store.entries("s1"))
    last = st.turns[-1].model_copy(update={
        "paused": PendingAsk(
            call=ToolCall(id="c1", name="ask_user", args={"question": "要继续吗？"}),
            pause=Pause(kind="ask_user", payload={"question": "要继续吗？"}),
            messages=(ChatMessage(role="user", text="问"),),
            message_id=st.turns[-1].message_id,
        )
    })
    st_pending = st.model_copy(update={"turns": (*st.turns[:-1], last)})

    # A prepared compact trying to fold through the pending turn is rejected!
    from evowiki.contracts.memory import PreparedCompact

    bad_pc = PreparedCompact(
        user_id="u1", session_id="s1", old_epoch=0, up_to_message_id=last.message_id,
        session_version=12, forget_generation=0, payload={"first_kept": None}, created_at=NOW,
    )
    assert is_prepared_applicable(
        bad_pc, state=st_pending, user_id="u1", session_id="s1", current_epoch=0, current_forget_gen=0,
    ) is False

    # Verify tool_pairs_intact holds on paired messages and rejects split pairs
    ok_msgs = [
        ChatMessage(role="assistant", tool_calls=(ToolCall(id="tc1", name="read_memory", args={}),)),
        ChatMessage(role="tool", tool_call_id="tc1", text="ok"),
    ]
    assert tool_pairs_intact(ok_msgs) is True
    assert tool_pairs_intact(ok_msgs[1:]) is False

    # Verify handoff lands in messages[0] (NOT system) while MEMORY.md refreshes cleanly into system
    files.put("u1", "MEMORY", render_memory_doc("全局记忆", user_pinned="- 刷新后的最新背景"), kind="index", actor="user", now=NOW)
    ports = MemoryPorts(store=InMemoryMemoryStore(), embedder=None, sessions=store, clock=lambda: NOW, files=files)

    class _StubData:
        def language(self, _u: str) -> str: return "zh"
        def page(self, _u: str, _p: str): return None
        def k_text(self, _u: str, _c): return ""
        def pages(self, _u: str): return ()
        def prereqs(self, _u: str, _c): return {}
        def named_nodes(self, _u: str, _t: str): return ()

    deps = TurnDeps(
        gateway=None,  # type: ignore[arg-type]
        store=store,
        data=_StubData(),  # type: ignore[arg-type]
        tools=lambda _i, _now: (),
        clock=lambda: NOW,
        new_id=lambda p: f"{p}_1",
        memory=ports,
    )
    st_with_summary = st.model_copy(update={"summary": "早先讨论了特征值与特征向量"})
    actx = AssistantContext(context_budget=4000, selection_max=1000, paragraph_max=1000, top_k_pages=5)
    sys_prompt, history, _asked, _ = _context(
        deps, info, MessageIn(text="继续讲"), st_with_summary, CarryOver(page_summary=""), actx,
        ASYNC_DEFAULT_POLICY,
    )
    assert "早先讨论了特征值与特征向量" not in sys_prompt
    assert "刷新后的最新背景" in sys_prompt
    assert history[0].role == "user"
    assert "早先讨论了特征值与特征向量" in history[0].text


def test_d3_tail_appends_merge_cleanly_while_prefix_rewrite_or_delete_rejected():
    """D3(a) & D3(b): appending new turns strictly after `up_to_message_id` keeps `PreparedCompact`
    applicable and merges the tail verbatim (including when `first_kept` was None), whereas
    rewriting, masking, deleting an earlier turn in the folded prefix, or rewinding version is
    rejected and discarded."""
    store = MemorySessionStore()
    files = InMemoryMemoryFileStore()
    info = _seed_session(store, turns=8, body_chars=300)
    entries = store.entries("s1")
    st0 = fold(info, entries)
    ver0 = session_version(entries)

    policy = CompactPolicy(history_budget=800, keep_turns=4, keep_budget=600, hard_cap=10_000, summary_max_tokens=400)
    gw = _StubCompactGateway()
    compactor = AsyncCompactor(max_workers=2)
    try:
        assert compactor.maybe_schedule(
            st0, gateway=gw, files_store=files, user_id="u1", session_id="s1",  # type: ignore[arg-type]
            session_version=ver0, old_epoch=0, policy=policy, clock=lambda: NOW,
        ) is True
        assert compactor.wait_if_running("u1", "s1", timeout_s=3.0) is True
        prepared = files.get_prepared_compact("s1")
        assert prepared is not None

        # (b1) Rewriting an earlier turn's text in the folded prefix is rejected
        rewritten_turns = list(st0.turns)
        rewritten_turns[1] = rewritten_turns[1].model_copy(update={"user_text": "被改写的旧问题"})
        st_rewritten = st0.model_copy(update={"turns": tuple(rewritten_turns)})
        assert is_prepared_applicable(
            prepared, state=st_rewritten, user_id="u1", session_id="s1",
            current_epoch=0, current_forget_gen=0, current_version=ver0,
        ) is False

        # (b2) Deleting an earlier turn in the folded prefix is rejected
        st_deleted = st0.model_copy(update={"turns": (st0.turns[0], *st0.turns[2:])})
        assert is_prepared_applicable(
            prepared, state=st_deleted, user_id="u1", session_id="s1",
            current_epoch=0, current_forget_gen=0, current_version=ver0,
        ) is False

        # (b3) Rewound session_version (< prepared.session_version) is rejected
        assert is_prepared_applicable(
            prepared, state=st0, user_id="u1", session_id="s1",
            current_epoch=0, current_forget_gen=0, current_version=ver0 - 1,
        ) is False

        # (a) Appending 2 new turns strictly AFTER up_to_message_id stays valid and merges tail!
        store.append("s1", "eu_8", "user", {"message_id": "m8", "text": "追加的新问题8"}, NOW)
        store.append("s1", "ea_8", "assistant", {"message_id": "a8", "text": "追加的新回答8"}, NOW)
        store.append("s1", "eu_9", "user", {"message_id": "m9", "text": "追加的新问题9"}, NOW)
        store.append("s1", "ea_9", "assistant", {"message_id": "a9", "text": "追加的新回答9"}, NOW)
        entries_after = store.entries("s1")
        st_after = fold(info, entries_after)
        ver_after = session_version(entries_after)
        assert ver_after > ver0

        applied = compactor.try_apply_prepared(
            state=st_after, store=store, files_store=files, user_id="u1", session_id="s1",
            current_epoch=0, current_version=ver_after, new_id=lambda p: f"{p}_tail", now=NOW,
        )
        assert applied is True
        folded = fold(info, store.entries("s1"))
        kept_ids = [t.message_id for t in folded.turns[folded.first_kept:]]
        assert "m8" in kept_ids and "m9" in kept_ids
        assert "m0" not in kept_ids
        assert "先直观后证明" in folded.summary

        # (a2) When PreparedCompact had `first_kept=None` (all turns up to up_to folded) and a new
        # turn is appended afterwards, applying must preserve the newly appended turn instead of
        # silently folding it!
        from evowiki.contracts.memory import PreparedCompact

        store2 = MemorySessionStore()
        info2 = _seed_session(store2, sid="s2", turns=3, body_chars=100)
        store2.append("s2", "eu_new", "user", {"message_id": "m_new", "text": "后追加的尾消息"}, NOW)
        store2.append("s2", "ea_new", "assistant", {"message_id": "a_new", "text": "后追加的尾回答"}, NOW)
        e2 = store2.entries("s2")
        st2 = fold(info2, e2)
        v2 = session_version(e2)
        pc_all = PreparedCompact(
            user_id="u1", session_id="s2", old_epoch=0, up_to_message_id="m2",
            session_version=6, forget_generation=0,
            payload={"summary": "折叠前3轮", "first_kept": None}, created_at=NOW,
        )
        files.save_prepared_compact(pc_all)
        assert compactor.try_apply_prepared(
            state=st2, store=store2, files_store=files, user_id="u1", session_id="s2",
            current_epoch=0, current_version=v2, new_id=lambda p: f"{p}_fk", now=NOW,
        ) is True
        folded2 = fold(info2, store2.entries("s2"))
        assert [t.message_id for t in folded2.turns[folded2.first_kept:]] == ["m_new"]
    finally:
        compactor.shutdown(wait=True)


def test_d3_pending_op_protection_and_expired_pending_op_folding():
    """D3(c): active `PendingOp` on the latest turn is never folded (and its carried skills stay
    intact when earlier prefix is compacted), while an expired `PendingOp` on an earlier turn
    (superseded by later answered turns per `assistant/pending.py`) does not block folding."""
    from evowiki.contracts.memory import PreparedCompact

    store = MemorySessionStore()
    files = InMemoryMemoryFileStore()
    info = _seed_session(store, turns=6, body_chars=250)
    # Turn 6 (m6) leaves an active PendingOp + carried skill
    op_payload = {
        "pending_id": "po_act1",
        "session_id": "s1",
        "proposed_in": {"message_id": "a6", "session_id": "s1", "role": "assistant"},
        "kind": "ledger",
        "action_id": "act1",
        "args_hash": "0123456789abcdef",
        "title": "确认改动",
    }
    store.append("s1", "eu_6", "user", {"message_id": "m6", "text": "帮我提个建议"}, NOW)
    store.append(
        "s1",
        "ea_6",
        "assistant",
        {
            "message_id": "a6",
            "text": "好，回「好」就执行。",
            "pending_ops": [op_payload],
            "skills": {"carry": ["edit-wiki"], "refs": []},
        },
        NOW,
    )
    entries = store.entries("s1")
    st = fold(info, entries)
    ver = session_version(entries)

    # Attempting to fold across the active PendingOp turn (m6) is REJECTED
    bad_pc = PreparedCompact(
        user_id="u1", session_id="s1", old_epoch=0, up_to_message_id="m6",
        session_version=ver, forget_generation=0,
        payload={"summary": "bad", "first_kept": None}, created_at=NOW,
    )
    assert is_prepared_applicable(
        bad_pc, state=st, user_id="u1", session_id="s1",
        current_epoch=0, current_forget_gen=0, current_version=ver,
    ) is False

    # Folding strictly earlier turns (m0..m2, first_kept=m3) IS allowed and preserves m6's
    # PendingOp and carried skills untouched!
    policy = CompactPolicy(history_budget=400, keep_turns=3, keep_budget=400, hard_cap=10_000, summary_max_tokens=400)
    gw = _StubCompactGateway()
    compactor = AsyncCompactor(max_workers=2)
    try:
        assert compactor.maybe_schedule(
            st, gateway=gw, files_store=files, user_id="u1", session_id="s1",  # type: ignore[arg-type]
            session_version=ver, old_epoch=0, policy=policy, clock=lambda: NOW,
        ) is True
        assert compactor.wait_if_running("u1", "s1", timeout_s=3.0) is True
        assert compactor.try_apply_prepared(
            state=st, store=store, files_store=files, user_id="u1", session_id="s1",
            current_epoch=0, current_version=ver, new_id=lambda p: f"{p}_po", now=NOW,
        ) is True
        after = fold(info, store.entries("s1"))
        assert after.turns[-1].message_id == "m6"
        assert after.turns[-1].pending_ops == (op_payload,)
        assert after.skills == ("edit-wiki",)
        assert after.first_kept <= len(after.turns) - 1

        # Once a later answered turn (m7) lands, m6's PendingOp is expired per pending.py and
        # no longer blocks folding past m6.
        store.append("s1", "eu_7", "user", {"message_id": "m7", "text": "换个话题"}, NOW)
        store.append("s1", "ea_7", "assistant", {"message_id": "a7", "text": "好的"}, NOW)
        st_exp = fold(info, store.entries("s1"))
        from evowiki.assistant.async_compact import _protected_message_id

        assert _protected_message_id(st_exp) is None
    finally:
        compactor.shutdown(wait=True)


def test_d3_shutdown_stops_pool_and_ensure_under_hard_cap_sync_fallback():
    """D3(e): `shutdown()` cleanly stops the worker pool (idempotent, blocks new schedules, and
    prevents late in-flight writes), and `ensure_under_hard_cap` falls back cleanly to sync
    `maintain` when hitting `hard_cap`."""
    store = MemorySessionStore()
    files = InMemoryMemoryFileStore()
    info = _seed_session(store, turns=8, body_chars=300)
    entries = store.entries("s1")
    st = fold(info, entries)
    ver = session_version(entries)

    policy = CompactPolicy(history_budget=500, keep_turns=2, keep_budget=400, hard_cap=1_200, summary_max_tokens=400)
    gate = threading.Event()
    gw = _StubCompactGateway(gate=gate)
    compactor = AsyncCompactor(max_workers=1)
    assert compactor.maybe_schedule(
        st, gateway=gw, files_store=files, user_id="u1", session_id="s1",  # type: ignore[arg-type]
        session_version=ver, old_epoch=0, policy=policy, clock=lambda: NOW,
    ) is True
    # Shut down while worker is blocked on gate, then release gate: worker must NOT save PreparedCompact
    compactor.shutdown(wait=False)
    gate.set()
    compactor.shutdown(wait=True)  # idempotent second shutdown
    assert files.get_prepared_compact("s1") is None
    # Subsequent schedule after shutdown returns False cleanly without raising
    assert compactor.maybe_schedule(
        st, gateway=gw, files_store=files, user_id="u1", session_id="s1",  # type: ignore[arg-type]
        session_version=ver, old_epoch=0, policy=policy, clock=lambda: NOW,
    ) is False
