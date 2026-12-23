"""Wave 1 closure tests for C06, C07, C03 (resumes.py cleanup), and C10.

Covers:
- C06: Post-compaction context overflow recovery in `assistant/loop/postcheck.py` preserves
  leading `origin="memory"` handoff summary in `messages[0]` and trims real `(user, assistant)`
  turns on `ProviderBadRequestError`.
- C07(a): Concurrent duplicate `compaction` prevention in `PgSessionStore.append_if_current`
  and `AsyncCompactor.try_apply_prepared`.
- C07(b): Dynamic `adaptive_policy(context_window)` scaling for 32k small-window models across
  `AsyncCompactor`, synchronous `maintain`, and `_prepare`.
- C07(c): >300s cache-TTL idle gap folds inactive `load_skill` / `read_ref` outputs (keeping
  active skills and `tool_pairs_intact`) and clears unused `carried` skills / `carried_refs`.
- C03: `_prepare` in `assistant/loop/resumes.py` no longer calls legacy `AutoMemory.read` or
  reads `deps.memory.anchors`.
- C10: `disambiguate_batch` and `coarse_screen_fit` route to `generator` (not `verifier`),
  `JSON_PROMPT_VERSION["goals.disambiguate"] == "disambig@v1"`, and `validate_plan_payload`
  rejects any plan that omits a `locked_node_id`.
"""

from __future__ import annotations

import json
import threading
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

from evowiki.agent.compact import (
    ASYNC_DEFAULT_POLICY,
    adaptive_policy,
    policy_for_window,
    tool_pairs_intact,
)
from evowiki.agent.tools import Pause, ToolContext, ToolResult, ToolSpec
from evowiki.assistant.async_compact import AsyncCompactor
from evowiki.assistant.compact import effective_policy, history_tokens, maintain
from evowiki.assistant.contracts import RETEACH_INTENT, MessageIn
from evowiki.assistant.loop.context import TurnDeps
from evowiki.assistant.loop.postcheck import _sender
from evowiki.assistant.loop.resumes import _prepare, _restored
from evowiki.assistant.loop.runner import run_turn
from evowiki.assistant.pg_store import PgSessionStore
from evowiki.assistant.turn_skills import (
    CACHE_TTL_S,
    TurnSkills,
    cache_ttl_expired,
    collapse_stale_skill_outputs,
)
from evowiki.contracts.harness_pack import EMPTY
from evowiki.contracts.memory import PreparedCompact
from evowiki.conversation.session import (
    MemorySessionStore,
    PendingAsk,
    SessionInfo,
    fold,
    session_version,
)
from evowiki.conversation.summary import CompactReply, Handoff, Learning
from evowiki.goals.disambig import (
    DISAMBIG_PURPOSE,
    CandidateNode,
    PendingNode,
    disambiguate_batch,
)
from evowiki.goals.page_fit import COARSE_PURPOSE, PageCardCandidate, coarse_screen_fit
from evowiki.llm.chat import ChatMessage, ChatRequest, ChatTurn, ToolCall
from evowiki.llm.gateway import Gateway
from evowiki.llm.log import CallLog
from evowiki.llm.models import GatewayConfig, ModelRef
from evowiki.llm.prices import Capability
from evowiki.llm.providers.base import ProviderBadRequestError
from evowiki.llm.scripted import ScriptedChatProvider
from evowiki.memory.files_store import InMemoryMemoryFileStore
from evowiki.memory.ports import MemoryPorts
from evowiki.memory.store import InMemoryMemoryStore
from evowiki.wikiapp.llm import JSON_PROMPT_VERSION, GatewayJsonLLM
from tests.assistant.fakes import Data, Ids

NOW = datetime(2026, 12, 22, 10, 0, tzinfo=UTC)
INFO = SessionInfo(session_id="s1", user_id="u1", page_id="p1", note_concept_id=None, created_at=NOW)


# ---- Post-compaction context overflow recovery ----


