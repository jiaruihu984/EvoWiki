"""G5.E tests: 4-step AutoDream (dual trigger 24h + 5 sessions / manual, shared single-flight
dedup, <=12 tool calls, `user_pinned` protection, forget-race abort, `wrapup.py` split) +
end-to-end isolated-PG proof: backup -> forget -> restore -> reconcile -> AutoDream -> new chat."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from evowiki.assistant.pg_store import PgSessionStore
from evowiki.conversation.session import MemorySessionStore, SessionInfo
from evowiki.llm.chat import ChatTurn, ToolCall
from evowiki.memory.autodream import (
    MAX_TOOL_CALLS,
    run_autodream,
    should_run_autodream,
)
from evowiki.memory.files_store import AutoDreamState, InMemoryMemoryFileStore, PgMemoryFileStore
from evowiki.memory.markdown import render_memory_doc
from evowiki.memory.ports import MemoryPorts
from evowiki.memory.store import InMemoryMemoryStore, PgMemoryStore
from tests.memory.forget_world import build as build_forget_world
from tests.runtime.helpers import make_user

NOW = datetime(2026, 12, 21, 18, 0, tzinfo=UTC)


class _ScriptedDreamGateway:
    def __init__(self, turns: list[ChatTurn]) -> None:
        self._turns = list(turns)
        self.requests: list[tuple[Any, Any]] = []

    def converse(self, role: str, request: Any, *, account: Any = None):
        self.requests.append((request, account))
        if not self._turns:
            return ChatTurn(text="整理完成。"), object()
        return self._turns.pop(0), object()


def _seed_sessions(store: MemorySessionStore, uid: str, n: int, *, base_time: datetime) -> None:
    for i in range(n):
        sid = f"{uid}_s{i}"
        t = base_time + timedelta(minutes=i + 1)
        store.create(SessionInfo(session_id=sid, user_id=uid, page_id=None, note_concept_id=None, created_at=t))
        store.append(sid, f"eu_{i}", "user", {"message_id": f"m{i}", "text": f"我在学线性代数第 {i} 讲"}, t)
        store.append(sid, f"ea_{i}", "assistant", {"message_id": f"a{i}", "text": f"好的，第 {i} 讲重点是秩与核。"}, t)


def test_autodream_dual_gate_single_flight_pinned_protection_and_wrapup_split():
    # Dual trigger gate checks
    st0 = AutoDreamState(user_id="u1", last_run_at=NOW - timedelta(hours=2))
    assert should_run_autodream(st0, now=NOW, new_effective_sessions=4, manual=False)[0] is False
    assert should_run_autodream(st0, now=NOW, new_effective_sessions=6, manual=False)[0] is False  # < 24h
    assert should_run_autodream(st0, now=NOW, new_effective_sessions=1, manual=True)[0] is True

    st_ready = AutoDreamState(user_id="u1", last_run_at=NOW - timedelta(hours=25))
    assert should_run_autodream(st_ready, now=NOW, new_effective_sessions=5, manual=False)[0] is True

    # Full 4-step AutoDream pass: Orient -> Gather -> Consolidate -> Prune
    sessions = MemorySessionStore()
    mem_store = InMemoryMemoryStore()
    files = InMemoryMemoryFileStore()
    _seed_sessions(sessions, "u1", 5, base_time=NOW - timedelta(hours=2))

    files.put("u1", "MEMORY", render_memory_doc("全局记忆", user_pinned="- 锁定：绝不修改这句"), kind="index", actor="user", now=NOW - timedelta(days=2))
    files.put("u1", "old-auto", render_memory_doc("旧自动主题", auto_dreamed="- 过期内容"), kind="topic", actor="autodream", now=NOW - timedelta(days=2))
    files.put("u1", "pinned-topic", render_memory_doc("锁定主题", user_pinned="- 用户手写"), kind="topic", actor="user", now=NOW - timedelta(days=2))

    gw = _ScriptedDreamGateway([
        ChatTurn(tool_calls=(ToolCall(id="c1", name="read_memory_file", args={"slug": "MEMORY"}),)),
        ChatTurn(tool_calls=(ToolCall(id="c2", name="search_new_sessions", args={}),)),
        ChatTurn(tool_calls=(ToolCall(id="c3", name="write_memory_file", args={
            "slug": "MEMORY", "title": "全局记忆", "auto_dreamed": "- 近期持续学习线性代数秩与核",
        }),)),
        # Attempt to delete a user_pinned topic -> rejected by code; deleting auto-only succeeds
        ChatTurn(tool_calls=(
            ToolCall(id="c4", name="delete_memory_file", args={"slug": "pinned-topic"}),
            ToolCall(id="c5", name="delete_memory_file", args={"slug": "old-auto"}),
        )),
        ChatTurn(text="已完成四步整理。"),
    ])

    out = run_autodream(
        user_id="u1",
        gateway=gw,  # type: ignore[arg-type]
        sessions=sessions,
        memory_store=mem_store,
        files_store=files,
        clock=lambda: NOW,
        manual=False,
    )
    assert out.status == "ok", out
    assert out.sessions_scanned == 5
    assert "MEMORY" in out.files_written
    assert out.files_deleted == ("old-auto",)
    assert out.tool_calls <= MAX_TOOL_CALLS
    # user_pinned verbatim intact, pinned-topic NOT deleted!
    mem = files.get("u1", "MEMORY")
    assert mem is not None
    assert "- 锁定：绝不修改这句" in mem.content
    assert "线性代数秩与核" in mem.content
    assert files.get("u1", "pinned-topic") is not None
    assert files.get("u1", "old-auto") is None

    # Shared single-flight dedup: if running, manual trigger returns already_running
    assert files.try_claim_autodream("u1", "active_run", now=NOW) is True
    dup = run_autodream(
        user_id="u1", gateway=gw, sessions=sessions, memory_store=mem_store,  # type: ignore[arg-type]
        files_store=files, clock=lambda: NOW, manual=True,
    )
    assert dup.status == "already_running"



def test_end_to_end_backup_forget_restore_reconcile_autodream_new_chat_never_resurrects(pool, tmp_path: Path):
    """Full G1.5 + G5.5 proof on isolated PostgreSQL:
    backup -> forget User A session S1 -> restore DB from backup -> reconcile tombstone ->
    run AutoDream -> new chat memory_snapshot NEVER contains forgotten secret, while User B stays intact."""
    make_user(pool, "uA")
    make_user(pool, "uB")
    w = build_forget_world(pool, tmp_path)
    pg_sessions = PgSessionStore(pool)
    pg_mem = PgMemoryStore(pool)
    pg_files = PgMemoryFileStore(pool)
    tombstones = w.ledger
    forget = w.service

    secret = "绝密暗号_Z998877"
    t_old = NOW - timedelta(hours=1)

    # 1. Seed User A (S1 with secret + S2 clean + MEMORY.md with pinned + auto) and User B (SB with same secret)
    pg_sessions.create(SessionInfo(session_id="sA1", user_id="uA", page_id=None, note_concept_id=None, created_at=t_old))
    pg_sessions.append("sA1", "eA1u", "user", {"message_id": "mA1", "text": f"记住这个 {secret}"}, t_old)
    pg_sessions.append("sA1", "eA1a", "assistant", {"message_id": "aA1", "text": f"收到 {secret}"}, t_old)

    pg_sessions.create(SessionInfo(session_id="sA2", user_id="uA", page_id=None, note_concept_id=None, created_at=t_old))
    pg_sessions.append("sA2", "eA2u", "user", {"message_id": "mA2", "text": "我想学微积分积分技巧"}, t_old)
    pg_sessions.append("sA2", "eA2a", "assistant", {"message_id": "aA2", "text": "先看换元法和分部积分。"}, t_old)

    pg_sessions.create(SessionInfo(session_id="sB1", user_id="uB", page_id=None, note_concept_id=None, created_at=t_old))
    pg_sessions.append("sB1", "eB1u", "user", {"message_id": "mB1", "text": f"uB 的笔记 {secret}"}, t_old)
    pg_sessions.append("sB1", "eB1a", "assistant", {"message_id": "aB1", "text": f"uB 回答 {secret}"}, t_old)

    pg_files.put(
        "uA",
        "MEMORY",
        render_memory_doc("全局记忆", user_pinned="- 我的锁定目标：泛函分析", auto_dreamed=f"- 之前聊过 {secret}"),
        kind="index",
        actor="user",
        now=t_old,
    )

    # 2. Logical backup of sA1 session + entry rows + memory_file before forget
    with pool.connection() as conn:
        bak_sess = conn.execute("select * from assistant_session where session_id = 'sA1'").fetchall()
        bak_entries = conn.execute("select * from assistant_entry where session_id = 'sA1' order by seq").fetchall()
        bak_mem = conn.execute("select content from memory_file where user_id = 'uA' and slug = 'MEMORY'").fetchone()
    assert len(bak_sess) == 1 and len(bak_entries) == 2 and bak_mem is not None

    # 3. Forget User A's sA1 -> purges sA1, scrubs auto_dreamed, bumps forget_gen, writes external tombstone
    out_f = forget.forget_session("uA", "sA1", requested_by="test")
    assert out_f.state == "committed"
    assert pg_files.forget_generation("uA") >= 1
    assert secret not in pg_files.get("uA", "MEMORY").content  # type: ignore[union-attr]
    assert "我的锁定目标：泛函分析" in pg_files.get("uA", "MEMORY").content  # type: ignore[union-attr]

    # 4. Simulate restoring old DB backup (re-inserts sA1 and old MEMORY.md before forget, drops forgotten_session)
    with pool.connection() as conn, conn.transaction():
        conn.execute("delete from forgotten_session where session_id = 'sA1'")
        conn.execute(
            "update memory_file set content = %s where user_id = 'uA' and slug = 'MEMORY'",
            (bak_mem["content"],),
        )
    pg_sessions.create(SessionInfo(session_id="sA1", user_id="uA", page_id=None, note_concept_id=None, created_at=t_old))
    pg_sessions.append("sA1", "eA1u", "user", {"message_id": "mA1", "text": f"记住这个 {secret}"}, t_old)
    pg_sessions.append("sA1", "eA1a", "assistant", {"message_id": "aA1", "text": f"收到 {secret}"}, t_old)

    # 5. Reconcile from external tombstone ledger -> re-deletes resurfaced sA1 & re-scrubs auto_dreamed!
    from evowiki.memory import tombstone

    tombstone.reconcile(pool, tombstones, forget)
    assert pg_sessions.entries("sA1") == []
    assert secret not in pg_files.get("uA", "MEMORY").content  # type: ignore[union-attr]

    # 6. Run AutoDream for uA -> verify AutoDream NEVER sees sA1 or secret, updates auto_dreamed from sA2 only!
    seen_session_payloads: list[str] = []

    class _InspectingDreamGateway:
        def __init__(self) -> None:
            self.step = 0

        def converse(self, role: str, request: Any, *, account: Any = None):
            self.step += 1
            for m in request.messages:
                if m.role == "tool":
                    seen_session_payloads.append(m.text)
            if self.step == 1:
                return ChatTurn(tool_calls=(ToolCall(id="d1", name="search_new_sessions", args={}),)), object()
            if self.step == 2:
                return ChatTurn(tool_calls=(ToolCall(id="d2", name="write_memory_file", args={
                    "slug": "MEMORY", "title": "全局记忆", "auto_dreamed": "- 正在学习微积分换元法与分部积分",
                }),)), object()
            return ChatTurn(text="整理完毕"), object()

    dream_out = run_autodream(
        user_id="uA",
        gateway=_InspectingDreamGateway(),  # type: ignore[arg-type]
        sessions=pg_sessions,
        memory_store=pg_mem,
        files_store=pg_files,
        clock=lambda: NOW,
        manual=True,
    )
    assert dream_out.status == "ok", dream_out
    assert dream_out.sessions_scanned == 1  # ONLY sA2, NOT forgotten sA1!
    assert all(secret not in txt for txt in seen_session_payloads)

    # 7. New chat memory_snapshot for uA contains pinned + sA2 auto summary, ZERO secret; uB untouched!
    ports = MemoryPorts(store=pg_mem, embedder=None, sessions=pg_sessions, clock=lambda: NOW, files=pg_files)
    snap_a = ports.memory_snapshot("uA")
    assert "我的锁定目标：泛函分析" in snap_a
    assert "微积分换元法" in snap_a
    assert secret not in snap_a

    # User B's session with the same word is completely untouched!
    b_entries = pg_sessions.entries("sB1")
    assert len(b_entries) == 2
    assert secret in b_entries[0].payload["text"]


def test_p0_01_autodream_commit_orders_partial_rollback_and_stale_run(pool, tmp_path: Path):
    """verify both commit orders (forget-first and autodream-first),
    atomic rollback on partial version conflict, and stale run rejection from fresh connections."""
    from evowiki.memory.files_store import StagedMemoryOp
    from evowiki.memory.forget import RsiHarnessForget

    make_user(pool, "u_race")
    w = build_forget_world(pool, tmp_path, harness=RsiHarnessForget())
    sessions = PgSessionStore(pool)
    mem_store = PgMemoryStore(pool)
    files = PgMemoryFileStore(pool)

    # Seed old-auto topic + session with secret
    t0 = NOW - timedelta(hours=2)
    files.put(
        "u_race",
        "old-auto",
        render_memory_doc("旧主题", auto_dreamed="- 旧自动内容"),
        kind="topic",
        actor="autodream",
        now=t0,
    )
    sessions.create(SessionInfo(session_id="s_race_1", user_id="u_race", page_id=None, note_concept_id=None, created_at=t0))
    sessions.append("s_race_1", "er1u", "user", {"message_id": "mr1", "text": "ForgetRaceToken_A1"}, t0)
    sessions.append("s_race_1", "er1a", "assistant", {"message_id": "ar1", "text": "收到"}, t0)

    # Order 1: Forget commits during AutoDream LLM loop -> NEITHER write NOR delete may land!
    class _ForgetDuringLLM:
        step = 0

        def converse(self, role, req, *, account=None):
            self.step += 1
            if self.step == 1:
                return ChatTurn(tool_calls=(ToolCall(id="g1", name="search_new_sessions", args={}),)), object()
            if self.step == 2:
                assert w.service.forget_session("u_race", "s_race_1", requested_by="test").state == "committed"
                return ChatTurn(
                    tool_calls=(
                        ToolCall(id="w1", name="write_memory_file", args={"slug": "MEMORY", "title": "全局", "auto_dreamed": "- ForgetRaceToken_A1"}),
                        ToolCall(id="d1", name="delete_memory_file", args={"slug": "old-auto"}),
                    )
                ), object()
            return ChatTurn(text="done"), object()

    out1 = run_autodream(
        user_id="u_race",
        gateway=_ForgetDuringLLM(),  # type: ignore[arg-type]
        sessions=sessions,
        memory_store=mem_store,
        files_store=files,
        clock=lambda: NOW,
        manual=True,
    )
    assert out1.status == "aborted_forget_race"
    assert out1.files_written == () and out1.files_deleted == ()
    # Re-read from fresh store instance (new connection)
    fresh = PgMemoryFileStore(pool)
    assert fresh.get("u_race", "MEMORY") is None
    assert fresh.get("u_race", "old-auto") is not None

    # Order 2: AutoDream commits FIRST, then Forget commits SECOND -> auto_dreamed scrubbed, user_pinned intact!
    sessions.create(SessionInfo(session_id="s_race_2", user_id="u_race", page_id=None, note_concept_id=None, created_at=t0 + timedelta(minutes=5)))
    sessions.append("s_race_2", "er2u", "user", {"message_id": "mr2", "text": "ForgetRaceToken_B2"}, t0 + timedelta(minutes=5))
    sessions.append("s_race_2", "er2a", "assistant", {"message_id": "ar2", "text": "好的"}, t0 + timedelta(minutes=5))
    files.put(
        "u_race",
        "MEMORY",
        render_memory_doc("全局", user_pinned="- 保留用户手写"),
        kind="index",
        actor="user",
        now=t0,
    )
    gw2 = _ScriptedDreamGateway([
        ChatTurn(tool_calls=(ToolCall(id="w2", name="write_memory_file", args={"slug": "MEMORY", "title": "全局", "auto_dreamed": "- ForgetRaceToken_B2\n- 保留无关总结"}),)),
        ChatTurn(text="done"),
    ])
    out2 = run_autodream(
        user_id="u_race", gateway=gw2,  # type: ignore[arg-type]
        sessions=sessions, memory_store=mem_store, files_store=files, clock=lambda: NOW, manual=True,
    )
    assert out2.status == "ok" and "MEMORY" in out2.files_written
    assert "ForgetRaceToken_B2" in fresh.get("u_race", "MEMORY").content  # type: ignore[union-attr]
    assert w.service.forget_session("u_race", "s_race_2", requested_by="test").state == "committed"
    after_mem = fresh.get("u_race", "MEMORY")
    assert after_mem is not None
    assert "ForgetRaceToken_B2" not in after_mem.content
    assert "保留用户手写" in after_mem.content
    assert "保留无关总结" in after_mem.content

    # Partial failure rollback: staged op 1 (new topic) + op 2 (stale MEMORY version) -> NEITHER lands!
    gen = fresh.forget_generation("u_race")
    assert fresh.try_claim_autodream("u_race", "run_partial", now=NOW)
    wm_before = fresh.get_autodream_state("u_race").watermark_seq
    res_conflict = fresh.commit_autodream(
        "u_race",
        "run_partial",
        expected_forget_gen=gen,
        ops=(
            StagedMemoryOp(op="write", slug="topic-atomic", base_version=0, kind="topic", title="原子", content=render_memory_doc("原子", auto_dreamed="- a")),
            StagedMemoryOp(op="write", slug="MEMORY", base_version=0, kind="index", title="全局", content=render_memory_doc("全局", auto_dreamed="- stale")),
        ),
        now=NOW + timedelta(seconds=1),
        new_watermark_seq=wm_before + 99,
        new_watermark_at=NOW + timedelta(seconds=1),
    )
    assert res_conflict.status == "version_conflict"
    assert fresh.get("u_race", "topic-atomic") is None
    assert fresh.get_autodream_state("u_race").watermark_seq == wm_before

    # Stale run_id rejected even when autodream state is idle
    assert fresh.try_claim_autodream("u_race", "run_old", now=NOW + timedelta(seconds=10))
    assert fresh.try_claim_autodream("u_race", "run_new", now=NOW + timedelta(seconds=1000))
    assert fresh.finish_autodream("u_race", "run_new", status="ok", now=NOW + timedelta(seconds=1001), new_watermark_seq=88) is True
    assert fresh.finish_autodream("u_race", "run_old", status="ok", now=NOW + timedelta(seconds=1002), new_watermark_seq=12) is False
    stale_commit = fresh.commit_autodream(
        "u_race",
        "run_old",
        expected_forget_gen=gen,
        ops=(StagedMemoryOp(op="write", slug="topic-stale", base_version=0, kind="topic", title="旧", content=render_memory_doc("旧", auto_dreamed="- x")),),
        now=NOW + timedelta(seconds=1003),
        new_watermark_seq=12,
        new_watermark_at=NOW + timedelta(seconds=1003),
    )
    assert stale_commit.status == "stale_run"
    assert fresh.get("u_race", "topic-stale") is None
    assert fresh.get_autodream_state("u_race").watermark_seq == 88


def test_p0_02_rsi_forget_session_item_delayed_and_user_isolation(pool, tmp_path: Path):
    """verify rsi_weak_signal and harness_failed_mutation forget cleanup across
    session forget, single-item forget, delayed writes, replay, and strict cross-user isolation."""
    from evowiki.contracts.h1_rules import FailedMutation
    from evowiki.memory.forget import RsiHarnessForget
    from evowiki.memory.store import Item
    from evowiki.store.harness_rsi_ledger import PgHarnessRsiStore, WeakSignalRecord

    make_user(pool, "u_rsi_a")
    make_user(pool, "u_rsi_b")
    w = build_forget_world(pool, tmp_path, harness=RsiHarnessForget())
    sessions = PgSessionStore(pool)
    mem_store = PgMemoryStore(pool)
    rsi = PgHarnessRsiStore(pool)
    t0 = NOW - timedelta(hours=1)

    # Both users share the SAME session text and even a colliding weak-signal session_id string
    sessions.create(SessionInfo(session_id="sid_a_only", user_id="u_rsi_a", page_id=None, note_concept_id=None, created_at=t0))
    sessions.append("sid_a_only", "ea1", "user", {"message_id": "ma1", "text": "PrivateRsiTerm_771"}, t0)
    sessions.create(SessionInfo(session_id="sid_b_only", user_id="u_rsi_b", page_id=None, note_concept_id=None, created_at=t0))
    sessions.append("sid_b_only", "eb1", "user", {"message_id": "mb1", "text": "PrivateRsiTerm_771"}, t0)

    rsi.record_weak_signal(WeakSignalRecord(
        signal_id="ws_a_sess", user_id="u_rsi_a", failure_class="too_verbose", kind="skipped_section",
        session_id="sid_a_only", local_day=t0.date(), summary="generic without secret", created_at=t0,
    ))
    rsi.record_weak_signal(WeakSignalRecord(
        signal_id="ws_a_text", user_id="u_rsi_a", failure_class="too_verbose", kind="skipped_section",
        session_id="other_sess", local_day=t0.date(), summary="mentions PrivateRsiTerm_771", created_at=t0,
    ))
    rsi.record_weak_signal(WeakSignalRecord(
        signal_id="ws_b_same_sid", user_id="u_rsi_b", failure_class="too_verbose", kind="skipped_section",
        session_id="sid_a_only", local_day=t0.date(), summary="mentions PrivateRsiTerm_771", created_at=t0,
    ))
    rsi.record_failed_mutation("u_rsi_a", FailedMutation(
        mutation_id="fm_a_1", scope="H1.assistant", summary="PrivateRsiTerm_771 fail",
        failed_stage="L0_static", why="sid_a_only failed", created_at=t0,
    ))
    rsi.record_failed_mutation("u_rsi_b", FailedMutation(
        mutation_id="fm_b_1", scope="H1.assistant", summary="PrivateRsiTerm_771 fail",
        failed_stage="L0_static", why="sid_a_only failed", created_at=t0,
    ))

    # 1. Session forget removes both User A's session-linked AND term-linked rows, leaving User B intact
    assert w.service.forget_session("u_rsi_a", "sid_a_only", requested_by="test").state == "committed"
    assert rsi.list_weak_signals("u_rsi_a") == []
    assert rsi.list_failed_mutations("u_rsi_a", now=NOW) == []
    assert [r.signal_id for r in rsi.list_weak_signals("u_rsi_b")] == ["ws_b_same_sid"]
    assert [m.mutation_id for m in rsi.list_failed_mutations("u_rsi_b", now=NOW)] == ["fm_b_1"]

    # 2. Delayed task trying to write weak signal for forgotten session is blocked for u_rsi_a, allowed for u_rsi_b
    rsi.record_weak_signal(WeakSignalRecord(
        signal_id="ws_a_late", user_id="u_rsi_a", failure_class="too_verbose", kind="skipped_section",
        session_id="sid_a_only", local_day=NOW.date(), summary="late write", created_at=NOW,
    ))
    assert rsi.list_weak_signals("u_rsi_a") == []
    rsi.record_weak_signal(WeakSignalRecord(
        signal_id="ws_b_late", user_id="u_rsi_b", failure_class="too_verbose", kind="skipped_section",
        session_id="sid_a_only", local_day=NOW.date(), summary="u_b allowed", created_at=NOW,
    ))
    assert len(rsi.list_weak_signals("u_rsi_b")) == 2

    # 3. Single-item forget scrubs weak signals and failed mutations mentioning that item's content
    mem_store.put_item(Item(
        item_id="it_rsi_1", user_id="u_rsi_a", kind="decision", content="ItemSecret_882",
        provenance="explicit_history",
        scope_type="global", status="active",
        session_id="other_sess", evidence=(), valid_from=t0, created_at=t0,
    ))
    rsi.record_weak_signal(WeakSignalRecord(
        signal_id="ws_a_item", user_id="u_rsi_a", failure_class="tone", kind="immediate_rewrite",
        session_id="other_sess", local_day=t0.date(), summary="rewrote ItemSecret_882", created_at=t0,
    ))
    rsi.record_failed_mutation("u_rsi_a", FailedMutation(
        mutation_id="fm_a_item", scope="H1.assistant", summary="ItemSecret_882 rule",
        failed_stage="L1_probe", why="rejected", created_at=t0,
    ))
    assert w.service.forget_item("u_rsi_a", "it_rsi_1", requested_by="test") == "committed"
    assert rsi.list_weak_signals("u_rsi_a") == []
    assert rsi.list_failed_mutations("u_rsi_a", now=NOW) == []
    # User B remains completely intact
    assert len(rsi.list_weak_signals("u_rsi_b")) == 2
    assert len(rsi.list_failed_mutations("u_rsi_b", now=NOW)) == 1


def test_a_long_file_is_read_in_parts_and_not_rewritten_from_one_of_them():
    from evowiki.agent.tools import ToolContext
    from evowiki.memory.autodream import _build_dream_tools, _DreamStaging
    from evowiki.memory.files_store import InMemoryMemoryFileStore
    from evowiki.memory.markdown import AUTO_END, AUTO_START, PINNED_END, PINNED_START

    files = InMemoryMemoryFileStore()
    lines = "\n".join(f"- 第{i}条" + "字" * 700 for i in range(18))
    files.put("u1", "math", f"# 数学\n{PINNED_START}\n- 他写的\n{PINNED_END}\n{AUTO_START}\n{lines}\n{AUTO_END}\n",
              kind="topic", title="数学", actor="user", expected_version=0, now=NOW)
    staging = _DreamStaging("u1", files, lambda: NOW)
    tools = {t.spec.name: t for t in _build_dream_tools(staging=staging, pages=[], read=set())}
    ctx = ToolContext(user_id="u1", session_id="s")
    write = lambda: tools["write_memory_file"].run({"slug": "math", "auto_dreamed": "- 精简后"}, ctx)
    first = tools["read_memory_file"].run({"slug": "math"}, ctx)
    assert first.error is None and "part=2" in first.content and "第17条" not in first.content
    assert "还没读第 2 部分" in write().error
    assert "第17条" in tools["read_memory_file"].run({"slug": "math", "part": 2}, ctx).content
    assert write().error is None
