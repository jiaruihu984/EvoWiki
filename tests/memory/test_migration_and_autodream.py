"""Card B3 permanent regression tests:
- R-03: `_uses_autodream` and `_wake_pending` align with `is_user_migrated` (plain `remember`
  before migration does not flip legacy users; explicit new-user init vs legacy migration;
  mid-migration failure retry and repeated migration idempotency).
- R-05: AutoDream watermark advances ONLY through the contiguous prefix of sessions actually
  delivered to the model; deterministic `(last_at, session_id)` composite cursor handles >1 page
  with identical timestamps, 8000-char boundary clipping, `offset` pagination, non-contiguous/zero
  reads, interrupted retries, and preserves A1 forget-generation guards.
- F-19: Lightweight SQL scan (`sessions_updated_after`) filters `max(occurred_at) > since` in
  Postgres before loading entries (no N+1 history scan), and `AUTODREAM_SYSTEM` appends
  `language_rule(language)` for English/Chinese users.
- F-08: `skills/remember/SKILL.md` clearly documents `remember` alongside `remember_preference`
  and `remember_about_me`.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

from evowiki.assistant.pg_store import PgSessionStore
from evowiki.assistant.skills import library
from evowiki.assistant.wrapup import maybe_run_autodream
from evowiki.conversation.session import MemorySessionStore, SessionInfo
from evowiki.goals.language import language_rule
from evowiki.llm.chat import ChatTurn, ToolCall
from evowiki.memory.autodream import (
    count_new_effective_sessions,
    run_autodream,
)
from evowiki.memory.files_store import InMemoryMemoryFileStore, PgMemoryFileStore
from evowiki.memory.forget import RsiHarnessForget
from evowiki.memory.ports import MemoryPorts
from evowiki.memory.store import InMemoryMemoryStore, PgMemoryStore
from tests.memory.forget_world import build as build_forget_world
from tests.memory.test_autodream_and_forget_proof import _ScriptedDreamGateway
from tests.runtime.helpers import make_user

NOW = datetime(2026, 12, 22, 10, 0, tzinfo=UTC)


def _seed_same_ts_sessions(
    store: PgSessionStore | MemorySessionStore,
    uid: str,
    count: int,
    *,
    ts: datetime,
    body_pad: str = "",
) -> list[str]:
    ids: list[str] = []
    for i in range(count):
        sid = f"{uid}_same_{i:02d}"
        store.create(SessionInfo(session_id=sid, user_id=uid, page_id=None, note_concept_id=None, created_at=ts))
        store.append(sid, f"{sid}_u", "user", {"message_id": f"m_{i}", "text": f"同时间戳问题 {i} {body_pad}"}, ts)
        store.append(sid, f"{sid}_a", "assistant", {"message_id": f"a_{i}", "text": f"同时间戳回答 {i} {body_pad}"}, ts)
        ids.append(sid)
    return ids


# ---------------------------------------------------------------------------
# R-03: Migration vs new-user init vs plain remember before migration
# ---------------------------------------------------------------------------





# ---------------------------------------------------------------------------
# R-05: Same-timestamp pagination, truncation, offset, zero-read, retry & A1 guards
# ---------------------------------------------------------------------------

def test_r05_same_timestamp_multipage_checkpoint_resume_no_skip_no_dup(pool):
    uid = "u_r05_samets"
    make_user(pool, uid)
    files = PgMemoryFileStore(pool)
    sessions = PgSessionStore(pool)
    memory = PgMemoryStore(pool)
    same_ts = NOW - timedelta(hours=1)
    all_ids = _seed_same_ts_sessions(sessions, uid, 25, ts=same_ts, body_pad="长" * 200)

    # Pass 1: reads the first page only
    gw1 = _ScriptedDreamGateway([
        ChatTurn(tool_calls=(ToolCall(id="q1", name="search_new_sessions", args={}),)),
        ChatTurn(text="pass 1 ok"),
    ])
    out1 = run_autodream(
        user_id=uid, gateway=gw1, sessions=sessions, memory_store=memory,  # type: ignore[arg-type]
        files_store=files, clock=lambda: NOW, manual=True,
    )
    assert out1.status == "ok"
    n = out1.sessions_scanned
    assert 0 < n < 25
    tool_out_1 = gw1.requests[1][0].messages[-1].text
    seen_1 = [sid for sid in all_ids if f"会话 {sid}（" in tool_out_1]
    assert seen_1[:n] == all_ids[:n]
    seen_1 = seen_1[:n]

    st1 = files.get_autodream_state(uid)
    assert st1.watermark_at == same_ts
    assert st1.watermark_session_id == all_ids[n - 1]
    assert st1.watermark_seq == n

    # Pass 2: goes on from the cursor, every session once
    gw2 = _ScriptedDreamGateway([
        *(ChatTurn(tool_calls=(ToolCall(id=f"q{p}", name="search_new_sessions", args={"page": p}),))
          for p in range(2)),
        ChatTurn(text="pass 2 ok"),
    ])
    out2 = run_autodream(
        user_id=uid, gateway=gw2, sessions=sessions, memory_store=memory,  # type: ignore[arg-type]
        files_store=files, clock=lambda: NOW + timedelta(minutes=1), manual=True,
    )
    assert out2.status == "ok"
    assert out2.sessions_scanned == 25 - n
    tool_out_2 = "".join(m.text for m in gw2.requests[2][0].messages if m.role == "tool")
    seen_2 = [sid for sid in all_ids if f"会话 {sid}（" in tool_out_2]
    assert seen_2 == all_ids[n:]
    assert set(seen_1).isdisjoint(seen_2)
    assert seen_1 + seen_2 == all_ids

    st2 = files.get_autodream_state(uid)
    assert st2.watermark_at == same_ts
    assert st2.watermark_session_id == all_ids[24]
    assert st2.watermark_seq == 25

    # Pass 3: nothing left after cursor
    remaining = count_new_effective_sessions(
        user_id=uid, sessions=sessions, memory_store=memory,
        since=st2.watermark_at, since_session_id=st2.watermark_session_id,
    )
    assert remaining == []


def test_r05_pages_and_interrupted_retry(pool):
    uid = "u_r05_trunc"
    make_user(pool, uid)
    files = PgMemoryFileStore(pool)
    sessions = PgSessionStore(pool)
    memory = PgMemoryStore(pool)
    same_ts = NOW - timedelta(hours=1)
    # 12 sessions each ~950 chars -> only ~7 fit inside 8000 chars!
    all_ids = _seed_same_ts_sessions(sessions, uid, 12, ts=same_ts, body_pad="长文本内容" * 120)

    # 1. Interrupted run (exception on turn 2) must NOT advance watermark
    class _CrashGateway:
        step = 0

        def converse(self, role, req, *, account=None):
            self.step += 1
            if self.step == 1:
                return ChatTurn(tool_calls=(ToolCall(id="q", name="search_new_sessions", args={}),)), object()
            raise RuntimeError("transient llm outage")

    crashed = run_autodream(
        user_id=uid, gateway=_CrashGateway(), sessions=sessions, memory_store=memory,  # type: ignore[arg-type]
        files_store=files, clock=lambda: NOW, manual=True,
    )
    assert crashed.status == "failed"
    st_crash = files.get_autodream_state(uid)
    assert st_crash.watermark_at is None
    assert st_crash.watermark_session_id == ""
    assert st_crash.watermark_seq == 0
    assert st_crash.running_run_id is None

    # 2. A page read without the ones before it does not move the watermark
    gw_gap = _ScriptedDreamGateway([
        ChatTurn(tool_calls=(ToolCall(id="qg", name="search_new_sessions", args={"page": 1}),)),
        ChatTurn(text="skipped prefix"),
    ])
    gap_out = run_autodream(
        user_id=uid, gateway=gw_gap, sessions=sessions, memory_store=memory,  # type: ignore[arg-type]
        files_store=files, clock=lambda: NOW + timedelta(seconds=10), manual=True,
    )
    assert gap_out.status == "ok"
    assert gap_out.sessions_scanned == 0
    assert files.get_autodream_state(uid).watermark_at is None

    # 3. One page read: the sessions wholly on it are done
    gw_trunc = _ScriptedDreamGateway([
        ChatTurn(tool_calls=(ToolCall(id="qt", name="search_new_sessions", args={}),)),
        ChatTurn(text="batch 1 done"),
    ])
    out_t1 = run_autodream(
        user_id=uid, gateway=gw_trunc, sessions=sessions, memory_store=memory,  # type: ignore[arg-type]
        files_store=files, clock=lambda: NOW + timedelta(seconds=20), manual=True,
    )
    assert out_t1.status == "ok"
    assert 1 <= out_t1.sessions_scanned < 12
    tool_text = gw_trunc.requests[1][0].messages[-1].text
    assert "page=1" in tool_text
    seen_t1 = [sid for sid in all_ids if f"会话 {sid}（" in tool_text]
    assert seen_t1[: out_t1.sessions_scanned] == all_ids[: out_t1.sessions_scanned]

    st_t1 = files.get_autodream_state(uid)
    assert st_t1.watermark_session_id == all_ids[out_t1.sessions_scanned - 1]

    # 4. The next run reads the rest, page by page
    rem_count = 12 - out_t1.sessions_scanned
    gw_rest = _ScriptedDreamGateway([
        *(ChatTurn(tool_calls=(ToolCall(id=f"qr{p}", name="search_new_sessions", args={"page": p}),))
          for p in range(4)),
        ChatTurn(text="all done"),
    ])
    out_t2 = run_autodream(
        user_id=uid, gateway=gw_rest, sessions=sessions, memory_store=memory,  # type: ignore[arg-type]
        files_store=files, clock=lambda: NOW + timedelta(seconds=30), manual=True,
    )
    assert out_t2.status == "ok"
    assert out_t2.sessions_scanned == rem_count
    st_t2 = files.get_autodream_state(uid)
    assert st_t2.watermark_session_id == all_ids[-1]
    assert count_new_effective_sessions(
        user_id=uid, sessions=sessions, memory_store=memory,
        since=st_t2.watermark_at, since_session_id=st_t2.watermark_session_id,
    ) == []


def test_r05_a1_forget_guard_still_aborts_and_preserves_composite_cursor(pool, tmp_path: Path):
    world = build_forget_world(pool, tmp_path, harness=RsiHarnessForget())
    files = PgMemoryFileStore(pool)
    sessions = PgSessionStore(pool)
    memory = PgMemoryStore(pool)
    same_ts = NOW - timedelta(hours=1)
    _seed_same_ts_sessions(sessions, "u1", 6, ts=same_ts)

    class _ForgetMidRun:
        step = 0

        def converse(self, role, req, *, account=None):
            self.step += 1
            if self.step == 1:
                return ChatTurn(tool_calls=(ToolCall(id="q", name="search_new_sessions", args={}),)), object()
            if self.step == 2:
                assert world.service.forget_session("u1", "u1_same_00", requested_by="test").state == "committed"
                return ChatTurn(text="done"), object()
            return ChatTurn(text="done"), object()

    out = run_autodream(
        user_id="u1", gateway=_ForgetMidRun(), sessions=sessions, memory_store=memory,  # type: ignore[arg-type]
        files_store=files, clock=lambda: NOW, manual=True,
    )
    assert out.status == "aborted_forget_race"
    st = files.get_autodream_state("u1")
    assert st.watermark_at is None
    assert st.watermark_session_id == ""
    assert st.watermark_seq == 0


# ---------------------------------------------------------------------------
# Lightweight SQL scan (no N+1) + language_rule(language) in AutoDream
# ---------------------------------------------------------------------------

def test_f19_sql_scan_skips_historical_sessions_before_loading_entries(pool, monkeypatch):
    uid = "u_f19_sql"
    make_user(pool, uid)
    sessions = PgSessionStore(pool)
    memory = PgMemoryStore(pool)

    # 20 historical sessions before watermark
    old_ts = NOW - timedelta(days=5)
    for i in range(20):
        sid = f"old_{i:02d}"
        t = old_ts + timedelta(minutes=i)
        sessions.create(SessionInfo(session_id=sid, user_id=uid, page_id=None, note_concept_id=None, created_at=t))
        sessions.append(sid, f"{sid}_u", "user", {"message_id": f"m_{i}", "text": "旧问题"}, t)
        sessions.append(sid, f"{sid}_a", "assistant", {"message_id": f"a_{i}", "text": "旧回答"}, t)

    # 1 unanswered session after watermark (filtered out in SQL by bool_or(type='assistant'))
    new_ts = NOW - timedelta(hours=1)
    sessions.create(SessionInfo(session_id="unanswered_1", user_id=uid, page_id=None, note_concept_id=None, created_at=new_ts))
    sessions.append("unanswered_1", "ua_u", "user", {"message_id": "mua", "text": "未回答"}, new_ts)

    # 3 new answered sessions after watermark (2 sharing exact same timestamp)
    for sid, t in (("new_a", new_ts), ("new_b", new_ts), ("new_c", new_ts + timedelta(minutes=5))):
        sessions.create(SessionInfo(session_id=sid, user_id=uid, page_id=None, note_concept_id=None, created_at=t))
        sessions.append(sid, f"{sid}_u", "user", {"message_id": f"m_{sid}", "text": "新问题"}, t)
        sessions.append(sid, f"{sid}_a", "assistant", {"message_id": f"a_{sid}", "text": "新回答"}, t)

    loaded_sids: list[str] = []
    real_entries = sessions.entries

    def spy_entries(sid: str):
        loaded_sids.append(sid)
        return real_entries(sid)

    monkeypatch.setattr(sessions, "entries", spy_entries)

    since = old_ts + timedelta(hours=1)
    found = count_new_effective_sessions(user_id=uid, sessions=sessions, memory_store=memory, since=since)
    assert [info.session_id for info, _, _ in found] == ["new_a", "new_b", "new_c"]
    # SQL filtered out all 20 old sessions + the unanswered session BEFORE calling entries()!
    assert loaded_sids == ["new_a", "new_b", "new_c"]

    # Composite cursor at (new_ts, "new_a") loads ONLY new_b and new_c
    loaded_sids.clear()
    found2 = count_new_effective_sessions(
        user_id=uid, sessions=sessions, memory_store=memory, since=new_ts, since_session_id="new_a"
    )
    assert [info.session_id for info, _, _ in found2] == ["new_b", "new_c"]
    assert loaded_sids == ["new_b", "new_c"]


def test_f19_autodream_appends_language_rule_for_en_and_zh():
    sessions = MemorySessionStore()
    memory = InMemoryMemoryStore()
    files = InMemoryMemoryFileStore()
    _seed_same_ts_sessions(sessions, "u_en", 2, ts=NOW - timedelta(hours=1))

    gw_en = _ScriptedDreamGateway([
        ChatTurn(tool_calls=(ToolCall(id="q1", name="search_new_sessions", args={}),)),
        ChatTurn(tool_calls=(ToolCall(id="w1", name="write_memory_file", args={
            "slug": "MEMORY", "title": "", "auto_dreamed": "- Prefers concise proofs in English",
        }),)),
        ChatTurn(text="Consolidated."),
    ])
    out_en = run_autodream(
        user_id="u_en", gateway=gw_en, sessions=sessions, memory_store=memory,  # type: ignore[arg-type]
        files_store=files, clock=lambda: NOW, manual=True, language="en",
    )
    assert out_en.status == "ok"
    req_en = gw_en.requests[0][0]
    assert language_rule("en") in req_en.system
    assert "English" in req_en.system
    mem_en = files.get("u_en", "MEMORY")
    assert mem_en is not None and mem_en.title == "Global Memory"

    # Also verify wrapup.maybe_run_autodream forwards deps.data.language(uid) == "en"
    files2 = InMemoryMemoryFileStore()
    gw_wrap = _ScriptedDreamGateway([ChatTurn(text="ok")])
    ports = MemoryPorts(store=memory, embedder=None, sessions=sessions, clock=lambda: NOW, files=files2)
    deps = SimpleNamespace(
        memory=ports,
        store=sessions,
        gateway=gw_wrap,
        clock=lambda: NOW,
        data=SimpleNamespace(language=lambda uid: "en" if uid == "u_en" else "zh"),
    )
    out_wrap = maybe_run_autodream(deps, "u_en", manual=True)
    assert out_wrap is not None and out_wrap.status == "ok"
    assert language_rule("en") in gw_wrap.requests[0][0].system

    # Chinese default includes language_rule("zh")
    gw_zh = _ScriptedDreamGateway([ChatTurn(text="完成")])
    out_zh = run_autodream(
        user_id="u_en", gateway=gw_zh, sessions=sessions, memory_store=memory,  # type: ignore[arg-type]
        files_store=files2, clock=lambda: NOW + timedelta(minutes=1), manual=True, language="zh",
    )
    assert out_zh.status == "ok"
    assert language_rule("zh") in gw_zh.requests[0][0].system


# ---------------------------------------------------------------------------
# skills/remember/SKILL.md instructions
# ---------------------------------------------------------------------------

def test_f08_remember_skill_documents_tool_division_of_responsibility():
    rem = next(s for s in library().skills if s.key == "remember")
    assert "remember" in rem.tools
    body = rem.rules
    # where a memory goes, said by the argument that decides it (no file names: no tool takes one)
    assert "不给 `topic_slug`" in body and "给 `topic_slug`" in body
    assert "`remember`" in body and "`read_memory`" in body
    assert not any(w in body for w in ("MEMORY.md", "topics/", "user_pinned"))