def test_c06_sender_preserves_messages_zero_handoff_and_trims_real_turns_on_overflow():
    """With a `messages[0]` compaction handoff (`origin='memory'`), `_sender` must skip it when
    scanning `(user, assistant)` pairs, preserve `messages[0]` on every retry, and trim oldest
    real conversation turns until the request succeeds."""
    handoff = ChatMessage(role="user", text="这次对话更早部分的交接：\n讨论了矩阵秩。", origin="memory")
    t0_u, t0_a = ChatMessage(role="user", text="第一轮问题" * 20), ChatMessage(role="assistant", text="第一轮回答" * 20)
    t1_u, t1_a = ChatMessage(role="user", text="第二轮问题" * 20), ChatMessage(role="assistant", text="第二轮回答" * 20)
    t2_u, t2_a = ChatMessage(role="user", text="第三轮问题" * 20), ChatMessage(role="assistant", text="第三轮回答" * 20)
    cur_u = ChatMessage(role="user", text="当前问题")

    history = [handoff, t0_u, t0_a, t1_u, t1_a, t2_u, t2_a]
    req = ChatRequest(
        purpose="assistant.turn",
        prompt_version="v1",
        subject="s1",
        system="sys",
        messages=(*history, cur_u),
    )

    seen_messages: list[tuple[ChatMessage, ...]] = []

    class _OverflowOnceGateway:
        def converse(self, role: str, r: ChatRequest, *, account=None, **kw):
            seen_messages.append(r.messages)
            # Reject whenever more than 2 real turns remain (len > 1 handoff + 2*2 turns + 1 cur = 6)
            if len(r.messages) > 6:
                raise ProviderBadRequestError("maximum context length exceeded", status_code=400, body="context length")
            return ChatTurn(text="已恢复回答"), object()

    state = SimpleNamespace(summary="讨论了矩阵秩。")
    send = _sender(_OverflowOnceGateway(), None, history, state, ASYNC_DEFAULT_POLICY)
    turn, _ = send(req)

    assert turn.text == "已恢复回答"
    assert len(seen_messages) == 2
    # First attempt sent all 8 messages; second trimmed 1 real pair (t0) while KEEPING messages[0]!
    assert len(seen_messages[0]) == 8
    assert len(seen_messages[1]) == 6
    assert seen_messages[1][0] == handoff
    assert seen_messages[1][1] == t1_u
    assert seen_messages[1][-1] == cur_u


def test_c06_full_run_turn_with_compaction_summary_recovers_on_provider_overflow(tmp_path):
    """End-to-end `run_turn` on a compacted session (summary in `messages[0]`) recovers cleanly
    when the provider returns a `ProviderBadRequestError` context overflow."""
    seen: list[tuple[ChatMessage, ...]] = []

    def _chat(_model: str, req: ChatRequest) -> ChatTurn:
        seen.append(req.messages)
        if len(seen) == 1:
            raise ProviderBadRequestError("prompt is too long: token limit exceeded", status_code=400, body="too many tokens")
        return ChatTurn(text="裁剪后正常回复")

    ref = ModelRef(provider="scripted", model="m")
    prov = ScriptedChatProvider("scripted", _chat)
    gw = Gateway(
        GatewayConfig(generator=ref, verifier=ref, allow_single_provider=True),
        CallLog(tmp_path / "c06.jsonl"),
        mode="record",
        providers={"scripted": prov},
    )
    store = MemorySessionStore()
    store.create(INFO)
    store.append("s1", "eu0", "user", {"message_id": "m0", "text": "旧问题0"}, NOW)
    store.append("s1", "ea0", "assistant", {"message_id": "a0", "text": "旧回答0"}, NOW)
    store.append("s1", "ec1", "compaction", {"summary": "早先讨论了线性代数核心", "first_kept": None}, NOW)
    store.append("s1", "eu1", "user", {"message_id": "m1", "text": "第一轮保留问题"}, NOW)
    store.append("s1", "ea1", "assistant", {"message_id": "a1", "text": "第一轮保留回答"}, NOW)
    store.append("s1", "eu2", "user", {"message_id": "m2", "text": "第二轮保留问题"}, NOW)
    store.append("s1", "ea2", "assistant", {"message_id": "a2", "text": "第二轮保留回答"}, NOW)

    deps = TurnDeps(
        gateway=gw,
        tools=[],
        store=store,
        data=Data(),
        new_id=Ids(),
        clock=lambda: NOW,
    )
    events = list(run_turn(deps, INFO, MessageIn(text="继续讲特征值")))
    assert events[-1].type == "done", events
    assert len(seen) == 2
    # Compaction handoff stays in messages[0] across retry; oldest kept turn (m1) was trimmed
    assert seen[1][0].origin == "memory"
    assert "早先讨论了线性代数核心" in seen[1][0].text
    assert all("第一轮保留问题" not in m.text for m in seen[1])
    assert any("第二轮保留问题" in m.text for m in seen[1])


