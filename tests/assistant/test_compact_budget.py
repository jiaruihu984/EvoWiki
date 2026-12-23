"""Card B1 / F-01 regression tests: unified effective `compact_policy` budget across
`_pre_turn_async_compact`, `_prepare`, `_context`, and resume paths.

Covers:
- F-01: `pack` lowering `H6.hard_cap` to 4000 with history in `(4000, 30000)` and `AsyncCompactor`
  enabled must NOT fail with `ContextOverBudget`, must trigger sync compaction under effective
  `policy.hard_cap` and complete the turn.
- Both new turns and resume turns (`PendingAsk` / `ask_rough`) at below, equal, and exceeding
  effective `policy.hard_cap`.
- Pre-compact hit (immediate, post-wait, and stale-budget post-apply still over cap), pre-compact
  timeout, and compactor unavailable (`None` or raising).
- Preservation of pending approvals (`PendingOp`, carried skills, proposals, `PendingAsk`) across
  both summary compaction and `overflow_drop`.
- Genuinely un-compactable / over-budget inputs returning clean recoverable `ErrorEv` rather than
  an unhandled crash.
"""

from __future__ import annotations

import json
import threading
from datetime import UTC, datetime
from typing import Any

import pytest

from evowiki.agent.compact import ASYNC_DEFAULT_POLICY, CompactPolicy
from evowiki.agent.tools import Pause, Reply, ToolContext, ToolResult, ToolSpec
from evowiki.assistant.async_compact import AsyncCompactor
from evowiki.assistant.compact import COMPACT_PURPOSE, history_tokens
from evowiki.assistant.contracts import ErrorEv, MessageIn
from evowiki.assistant.loop.context import TurnDeps
from evowiki.assistant.loop.runner import run_turn
from evowiki.assistant.pending import valid_ops
from evowiki.contracts.harness_pack import HarnessPack
from evowiki.conversation.session import (
    MemorySessionStore,
    PendingAsk,
    SessionInfo,
    fold,
    session_version,
)
from evowiki.llm.chat import ChatMessage, ChatTurn, ToolCall
from evowiki.llm.gateway import Gateway
from evowiki.llm.log import CallLog
from evowiki.llm.models import GatewayConfig, ModelRef
from evowiki.llm.providers.base import ProviderRefusalError
from evowiki.llm.scripted import ScriptedChatProvider
from evowiki.memory.files_store import InMemoryMemoryFileStore
from evowiki.memory.ports import MemoryPorts
from evowiki.memory.store import InMemoryMemoryStore
from tests.assistant.fakes import DRAFT, Data, Ids

NOW = datetime(2026, 12, 22, 0, 0, tzinfo=UTC)
INFO = SessionInfo(session_id="s1", user_id="u1", page_id="p1", note_concept_id=None, created_at=NOW)
REF = ModelRef(provider="scripted", model="m")
CFG = GatewayConfig(generator=REF, verifier=REF, allow_single_provider=True)

GOOD_SUMMARY = json.dumps(
    {
        "handoff": {"summary": "之前讨论了线性代数基础。", "decisions": [], "active_requests": []},
        "learning": {"unclear": [], "understood": []},
    },
    ensure_ascii=False,
)

# Coherent pack overriding default 30k hard_cap down to 4000
PACK_4000_FULL = HarnessPack(
    1,
    {
        "H6.history_budget": 2500,
        "H6.keep_turns": 2,
        "H6.keep_budget": 1500,
        "H6.hard_cap": 4000,
        "H6.summary_max_tokens": 500,
    },
)

# Pack setting ONLY H6.hard_cap=4000 on top of a base policy whose hard_cap=30000
BASE_30K_TIGHT_SOFT = CompactPolicy(
    history_budget=2500,
    keep_turns=2,
    keep_budget=1500,
    hard_cap=30_000,
    summary_max_tokens=500,
)
PACK_4000_ONLY = HarnessPack(1, {"H6.hard_cap": 4000})


def _seed_exact_turns(
    store: MemorySessionStore,
    turn_sizes: list[int],
    *,
    sid: str = "s1",
    info: SessionInfo = INFO,
) -> None:
    """Seed answered turns whose exact `turn_tokens` match `turn_sizes` (each CJK char = 1 token)."""
    store.create(info)
    for i, size in enumerate(turn_sizes):
        u_len = size // 2
        a_len = size - u_len
        store.append(sid, f"eu_{i}", "user", {"message_id": f"m{i}", "text": "甲" * u_len}, NOW)
        store.append(sid, f"ea_{i}", "assistant", {"message_id": f"a{i}", "text": "乙" * a_len}, NOW)


