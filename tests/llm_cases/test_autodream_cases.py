"""memory.autodream (autodream@v1, src/evowiki/memory/autodream.py) offline cases, fakes only.

Information flow & invariants:
- Trigger gate requires `(elapsed >= 24h AND new_effective_sessions >= 5) OR manual=True`.
- `run_autodream` sends `purpose == "memory.autodream"` billed to `Account(user_id=..., group="curator")`,
  carries `AUTODREAM_SYSTEM` (4-step consolidation + untrusted-session safety rule), and respects
  `MAX_TOOL_CALLS == 12`.
- Code-level guards protect `user_pinned` verbatim on writes and reject deletion of `MEMORY.md`
  or any topic carrying `user_pinned`, while allowing deletion of obsolete auto-only topics.
- Forget-paused state and active single-flight claims abort before making any LLM call.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

from evowiki.conversation.session import MemorySessionStore, SessionInfo
from evowiki.llm.chat import ChatTurn, ToolCall
from evowiki.llm.usage import Account
from evowiki.memory.autodream import (
    AUTODREAM_PURPOSE,
    AUTODREAM_SYSTEM,
    MAX_TOOL_CALLS,
    run_autodream,
    should_run_autodream,
)
from evowiki.memory.files_store import AutoDreamState, InMemoryMemoryFileStore
from evowiki.memory.forget import Hidden
from evowiki.memory.markdown import render_memory_doc
from evowiki.memory.store import InMemoryMemoryStore

NOW = datetime(2026, 12, 21, 18, 0, tzinfo=UTC)


class _ScriptedDreamGateway:
    def __init__(self, turns: list[ChatTurn]) -> None:
        self._turns = list(turns)
        self.calls: list[tuple[str, Any, Account | None]] = []

    def converse(self, role: str, request: Any, *, account: Account | None = None):
        self.calls.append((role, request, account))
        if not self._turns:
            return ChatTurn(text="整理完成。"), object()
        return self._turns.pop(0), object()


def _seed_sessions(store: MemorySessionStore, uid: str, n: int) -> None:
    base = NOW - timedelta(hours=2)
    for i in range(n):
        sid = f"{uid}_s{i}"
        t = base + timedelta(minutes=i + 1)
        store.create(SessionInfo(session_id=sid, user_id=uid, page_id=None, note_concept_id=None, created_at=t))
        store.append(sid, f"eu_{i}", "user", {"message_id": f"m{i}", "text": f"线性代数第 {i} 讲：矩阵秩"}, t)
        store.append(sid, f"ea_{i}", "assistant", {"message_id": f"a{i}", "text": f"第 {i} 讲重点是秩与列空间。"}, t)


def test_autodream_gate_requires_interval_and_session_count_unless_manual():
    assert AUTODREAM_PURPOSE == "memory.autodream"
    recent = AutoDreamState(user_id="u1", last_run_at=NOW - timedelta(hours=3))
    assert should_run_autodream(recent, now=NOW, new_effective_sessions=6, manual=False)[0] is False
    assert should_run_autodream(recent, now=NOW, new_effective_sessions=1, manual=True)[0] is True

    due = AutoDreamState(user_id="u1", last_run_at=NOW - timedelta(hours=25))
    assert should_run_autodream(due, now=NOW, new_effective_sessions=4, manual=False)[0] is False
    assert should_run_autodream(due, now=NOW, new_effective_sessions=5, manual=False)[0] is True


def test_autodream_consolidates_protects_user_pinned_and_bills_curator():
    sessions = MemorySessionStore()
    mem_store = InMemoryMemoryStore()
    files = InMemoryMemoryFileStore()
    _seed_sessions(sessions, "u1", 5)

    files.put(
        "u1", "MEMORY",
        render_memory_doc("全局记忆", user_pinned="- 锁定：先直觉后公式"),
        kind="index", actor="user", now=NOW - timedelta(days=2),
    )
    files.put(
        "u1", "pinned-topic",
        render_memory_doc("手写主题", user_pinned="- 不可删"),
        kind="topic", actor="user", now=NOW - timedelta(days=2),
    )
    files.put(
        "u1", "old-auto",
        render_memory_doc("过期自动主题", auto_dreamed="- 旧记录"),
        kind="topic", actor="autodream", now=NOW - timedelta(days=2),
    )

    gw = _ScriptedDreamGateway([
        ChatTurn(tool_calls=(ToolCall(id="c1", name="read_memory_file", args={"slug": "MEMORY"}),)),
        ChatTurn(tool_calls=(ToolCall(id="c2", name="search_new_sessions", args={}),)),
        ChatTurn(tool_calls=(ToolCall(id="c3", name="write_memory_file", args={
            "slug": "MEMORY", "title": "全局记忆", "auto_dreamed": "- 近期学习线性代数矩阵秩",
        }),)),
        ChatTurn(tool_calls=(
            ToolCall(id="c4", name="delete_memory_file", args={"slug": "pinned-topic"}),
            ToolCall(id="c5", name="delete_memory_file", args={"slug": "old-auto"}),
        )),
        ChatTurn(text="四步整理完成。"),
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
    assert out.status == "ok" and out.sessions_scanned == 5 and out.tool_calls <= MAX_TOOL_CALLS
    assert out.files_deleted == ("old-auto",)
    assert gw.calls
    for _, req, acct in gw.calls:
        assert req.purpose == "memory.autodream"
        assert req.system.startswith(AUTODREAM_SYSTEM)
        assert acct == Account(user_id="u1", group="curator")

    mem = files.get("u1", "MEMORY")
    assert mem is not None and "- 锁定：先直觉后公式" in mem.content and "线性代数矩阵秩" in mem.content
    assert files.get("u1", "pinned-topic") is not None
    assert files.get("u1", "old-auto") is None


def test_autodream_aborts_on_single_flight_claim_or_forget_pause(monkeypatch):
    sessions = MemorySessionStore()
    mem_store = InMemoryMemoryStore()
    files = InMemoryMemoryFileStore()
    _seed_sessions(sessions, "u1", 5)
    gw = _ScriptedDreamGateway([])

    assert files.try_claim_autodream("u1", "in-flight", now=NOW) is True
    dup = run_autodream(
        user_id="u1", gateway=gw, sessions=sessions, memory_store=mem_store,  # type: ignore[arg-type]
        files_store=files, clock=lambda: NOW, manual=True,
    )
    assert dup.status == "already_running" and not gw.calls
    files.finish_autodream("u1", "in-flight", status="ok", now=NOW)

    monkeypatch.setattr(mem_store, "hidden", lambda uid: Hidden(paused=True))
    paused = run_autodream(
        user_id="u1", gateway=gw, sessions=sessions, memory_store=mem_store,  # type: ignore[arg-type]
        files_store=files, clock=lambda: NOW, manual=True,
    )
    assert paused.status == "paused_for_forget" and not gw.calls