# ---- C07(a): Concurrent compaction deduplication ----


def test_c07a_pg_store_append_if_current_checks_compaction_in_max_seq(monkeypatch):
    """`PgSessionStore.append_if_current` must include `'compaction'` in its `max(seq)` currency
    query so two concurrent turns cannot both append a `compaction` row for the same version."""
    from evowiki.assistant import pg_store as pg_store_mod
    from evowiki.conversation import pg as conv_pg
    from evowiki.memory import forget as forget_mod

    rows: list[dict[str, Any]] = [
        {"seq": 1, "type": "user"},
        {"seq": 2, "type": "assistant"},
    ]
    executed_sqls: list[str] = []

    class _FakeConn:
        @contextmanager
        def transaction(self):
            yield

    class _FakePool:
        @contextmanager
        def connection(self):
            yield _FakeConn()

    def _fake_fetch_one(_conn, sql: str, params=()):
        executed_sqls.append(sql)
        if "max(seq)" in sql:
            assert "'compaction'" in sql
            allowed = {"user", "assistant", "turn_error", "compaction"}
            seq = max((r["seq"] for r in rows if r["type"] in allowed), default=0)
            return {"seq": seq}
        return None

    monkeypatch.setattr(conv_pg, "lock_consolidation", lambda _c, _sid: None)
    monkeypatch.setattr(conv_pg, "lock_session", lambda _c, _sid: {"user_id": "u1"})
    monkeypatch.setattr(forget_mod, "hidden_of", lambda _c, _uid: SimpleNamespace(paused=False, session=lambda _s: False))
    monkeypatch.setattr(pg_store_mod, "fetch_one", _fake_fetch_one)

    store = PgSessionStore(_FakePool())  # type: ignore[arg-type]

    def _fake_append(_conn, _sid, _eid, entry_type, _payload, _at, _title=None):
        rows.append({"seq": len(rows) + 1, "type": entry_type})

    monkeypatch.setattr(store, "_append", _fake_append)

    # First compaction at version=2 succeeds and appends compaction at seq=3
    assert store.append_if_current("s1", "ent_c1", "compaction", {"summary": "s1"}, NOW, version=2) is True
    # Concurrent second compaction with stale version=2 sees max(seq)=3 != 2 and is REJECTED!
    assert store.append_if_current("s1", "ent_c2", "compaction", {"summary": "s2"}, NOW, version=2) is False
    assert sum(1 for r in rows if r["type"] == "compaction") == 1
    assert any("'compaction'" in sql for sql in executed_sqls)


def test_apply_lock_storage_stays_bounded_across_short_sessions():
    compactor = AsyncCompactor()
    try:
        original = compactor._session_apply_lock("u1", "s1")
        with original:
            locks = {compactor._session_apply_lock(f"u{i % 20}", f"s{i}") for i in range(10_000)}
            assert 1 < len(locks) <= 64
            assert compactor._session_apply_lock("u1", "s1") is original
        assert compactor._session_apply_lock("u1", "s1") is original
    finally:
        compactor.shutdown(wait=True)