def _append_paused_ask(
    store: MemorySessionStore,
    *,
    sid: str = "s1",
    mid: str = "m_pause",
    answer_id: str = "a_pause",
    user_tokens: int = 100,
    answer_tokens: int = 100,
    tool_name: str = "ask_user",
    call_id: str = "c_ask",
) -> PendingAsk:
    """Append a paused turn (PendingAsk) that the next plain chat message will resume."""
    tc = ToolCall(id=call_id, name=tool_name, args={"question": "要继续吗？"})
    pause = Pause(kind=tool_name, payload={"question": "要继续吗？", "options": ["继续", "跳过"]})
    pend = PendingAsk(
        message_id=mid,
        call=tc,
        pause=pause,
        messages=(
            ChatMessage(role="user", text="甲" * user_tokens),
            ChatMessage(role="assistant", text="乙" * answer_tokens, tool_calls=(tc,)),
            ChatMessage(role="tool", tool_call_id=call_id, text=""),
        ),
    )
    store.append(sid, f"eu_{mid}", "user", {"message_id": mid, "text": "甲" * user_tokens}, NOW)
    store.append(
        sid,
        f"et_{mid}",
        "tool",
        {
            "message_id": mid,
            "call_id": call_id,
            "name": tool_name,
            "effect": "read",
            "args": tc.args,
            "ok": True,
            "summary": "要继续吗？",
            "content": "",
            "sources": [],
            "ask": pause.model_dump(mode="json"),
        },
        NOW,
    )
    store.append(
        sid,
        f"ea_{mid}",
        "assistant",
        {
            "message_id": answer_id,
            "text": "乙" * answer_tokens,
            "paused": pend.model_dump(mode="json"),
        },
        NOW,
    )
    return pend


def _build_env(
    tmp_path,
    *,
    pack: HarnessPack | None = PACK_4000_ONLY,
    base_compaction: CompactPolicy = BASE_30K_TIGHT_SOFT,
    summary_reply: str | Exception = GOOD_SUMMARY,
    summary_gate: threading.Event | None = None,
    answer_text: str = "好的，我们继续。",
    compactor: Any = "default",
    tools: list[Any] | None = None,
):
    compact_calls: list[Any] = []
    chat_calls: list[Any] = []

    def _chat(model, req):
        chat_calls.append(req)
        return ChatTurn(text=answer_text)

    def _complete(model, req):
        assert req.purpose == COMPACT_PURPOSE
        compact_calls.append(req)
        if summary_gate is not None:
            summary_gate.wait(timeout=5.0)
        if isinstance(summary_reply, Exception):
            raise summary_reply
        return summary_reply

    prov = ScriptedChatProvider("scripted", _chat, _complete)
    gw_kwargs: dict[str, Any] = {}
    if pack is not None:
        gw_kwargs["harness"] = lambda _uid: pack
    gw = Gateway(
        CFG,
        CallLog(tmp_path / "calls.jsonl"),
        mode="record",
        providers={"scripted": prov},
        **gw_kwargs,
    )
    store = MemorySessionStore()
    files = InMemoryMemoryFileStore()
    mem = MemoryPorts(
        store=InMemoryMemoryStore(),
        embedder=None,
        sessions=store,
        clock=lambda: NOW,
        files=files,
    )
    ac = AsyncCompactor(max_workers=2) if compactor == "default" else compactor
    deps = TurnDeps(
        gateway=gw,
        tools=list(tools) if tools is not None else [],
        store=store,
        data=Data(),
        new_id=Ids(),
        clock=lambda: NOW,
        compaction=base_compaction,
        memory=mem,
        async_compactor=ac,
    )
    return deps, store, files, prov, compact_calls, chat_calls


# ---- F-01 primary reproduction ----


def test_f01_pack_hard_cap_4000_only_triggers_sync_compact_instead_of_context_over_budget(tmp_path):
    """pack={"H6.hard_cap": 4000} with history tokens = 6000 in (4000, 30000) and
    AsyncCompactor enabled must NOT crash with ContextOverBudget; must trigger sync compaction
    using effective policy.hard_cap and finish the turn."""
    deps, store, _files, _prov, compact_calls, _chat_calls = _build_env(
        tmp_path, pack=PACK_4000_ONLY, base_compaction=BASE_30K_TIGHT_SOFT,
    )
    try:
        _seed_exact_turns(store, [1000] * 6)
        assert history_tokens(fold(INFO, store.entries("s1"))) == 6000

        events = list(run_turn(deps, INFO, MessageIn(text="继续讲")))
        assert events[-1].type == "done", events
        assert not any(e.type == "error" for e in events), events
        assert len(compact_calls) >= 1
        compactions = [e for e in store.entries("s1") if e.type == "compaction"]
        assert len(compactions) >= 1
        assert history_tokens(fold(INFO, store.entries("s1"))) <= 4000
    finally:
        deps.async_compactor.shutdown(wait=True)