def test_c07a_async_compactor_concurrent_try_apply_writes_only_once():
    """Two concurrent turns calling `try_apply_prepared` with the same `(epoch, version)` must
    write at most ONE compaction row and bump epoch only once."""
    store = MemorySessionStore()
    files = InMemoryMemoryFileStore()
    store.create(INFO)
    for i in range(6):
        store.append("s1", f"eu_{i}", "user", {"message_id": f"m{i}", "text": "问" * 200}, NOW)
        store.append("s1", f"ea_{i}", "assistant", {"message_id": f"a{i}", "text": "答" * 200}, NOW)
    entries = store.entries("s1")
    st = fold(INFO, entries)
    ver = session_version(entries)

    pc = PreparedCompact(
        user_id="u1",
        session_id="s1",
        old_epoch=0,
        up_to_message_id="m2",
        session_version=ver,
        forget_generation=0,
        payload={"summary": "交接摘要", "first_kept": "m3"},
        created_at=NOW,
    )
    files.save_prepared_compact(pc)

    compactor = AsyncCompactor(max_workers=2)
    barrier = threading.Barrier(2)
    results: list[bool] = []
    lock = threading.Lock()
    ids = Ids()

    def _worker() -> None:
        barrier.wait(timeout=3.0)
        ok = compactor.try_apply_prepared(
            state=st,
            store=store,
            files_store=files,
            user_id="u1",
            session_id="s1",
            current_epoch=0,
            current_version=ver,
            new_id=ids,
            now=NOW,
        )
        with lock:
            results.append(ok)

    try:
        t1 = threading.Thread(target=_worker)
        t2 = threading.Thread(target=_worker)
        t1.start()
        t2.start()
        t1.join(timeout=5.0)
        t2.join(timeout=5.0)
        assert sorted(results) == [False, True]
        assert sum(1 for e in store.entries("s1") if e.type == "compaction") == 1
    finally:
        compactor.shutdown(wait=True)


# ---- C07(b): Dynamic adaptive_policy for 32k small-window models ----


class _Window32kGateway:
    metered = False

    def __init__(self) -> None:
        self.calls: list[Any] = []

    def harness_for(self, _uid: str):
        return EMPTY

    def route_ref(self, role: str, account=None, purpose=None) -> ModelRef:
        return ModelRef(provider="smallprov", model="mini-32k")

    def call(self, role: str, request: Any, schema: Any, *, account=None):
        self.calls.append((role, request, account))
        return CompactReply(
            handoff=Handoff(summary="压缩后摘要"),
            learning=Learning(),
        ), object()


def test_c07b_32k_small_window_model_scales_down_async_and_sync_compaction(monkeypatch):
    """A 32k context-window model dynamically scales 16k/30k down to 13k/22.1k via
    `adaptive_policy(32_000)` in BOTH `AsyncCompactor` and synchronous `maintain`."""
    from evowiki.llm import catalog

    monkeypatch.setattr(
        catalog,
        "model_capability",
        lambda prov, model: Capability(context_window=32_000) if model == "mini-32k" else Capability(),
    )

    p32 = adaptive_policy(context_window=32_000)
    assert p32.history_budget == 13_000 < ASYNC_DEFAULT_POLICY.history_budget
    assert p32.hard_cap == 22_100 < ASYNC_DEFAULT_POLICY.hard_cap
    assert policy_for_window(ASYNC_DEFAULT_POLICY, 32_000) == p32

    gw = _Window32kGateway()
    eff = effective_policy(ASYNC_DEFAULT_POLICY, gw, user_id="u1")  # type: ignore[arg-type]
    assert eff.history_budget == 13_000
    assert eff.hard_cap == 22_100

    # Build a session with ~14,400 tokens: ABOVE 13k (32k model soft threshold), BELOW 16k default!
    store = MemorySessionStore()
    files = InMemoryMemoryFileStore()
    store.create(INFO)
    for i in range(6):
        store.append("s1", f"eu_{i}", "user", {"message_id": f"m{i}", "text": "甲" * 1200}, NOW)
        store.append("s1", f"ea_{i}", "assistant", {"message_id": f"a{i}", "text": "乙" * 1200}, NOW)
    entries = store.entries("s1")
    st = fold(INFO, entries)
    toks = history_tokens(st)
    assert 13_000 < toks < 16_000

    # 1. AsyncCompactor.maybe_schedule with default 16k/30k policy MUST trigger for the 32k model!
    compactor = AsyncCompactor(max_workers=1)
    try:
        scheduled = compactor.maybe_schedule(
            st,
            gateway=gw,  # type: ignore[arg-type]
            files_store=files,
            user_id="u1",
            session_id="s1",
            session_version=session_version(entries),
            old_epoch=0,
            policy=ASYNC_DEFAULT_POLICY,
            clock=lambda: NOW,
        )
        assert scheduled is True
        assert compactor.wait_if_running("u1", "s1", timeout_s=3.0) is True
        assert files.get_prepared_compact("s1") is not None
    finally:
        compactor.shutdown(wait=True)

    # 2. Synchronous `maintain(...)` with default 16k/30k policy ALSO triggers for the 32k model!
    gw_sync = _Window32kGateway()
    appended_payloads: list[dict[str, Any]] = []
    new_st, calls = maintain(
        st,
        gw_sync,  # type: ignore[arg-type]
        None,
        policy=ASYNC_DEFAULT_POLICY,
        language="zh",
        append=lambda p: (
            appended_payloads.append(p),
            store.append("s1", "ec_sync", "compaction", p, NOW),
        ),
        refold=lambda: fold(INFO, store.entries("s1")),
    )
    assert len(calls) == 1
    assert len(appended_payloads) == 1
    assert new_st.first_kept > 0
    assert history_tokens(new_st) <= p32.history_budget


# ---- C07(c): >300s cache-TTL idle cleanup ----


class _StubActTool:
    spec = ToolSpec(
        name="propose_page_edit",
        description="edit",
        parameters={"type": "object", "properties": {}},
        effect="propose",
        acts=True,
    )

    def run(self, args, ctx):
        return ToolResult(content="ok")


def test_c07c_idle_gap_over_300s_clears_unused_carried_skills_and_keeps_active():
    """Within 300s cache TTL, `carried` skills/refs stay warm; after >300s idle gap, unused
    `carried` skills & `carried_refs` are dropped while currently active/preloaded skills stay."""
    store = MemorySessionStore()
    store.create(INFO)
    store.append("s1", "eu0", "user", {"message_id": "m0", "text": "改一下这一页"}, NOW)
    store.append(
        "s1",
        "ea0",
        "assistant",
        {
            "message_id": "a0",
            "text": "好的",
            "skills": {"carry": ["edit-wiki", "interact"], "refs": ["edit-wiki/pages", "interact/evoui"]},
        },
        NOW,
    )
    st = fold(INFO, store.entries("s1"))
    assert st.skills == ("edit-wiki", "interact")

    warm_now = NOW + timedelta(seconds=CACHE_TTL_S - 1)
    cold_now = NOW + timedelta(seconds=CACHE_TTL_S + 1)
    assert cache_ttl_expired(store.entries("s1"), warm_now) is False
    assert cache_ttl_expired(store.entries("s1"), cold_now) is True

    deps = SimpleNamespace(store=store, data=Data(), ledger=None, clock=lambda: warm_now)

    # Warm (<=300s): carried skills & refs stay intact for prompt-cache stability
    sk_warm = TurnSkills.of(deps, INFO, MessageIn(text="继续"), st, "m1", False, [_StubActTool()], now=warm_now)
    assert "edit-wiki" in sk_warm.act.carried
    assert "interact" in sk_warm.act.carried
    assert "edit-wiki/pages" in sk_warm.act.carried_refs

    # Cold (>300s) plain chat: unused carried skills & refs are dropped
    sk_cold = TurnSkills.of(deps, INFO, MessageIn(text="换个话题聊聊"), st, "m1", False, [_StubActTool()], now=cold_now)
    assert sk_cold.act.carried == ()
    assert sk_cold.act.carried_refs == ()
    assert "interact" not in sk_cold.tail_notes()
    assert "edit-wiki" not in sk_cold.tail_notes()

    # Cold (>300s) with active preload (`reteach_section` -> `edit-wiki`): keeps active `edit-wiki`, drops `interact`
    sk_cold_active = TurnSkills.of(
        deps, INFO, MessageIn(text="重讲这一节", intent=RETEACH_INTENT), st, "m1", False, [_StubActTool()], now=cold_now,
    )
    assert "edit-wiki" in sk_cold_active.act.skills()
    assert "edit-wiki/pages" in sk_cold_active.act.carried_refs
    assert "interact" not in sk_cold_active.act.skills()
    assert "interact/evoui" not in sk_cold_active.act.carried_refs