def test_f01_full_h6_pack_over_async_default_policy_triggers_sync_compact(tmp_path):
    """F-01 with production ASYNC_DEFAULT_POLICY (30k) overridden by a full coherent H6 pack
    with H6.hard_cap=4000 and history = 6000."""
    deps, store, _files, _prov, compact_calls, _chat_calls = _build_env(
        tmp_path, pack=PACK_4000_FULL, base_compaction=ASYNC_DEFAULT_POLICY,
    )
    try:
        _seed_exact_turns(store, [1000] * 6)
        assert history_tokens(fold(INFO, store.entries("s1"))) == 6000

        events = list(run_turn(deps, INFO, MessageIn(text="下一步是什么？")))
        assert events[-1].type == "done", events
        assert len(compact_calls) >= 1
        assert history_tokens(fold(INFO, store.entries("s1"))) <= 4000
    finally:
        deps.async_compactor.shutdown(wait=True)


# ---- New turns: below, equal, exceeding effective hard_cap ----


@pytest.mark.parametrize(
    ("turn_sizes", "expected_sync_compact"),
    [
        ([1000, 1000, 1000], False),         # 3000 < 4000 (below cap): defer sync
        ([1000, 1000, 1000, 1000], True),    # 4000 == 4000 (equal cap): hit cap -> sync compact
        ([1000] * 6, True),                  # 6000 > 4000 (exceeding cap): hit cap -> sync compact
    ],
)
def test_new_turn_below_equal_exceeding_effective_hard_cap(
    tmp_path, turn_sizes, expected_sync_compact,
):
    deps, store, _files, _prov, compact_calls, _chat_calls = _build_env(
        tmp_path, pack=PACK_4000_ONLY, base_compaction=BASE_30K_TIGHT_SOFT,
    )
    try:
        _seed_exact_turns(store, turn_sizes)
        # Check sync compaction count before post-turn async worker runs by recording compaction entries
        events = list(run_turn(deps, INFO, MessageIn(text="你好")))
        assert events[-1].type == "done", events
        compactions = [e for e in store.entries("s1") if e.type == "compaction"]
        if expected_sync_compact:
            assert len(compactions) == 1
            assert len(compact_calls) >= 1
        else:
            # Deferred sync compaction: no compaction entry logged during the foreground turn
            assert len(compactions) == 0
    finally:
        deps.async_compactor.shutdown(wait=True)


# ---- Resume turns: below, equal, exceeding effective hard_cap ----


@pytest.mark.parametrize(
    ("prefix_sizes", "paused_tokens", "expected_sync_compact"),
    [
        # Visible history before paused turn = 3000 < 4000 (even though 3000 + 1400 > 4000!)
        ([1000, 1000, 1000], 1400, False),
        # Visible history before paused turn = 4000 == 4000
        ([1000, 1000, 1000, 1000], 200, True),
        # Visible history before paused turn = 6000 > 4000 (< 30000)
        ([1000] * 6, 200, True),
    ],
)
def test_resume_turn_below_equal_exceeding_effective_hard_cap(
    tmp_path, prefix_sizes, paused_tokens, expected_sync_compact,
):
    deps, store, _files, _prov, _compact_calls, chat_calls = _build_env(
        tmp_path, pack=PACK_4000_ONLY, base_compaction=BASE_30K_TIGHT_SOFT,
    )
    try:
        _seed_exact_turns(store, prefix_sizes)
        _append_paused_ask(
            store,
            mid="m_pause",
            user_tokens=paused_tokens // 2,
            answer_tokens=paused_tokens - paused_tokens // 2,
        )

        events = list(run_turn(deps, INFO, MessageIn(text="继续")))
        assert events[-1].type == "done", events
        # Resumed tool call result reached the model
        assert len(chat_calls) == 1
        assert any(
            m.role == "tool" and m.tool_call_id == "c_ask" and "继续" in m.text
            for m in chat_calls[0].messages
        )
        compactions = [e for e in store.entries("s1") if e.type == "compaction"]
        if expected_sync_compact:
            assert len(compactions) == 1
            # Paused turn itself must never be folded!
            after = fold(INFO, store.entries("s1"))
            pause_idx = next(i for i, t in enumerate(after.turns) if t.message_id == "m_pause")
            assert after.first_kept <= pause_idx
        else:
            assert len(compactions) == 0
    finally:
        deps.async_compactor.shutdown(wait=True)