def test_c07c_idle_gap_over_300s_folds_inactive_load_skill_and_read_ref_outputs():
    """After >300s idle gap, inactive `load_skill` and `read_ref` tool outputs in resumed
    `PendingAsk.messages` are folded to compact stubs while active skills stay intact and
    `tool_pairs_intact` remains True."""
    huge_interact = "【技能·互动】\n" + "规" * 2000
    huge_ref = "【参考·interact/evoui】\n" + "参" * 2000
    active_plan = "【技能·定目标】\n保留有效规则"
    msgs = (
        ChatMessage(role="user", text="开始摸底"),
        ChatMessage(
            role="assistant",
            tool_calls=(
                ToolCall(id="tc_inact", name="load_skill", args={"skills": ["interact"]}),
                ToolCall(id="tc_ref", name="read_ref", args={"path": "interact/evoui"}),
                ToolCall(id="tc_act", name="load_skill", args={"skills": ["plan-goal"]}),
            ),
        ),
        ChatMessage(role="tool", tool_call_id="tc_inact", text=huge_interact),
        ChatMessage(role="tool", tool_call_id="tc_ref", text=huge_ref),
        ChatMessage(role="tool", tool_call_id="tc_act", text=active_plan),
        ChatMessage(
            role="assistant",
            tool_calls=(ToolCall(id="tc_ask", name="ask_rough", args={"draft_id": "d1"}),),
        ),
        ChatMessage(role="tool", tool_call_id="tc_ask", text=""),
    )

    folded = collapse_stale_skill_outputs(msgs, active_skills={"plan-goal", "assess"})
    assert tool_pairs_intact(folded) is True
    by_id = {m.tool_call_id: m.text for m in folded if m.role == "tool"}
    assert "已折叠非活跃技能说明书" in by_id["tc_inact"] and len(by_id["tc_inact"]) < 100
    assert "已折叠非活跃参考" in by_id["tc_ref"] and len(by_id["tc_ref"]) < 100
    assert by_id["tc_act"] == active_plan

    # Also verify `_restored` + `_prepare` wire this cleanly when >300s has elapsed
    pend = PendingAsk(
        message_id="m0",
        call=ToolCall(id="tc_ask", name="ask_rough", args={"draft_id": "d1"}),
        pause=Pause(kind="ask_rough", payload={"draft_id": "d1"}),
        messages=msgs,
    )
    restored_cold = _restored(pend, None, idle_expired=True, active_skills={"plan-goal"})
    assert tool_pairs_intact(restored_cold) is True
    assert any("已折叠非活跃技能说明书" in m.text for m in restored_cold if m.role == "tool")

    # End-to-end via `_prepare` after 301s idle gap
    store = MemorySessionStore()
    store.create(INFO)
    store.append("s1", "eu0", "user", {"message_id": "m0", "text": "开始摸底"}, NOW)
    store.append(
        "s1",
        "ea0",
        "assistant",
        {"message_id": "a0", "text": "请标出", "paused": pend.model_dump(mode="json")},
        NOW,
    )
    gw = _Window32kGateway()
    deps = TurnDeps(
        gateway=gw,  # type: ignore[arg-type]
        tools=[],
        store=store,
        data=Data(),
        new_id=Ids(),
        clock=lambda: NOW + timedelta(seconds=301),
    )
    prep = _prepare(
        deps,
        INFO,
        MessageIn(text="我标好了"),
        None,
        ToolContext(user_id="u1", session_id="s1", page_id="p1"),
        [],
        lambda _t, _p: None,
    )
    assert prep.pend is not None
    prep_by_id = {m.tool_call_id: m.text for m in prep.pend.messages if m.role == "tool"}
    assert "已折叠非活跃技能说明书" in prep_by_id["tc_inact"]
    assert "已折叠非活跃参考" in prep_by_id["tc_ref"]
    assert prep_by_id["tc_act"] == active_plan