class _StubRoughTool:
    spec = ToolSpec(
        name="ask_rough",
        description="stub rough",
        parameters={"type": "object", "properties": {}},
        effect="read",
        pauses=True,
    )

    def run(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        return ToolResult(content="", pause=Pause(kind="ask_rough", payload={"draft_id": "d1"}))

    def resume(self, args: dict[str, Any], ctx: ToolContext, pause: Pause, reply: Reply) -> ToolResult:
        return ToolResult(content="已记录摸底", data={"direct_reply": "收到你的摸底标记。"})


def test_resume_ask_rough_with_marks_over_effective_hard_cap_does_not_crash(tmp_path):
    """Resuming an `ask_rough` pause with `reply_data.marks` when history before the paused turn
    exceeds effective `policy.hard_cap` must compact earlier turns instead of crashing with
    `ContextOverBudget`."""
    deps, store, _files, _prov, compact_calls, _chat_calls = _build_env(
        tmp_path,
        pack=PACK_4000_ONLY,
        base_compaction=BASE_30K_TIGHT_SOFT,
        tools=[_StubRoughTool()],
    )
    try:
        _seed_exact_turns(store, [1000] * 6)
        _append_paused_ask(
            store, mid="m_rough", tool_name="ask_rough", call_id="c_rough",
            user_tokens=100, answer_tokens=100,
        )
        events = list(
            run_turn(deps, INFO, MessageIn(text="标好了", reply_data={"marks": {"b1": "know"}}))
        )
        assert events[-1].type == "done", events
        assert len(compact_calls) >= 1
        after = fold(INFO, store.entries("s1"))
        rough_idx = next(i for i, t in enumerate(after.turns) if t.message_id == "m_rough")
        assert after.first_kept <= rough_idx
    finally:
        deps.async_compactor.shutdown(wait=True)


# ---- Pre-compact hit, timeout, and compactor unavailable ----


def test_pre_compact_hit_above_effective_cap_applies_without_sync_llm_call(tmp_path):
    """When a valid `PreparedCompact` is already ready and brings history under effective
    `policy.hard_cap`, the turn applies it atomically with 0 synchronous compaction LLM calls."""
    deps, store, files, _prov, compact_calls, _chat_calls = _build_env(
        tmp_path, pack=PACK_4000_ONLY, base_compaction=BASE_30K_TIGHT_SOFT,
    )
    try:
        _seed_exact_turns(store, [1000] * 6)
        entries = store.entries("s1")
        st = fold(INFO, entries)
        ver = session_version(entries)
        eff_policy = CompactPolicy(
            history_budget=2500, keep_turns=2, keep_budget=1500, hard_cap=4000, summary_max_tokens=500,
        )
        assert deps.async_compactor.maybe_schedule(
            st,
            gateway=deps.gateway,
            files_store=files,
            user_id="u1",
            session_id="s1",
            session_version=ver,
            old_epoch=0,
            policy=eff_policy,
            clock=lambda: NOW,
        ) is True
        assert deps.async_compactor.wait_if_running("u1", "s1", timeout_s=3.0) is True
        assert files.get_prepared_compact("s1") is not None
        calls_before = len(compact_calls)

        events = list(run_turn(deps, INFO, MessageIn(text="继续")))
        assert events[-1].type == "done", events
        # Zero synchronous compaction calls during the turn!
        assert len(compact_calls) == calls_before
        assert files.get_prepared_compact("s1") is None
        assert history_tokens(fold(INFO, store.entries("s1"))) <= 4000
    finally:
        deps.async_compactor.shutdown(wait=True)


def test_pre_compact_hit_after_bounded_wait_on_effective_cap_avoids_sync_fallback(tmp_path):
    """When history is in `(policy.hard_cap, 30000)` and an in-flight pre-compaction finishes
    within the bounded wait window, `_pre_turn_async_compact` waits (using effective
    `policy.hard_cap`), applies the prepared result, and performs 0 synchronous fallback calls."""
    gate = threading.Event()
    deps, store, files, _prov, fg_compact_calls, _chat_calls = _build_env(
        tmp_path, pack=PACK_4000_ONLY, base_compaction=BASE_30K_TIGHT_SOFT,
    )
    bg_deps, _bg_store, _bg_files, _bg_prov, _bg_calls, _bg_chat = _build_env(
        tmp_path / "bg", pack=PACK_4000_ONLY, base_compaction=BASE_30K_TIGHT_SOFT, summary_gate=gate,
    )
    try:
        _seed_exact_turns(store, [1000] * 6)
        entries = store.entries("s1")
        st = fold(INFO, entries)
        ver = session_version(entries)
        eff_policy = CompactPolicy(
            history_budget=2500, keep_turns=2, keep_budget=1500, hard_cap=4000, summary_max_tokens=500,
        )
        assert deps.async_compactor.maybe_schedule(
            st,
            gateway=bg_deps.gateway,
            files_store=files,
            user_id="u1",
            session_id="s1",
            session_version=ver,
            old_epoch=0,
            policy=eff_policy,
            clock=lambda: NOW,
        ) is True

        # Release background worker shortly after foreground enters wait_if_running
        timer = threading.Timer(0.05, gate.set)
        timer.start()
        try:
            events = list(run_turn(deps, INFO, MessageIn(text="等待命中")))
        finally:
            timer.cancel()
        assert events[-1].type == "done", events
        assert len(fg_compact_calls) == 0
        assert files.get_prepared_compact("s1") is None
        assert history_tokens(fold(INFO, store.entries("s1"))) <= 4000
    finally:
        gate.set()
        deps.async_compactor.shutdown(wait=True)
        bg_deps.async_compactor.shutdown(wait=True)


def test_pre_compact_hit_on_resume_turn_above_effective_cap(tmp_path):
    """On a resume turn with visible history in `(policy.hard_cap, 30000)`, a ready
    `PreparedCompact` (folding only turns before the paused turn) is applied with 0 sync LLM
    calls while preserving and resuming `PendingAsk`."""
    deps, store, files, _prov, compact_calls, chat_calls = _build_env(
        tmp_path, pack=PACK_4000_ONLY, base_compaction=BASE_30K_TIGHT_SOFT,
    )
    try:
        _seed_exact_turns(store, [1000] * 6)
        _append_paused_ask(store, mid="m_pause", user_tokens=100, answer_tokens=100)
        entries = store.entries("s1")
        st = fold(INFO, entries)
        ver = session_version(entries)
        eff_policy = CompactPolicy(
            history_budget=2500, keep_turns=2, keep_budget=1500, hard_cap=4000, summary_max_tokens=500,
        )
        assert deps.async_compactor.maybe_schedule(
            st,
            gateway=deps.gateway,
            files_store=files,
            user_id="u1",
            session_id="s1",
            session_version=ver,
            old_epoch=0,
            policy=eff_policy,
            clock=lambda: NOW,
        ) is True
        assert deps.async_compactor.wait_if_running("u1", "s1", timeout_s=3.0) is True
        calls_before = len(compact_calls)

        events = list(run_turn(deps, INFO, MessageIn(text="继续")))
        assert events[-1].type == "done", events
        assert len(compact_calls) == calls_before
        assert any(
            m.role == "tool" and m.tool_call_id == "c_ask" and "继续" in m.text
            for m in chat_calls[0].messages
        )
    finally:
        deps.async_compactor.shutdown(wait=True)


def test_pre_compact_hit_still_over_tightened_cap_falls_back_to_sync_maintain(tmp_path):
    """If an already-prepared `PreparedCompact` was computed under a looser old policy (leaving
    > 4000 tokens after apply) and the user later tightened `H6.hard_cap=4000`, applying it must
    still run sync `maintain` under the new effective `policy` rather than raising
    `ContextOverBudget`."""
    deps, store, files, _prov, compact_calls, _chat_calls = _build_env(
        tmp_path, pack=PACK_4000_ONLY, base_compaction=BASE_30K_TIGHT_SOFT,
    )
    try:
        _seed_exact_turns(store, [1000] * 7)
        entries = store.entries("s1")
        st = fold(INFO, entries)
        ver = session_version(entries)
        # Old looser policy keeps 5 turns = 5000 tokens (> new hard_cap 4000!)
        old_looser = CompactPolicy(
            history_budget=6000, keep_turns=5, keep_budget=5500, hard_cap=10_000, summary_max_tokens=500,
        )
        assert deps.async_compactor.maybe_schedule(
            st,
            gateway=deps.gateway,
            files_store=files,
            user_id="u1",
            session_id="s1",
            session_version=ver,
            old_epoch=0,
            policy=old_looser,
            clock=lambda: NOW,
        ) is True
        assert deps.async_compactor.wait_if_running("u1", "s1", timeout_s=3.0) is True
        assert files.get_prepared_compact("s1") is not None
        calls_before = len(compact_calls)

        events = list(run_turn(deps, INFO, MessageIn(text="继续")))
        assert events[-1].type == "done", events
        # Applied prepared compact (5000 tokens left > 4000) AND fell through to sync maintain!
        assert len(compact_calls) >= calls_before + 1
        assert history_tokens(fold(INFO, store.entries("s1"))) <= 4000
    finally:
        deps.async_compactor.shutdown(wait=True)


def test_pre_compact_timeout_falls_back_to_sync_maintain_under_effective_cap(tmp_path, monkeypatch):
    """When an in-flight pre-compaction blocks past the bounded wait timeout while history is in
    `(policy.hard_cap, 30000)`, `_pre_turn_async_compact` times out cleanly and falls back to
    synchronous `maintain` under effective `policy.hard_cap`."""
    import evowiki.assistant.loop.runner as runner_mod

    if hasattr(runner_mod, "_ASYNC_COMPACT_WAIT_S"):
        monkeypatch.setattr(runner_mod, "_ASYNC_COMPACT_WAIT_S", 0.05)

    gate = threading.Event()
    # Background worker uses a separate blocked gateway; foreground turn uses an unblocked gateway
    deps, store, files, _prov, fg_compact_calls, _chat_calls = _build_env(
        tmp_path, pack=PACK_4000_ONLY, base_compaction=BASE_30K_TIGHT_SOFT,
    )
    bg_deps, _bg_store, _bg_files, _bg_prov, _bg_calls, _bg_chat = _build_env(
        tmp_path / "bg", pack=PACK_4000_ONLY, base_compaction=BASE_30K_TIGHT_SOFT, summary_gate=gate,
    )
    try:
        _seed_exact_turns(store, [1000] * 6)
        entries = store.entries("s1")
        st = fold(INFO, entries)
        ver = session_version(entries)
        eff_policy = CompactPolicy(
            history_budget=2500, keep_turns=2, keep_budget=1500, hard_cap=4000, summary_max_tokens=500,
        )
        # Start an in-flight pre-compaction blocked on `gate`
        assert deps.async_compactor.maybe_schedule(
            st,
            gateway=bg_deps.gateway,
            files_store=files,
            user_id="u1",
            session_id="s1",
            session_version=ver,
            old_epoch=0,
            policy=eff_policy,
            clock=lambda: NOW,
        ) is True
        assert ("u1", "s1") in deps.async_compactor._inflight

        events = list(run_turn(deps, INFO, MessageIn(text="超时也能完成吗？")))
        assert events[-1].type == "done", events
        assert len(fg_compact_calls) >= 1
        assert history_tokens(fold(INFO, store.entries("s1"))) <= 4000
    finally:
        gate.set()
        deps.async_compactor.shutdown(wait=True)
        bg_deps.async_compactor.shutdown(wait=True)


def test_compactor_unavailable_none_and_failing_falls_back_to_sync_maintain(tmp_path):
    """Both `async_compactor=None` and a broken compactor raising inside `try_apply_prepared`
    must fall back cleanly to synchronous `maintain` using effective `policy.hard_cap`."""
    # Case 1: async_compactor=None
    deps_none, store1, _f1, _p1, calls1, _c1 = _build_env(
        tmp_path / "none",
        pack=PACK_4000_ONLY,
        base_compaction=BASE_30K_TIGHT_SOFT,
        compactor=None,
    )
    _seed_exact_turns(store1, [1000] * 6)
    ev1 = list(run_turn(deps_none, INFO, MessageIn(text="继续")))
    assert ev1[-1].type == "done", ev1
    assert len(calls1) >= 1
    assert history_tokens(fold(INFO, store1.entries("s1"))) <= 4000

    # Case 2: compactor raises unexpectedly
    class _BrokenCompactor:
        def try_apply_prepared(self, **kwargs):
            raise RuntimeError("compactor backend unavailable")

        def wait_if_running(self, *a, **k):
            raise RuntimeError("compactor backend unavailable")

        def maybe_schedule(self, *a, **k):
            raise RuntimeError("compactor backend unavailable")

    deps_broken, store2, _f2, _p2, calls2, _c2 = _build_env(
        tmp_path / "broken",
        pack=PACK_4000_ONLY,
        base_compaction=BASE_30K_TIGHT_SOFT,
        compactor=_BrokenCompactor(),
    )
    _seed_exact_turns(store2, [1000] * 6)
    ev2 = list(run_turn(deps_broken, INFO, MessageIn(text="继续")))
    assert ev2[-1].type == "done", ev2
    assert len(calls2) >= 1
    assert history_tokens(fold(INFO, store2.entries("s1"))) <= 4000


# ---- Pending approvals preservation across compaction ----


@pytest.mark.parametrize("summary_reply", [GOOD_SUMMARY, ProviderRefusalError("refused")])
def test_pending_approvals_preserved_across_sync_compaction_and_overflow_drop(tmp_path, summary_reply):
    """When history exceeds effective `policy.hard_cap` and the latest answered turn carries an
    active `PendingOp` (plus carried skills and an open proposal) whose turn size > `keep_budget`,
    sync compaction (and overflow_drop fallback when summary fails) must preserve:
    - the `PendingOp` turn verbatim in history (`first_kept <= pending_op_turn_idx`)
    - `turns[-1].pending_ops` and `valid_ops(...)`
    - carried `skills`
    - open `proposals`."""
    deps, store, _files, _prov, _compact_calls, chat_calls = _build_env(
        tmp_path,
        pack=PACK_4000_ONLY,
        base_compaction=BASE_30K_TIGHT_SOFT,
        summary_reply=summary_reply,
    )
    try:
        # 5 earlier turns = 5000 tokens
        _seed_exact_turns(store, [1000] * 5)
        # Turn 5 carries an active PendingOp + proposal + carried skill, AND has 1800 tokens (> keep_budget=1500!)
        op_payload = {
            "pending_id": "po_prop1",
            "session_id": "s1",
            "proposed_in": {"message_id": "a5", "session_id": "s1", "role": "assistant"},
            "kind": "proposal",
            "args": {"proposal_id": "prop1", "draft": DRAFT},
            "args_hash": "0123456789abcdef",
            "title": "补充一个小节",
        }
        store.append("s1", "eu_5", "user", {"message_id": "m5", "text": "帮我加一小节" + "甲" * 894}, NOW)
        store.append("s1", "ep_5", "proposal", {"proposal_id": "prop1", "message_id": "m5", "draft": DRAFT}, NOW)
        store.append(
            "s1",
            "ea_5",
            "assistant",
            {
                "message_id": "a5",
                "text": "已起草补充小节，回「好」就执行。" + "乙" * 884,
                "proposals": ["prop1"],
                "pending_ops": [op_payload],
                "skills": {"carry": ["edit-wiki"], "refs": []},
            },
            NOW,
        )
        # Total = 5000 + 1800 = 6800 > 4000 (< 30000)
        assert history_tokens(fold(INFO, store.entries("s1"))) > 4000

        events = list(run_turn(deps, INFO, MessageIn(text="好")))
        assert events[-1].type == "done", events

        # Compaction happened before the user turn
        entries = store.entries("s1")
        comp_idx = next(i for i, e in enumerate(entries) if e.type == "compaction")
        state_at_confirm = fold(INFO, entries[: comp_idx + 1])

        # The pending-approval turn (m5) was NOT folded away!
        m5_idx = next(i for i, t in enumerate(state_at_confirm.turns) if t.message_id == "m5")
        assert state_at_confirm.first_kept <= m5_idx
        assert state_at_confirm.turns[m5_idx].pending_ops == (op_payload,)
        assert state_at_confirm.skills == ("edit-wiki",)
        assert [p.proposal_id for p in state_at_confirm.proposals] == ["prop1"]
        assert [o.pending_id for o in valid_ops(state_at_confirm, "msg_next")] == ["po_prop1"]
        # Model saw the pending-approval turn verbatim in its chat history
        assert any("已起草补充小节" in m.text for m in chat_calls[0].messages)
    finally:
        deps.async_compactor.shutdown(wait=True)


# ---- Genuinely un-compactable / over-budget inputs return clean recoverable ErrorEv ----


def test_uncompactable_oversized_summary_returns_recoverable_error_ev(tmp_path):
    """When history genuinely cannot fit under effective `policy.hard_cap` (e.g., an existing
    legacy summary of 5000 tokens with no turns left to fold), `run_turn` must yield a clean
    `ErrorEv(code='bad_request', retryable=False)` instead of crashing with an unhandled exception,
    and the session must remain recoverable on a subsequent turn once budget permits."""
    pack_box = {"pack": PACK_4000_ONLY}
    deps, store, _files, prov, _compact_calls, _chat_calls = _build_env(
        tmp_path, pack=None, base_compaction=BASE_30K_TIGHT_SOFT,
    )
    # Dynamically return current pack from gateway
    gw = Gateway(
        CFG,
        CallLog(tmp_path / "dyn.jsonl"),
        mode="record",
        providers={"scripted": prov},
        harness=lambda _uid: pack_box["pack"],
    )
    deps.gateway = gw
    try:
        _seed_exact_turns(store, [500])
        # Legacy compaction folded all turns (first_kept=None) with a 5000-token summary (> 4000 cap!)
        store.append("s1", "ec_big", "compaction", {"summary": "摘" * 5000, "first_kept": None}, NOW)
        assert history_tokens(fold(INFO, store.entries("s1"))) >= 5000

        events = list(run_turn(deps, INFO, MessageIn(text="你好")))
        assert len(events) == 1 and isinstance(events[0], ErrorEv)
        assert events[0].code == "bad_request"
        assert events[0].retryable is False
        assert "hard cap" in events[0].detail
        # Logged cleanly as turn_error so session stays valid & recoverable
        assert any(e.type == "turn_error" and e.payload["code"] == "bad_request" for e in store.entries("s1"))

        # Subsequent turn with a higher cap recovers cleanly
        pack_box["pack"] = HarnessPack(2, {"H6.hard_cap": 10_000})
        ev_recover = list(run_turn(deps, INFO, MessageIn(text="现在恢复了吗？")))
        assert ev_recover[-1].type == "done", ev_recover
    finally:
        deps.async_compactor.shutdown(wait=True)


def test_uncompactable_oversized_single_pending_op_turn_returns_recoverable_error_ev(tmp_path):
    """A single protected `PendingOp` turn that by itself exceeds effective `policy.hard_cap`
    (5000 > 4000) cannot be folded without dropping the active approval; `run_turn` must return
    a clean recoverable `ErrorEv(code='bad_request', retryable=False)` rather than crashing."""
    deps, store, _files, _prov, _compact_calls, _chat_calls = _build_env(
        tmp_path, pack=PACK_4000_ONLY, base_compaction=BASE_30K_TIGHT_SOFT,
    )
    try:
        store.create(INFO)
        op_payload = {
            "pending_id": "po_huge",
            "session_id": "s1",
            "proposed_in": {"message_id": "a0", "session_id": "s1", "role": "assistant"},
            "kind": "proposal",
            "args": {"proposal_id": "prop_huge", "draft": DRAFT},
            "args_hash": "0123456789abcdef",
            "title": "大草稿",
        }
        store.append("s1", "eu_0", "user", {"message_id": "m0", "text": "甲" * 2500}, NOW)
        store.append(
            "s1",
            "ea_0",
            "assistant",
            {"message_id": "a0", "text": "乙" * 2500, "pending_ops": [op_payload]},
            NOW,
        )
        assert history_tokens(fold(INFO, store.entries("s1"))) == 5000

        events = list(run_turn(deps, INFO, MessageIn(text="好")))
        assert len(events) == 1 and isinstance(events[0], ErrorEv)
        assert events[0].code == "bad_request"
        assert events[0].retryable is False
        # The pending approval turn must NOT have been silently folded away
        st_after = fold(INFO, store.entries("s1"))
        assert st_after.first_kept == 0
        assert st_after.turns[0].pending_ops == (op_payload,)
    finally:
        deps.async_compactor.shutdown(wait=True)


def test_pack_read_once_before_pre_turn_compact_and_invalid_pack_fails_closed(tmp_path, monkeypatch):
    """In a durable workflow, `harness.pack` is recorded exactly once per turn before
    `assistant.async_compact.pre`, and a contradictory H6 pack fails closed before applying any
    ready `PreparedCompact` or logging any user entry."""
    from evowiki.agent import durable
    from evowiki.contracts.memory import PreparedCompact

    # Part 1: valid pack -> single harness.pack step before assistant.async_compact.pre
    deps, store, _files, _prov, _compact_calls, _chat_calls = _build_env(
        tmp_path / "ok", pack=PACK_4000_ONLY, base_compaction=BASE_30K_TIGHT_SOFT,
    )
    try:
        _seed_exact_turns(store, [1000] * 6)
        steps: list[str] = []
        real_step = durable.step

        def _track(name, fn):
            steps.append(name)
            return real_step(name, fn)

        monkeypatch.setattr(durable, "step", _track)
        with durable.virtual_workflow("wf_b1"):
            events = list(run_turn(deps, INFO, MessageIn(text="继续")))
        assert events[-1].type == "done", events
        assert steps.count("harness.pack") == 1
        assert steps.index("harness.pack") < steps.index("assistant.async_compact.pre")
    finally:
        deps.async_compactor.shutdown(wait=True)

    # Part 2: contradictory H6 pack fails closed before touching PreparedCompact or session log
    bad_pack = HarnessPack(1, {"H6.hard_cap": 4000})  # contradictory vs ASYNC_DEFAULT_POLICY (history_budget=16000)
    deps_bad, store_bad, files_bad, _prov_bad, _c_bad, chat_bad = _build_env(
        tmp_path / "bad", pack=bad_pack, base_compaction=ASYNC_DEFAULT_POLICY,
    )
    try:
        _seed_exact_turns(store_bad, [1000] * 2)
        entries_before = store_bad.entries("s1")
        files_bad.save_prepared_compact(
            PreparedCompact(
                user_id="u1",
                session_id="s1",
                old_epoch=0,
                up_to_message_id="m0",
                session_version=session_version(entries_before),
                forget_generation=0,
                payload={"summary": "早先内容", "first_kept": "m1"},
                created_at=NOW,
            )
        )
        events_bad = list(run_turn(deps_bad, INFO, MessageIn(text="你好")))
        assert [e.type for e in events_bad] == ["error"]
        assert "压缩设置互相矛盾" in events_bad[0].detail
        assert chat_bad == []
        # Neither PreparedCompact nor session log was mutated
        assert len(store_bad.entries("s1")) == len(entries_before)
        assert files_bad.get_prepared_compact("s1") is not None
    finally:
        deps_bad.async_compactor.shutdown(wait=True)