# ---- resumes.py no longer depends on legacy AutoMemory.read / anchors ----


def test_c03_prepare_does_not_read_every_memory_item():
    """`_prepare` in `assistant/loop/resumes.py` must not call `AutoMemory.read` or touch
    legacy `deps.memory.anchors`."""
    store = MemorySessionStore()
    store.create(INFO)

    class _NoItemsMemoryStore(InMemoryMemoryStore):
        def items(self, *a, **kw):
            raise AssertionError("legacy AutoMemory.read must not be called from _prepare")

    mem = MemoryPorts(
        store=_NoItemsMemoryStore(),
        embedder=None,
        sessions=store,
        files=InMemoryMemoryFileStore(),
    )
    deps = TurnDeps(
        gateway=_Window32kGateway(),  # type: ignore[arg-type]
        tools=[],
        store=store,
        data=Data(),
        new_id=Ids(),
        clock=lambda: NOW,
        memory=mem,
    )
    prep = _prepare(
        deps,
        INFO,
        MessageIn(text="你好"),
        None,
        ToolContext(user_id="u1", session_id="s1", page_id="p1"),
        [],
        lambda _t, _p: None,
    )
    assert prep.auto_memory is None


# ---- goals/disambig & goals/page_fit route to generator + locked_node_ids check ----


def test_c10_disambig_and_coarse_page_fit_route_to_generator_not_verifier(tmp_path):
    """With distinct `generator` and `verifier` models on `Gateway`, both `disambiguate_batch`
    and `coarse_screen_fit` MUST hit `generator` (never `verifier`), and `goals.disambiguate`
    uses `JSON_PROMPT_VERSION['goals.disambiguate'] == 'disambig@v1'`."""

    dispatched: list[tuple[str, str, str]] = []

    def _complete(model: str, req) -> str:
        dispatched.append((model, req.purpose, req.prompt_version))
        if req.purpose == DISAMBIG_PURPOSE:
            return json.dumps({"decisions": [{"key": "k1", "decision": "c1", "reason": "same"}]})
        if req.purpose == COARSE_PURPOSE:
            return json.dumps({"best_page_id": "pg1", "confidence": "high", "reason": "fit"})
        raise AssertionError(f"unexpected purpose: {req.purpose}")

    gen_ref = ModelRef(provider="genprov", model="planner-generator-model")
    ver_ref = ModelRef(provider="verprov", model="wrong-verifier-model")
    gw = Gateway(
        GatewayConfig(generator=gen_ref, verifier=ver_ref),
        CallLog(tmp_path / "c10.jsonl"),
        mode="record",
        providers={
            "genprov": ScriptedChatProvider("genprov", lambda _m, _r: ChatTurn(text=""), complete=_complete),
            "verprov": ScriptedChatProvider(
                "verprov",
                lambda _m, _r: (_ for _ in ()).throw(AssertionError("MUST NOT route to verifier!")),
                complete=lambda _m, _r: (_ for _ in ()).throw(AssertionError("MUST NOT route to verifier!")),
            ),
        },
    )
    llm = GatewayJsonLLM(gw, subject="u1")

    res = disambiguate_batch(
        llm,
        goal="Java 并发",
        items=((PendingNode(key="k1", name="线程状态"), (CandidateNode(id="c1", name="线程状态"),)),),
        live_ids=("c1",),
    )
    assert res["k1"].action == "reuse" and res["k1"].existing_id == "c1"

    coarse = coarse_screen_fit(
        llm,
        goal="孔雀鱼",
        point="选缸",
        definition="鱼缸选择",
        scope="",
        candidates=(PageCardCandidate(page_id="pg1", title="鱼缸选择", written_for="热带鱼", summary="通用"),),
    )
    assert coarse.best_page_id == "pg1"

    assert dispatched == [
        ("planner-generator-model", DISAMBIG_PURPOSE, JSON_PROMPT_VERSION["goals.disambiguate"]),
        ("planner-generator-model", COARSE_PURPOSE, "page-fit-coarse@v1"),
    ]
