"""Race boundaries between forget and the two background memory writers."""

from datetime import timedelta

import pytest

from evowiki.llm.chat import ChatTurn, ToolCall
from evowiki.memory import autodream
from evowiki.memory.files_store import PgMemoryFileStore
from evowiki.memory.forget import RsiHarnessForget
from evowiki.memory.store import PgMemoryStore
from tests.memory.generation import bump_forget_generation
from tests.memory.test_autodream_and_forget_proof import (
    NOW,
    PgSessionStore,
    _ScriptedDreamGateway,
    _seed_sessions,
    build_forget_world,
)


@pytest.mark.parametrize("phase", ["scan", "tool", "control"])
def test_dream_snapshot_checked_before_each_call(pool, tmp_path, monkeypatch, phase):
    world = build_forget_world(pool, tmp_path, harness=RsiHarnessForget())
    files = PgMemoryFileStore(pool)
    sessions = PgSessionStore(pool)
    _seed_sessions(sessions, "u1", 5, base_time=NOW - timedelta(hours=2))
    scan = autodream.count_new_effective_sessions
    scans = []
    states = []

    def forget():
        states.append(world.service.forget_session("u1", "u1_s0", requested_by="test").state)

    def interleave(**kwargs):
        result = scan(**kwargs)
        scans.append(len(result))
        if len(scans) == 2 and phase == "scan":
            forget()
        return result

    monkeypatch.setattr(autodream, "count_new_effective_sessions", interleave)

    class Gateway(_ScriptedDreamGateway):
        def converse(self, role, request, *, account=None):
            reply = super().converse(role, request, account=account)
            if phase == "tool" and len(self.requests) == 1:
                forget()
            return reply

    gateway = Gateway([ChatTurn(tool_calls=(ToolCall(id="g", name="search_new_sessions", args={}),))])
    out = autodream.run_autodream(
        user_id="u1", gateway=gateway, sessions=sessions, memory_store=PgMemoryStore(pool),
        files_store=files, clock=lambda: NOW,
    )
    state = files.get_autodream_state("u1")
    assert state.running_run_id is None
    assert len(gateway.requests) == {"scan": 0, "tool": 1, "control": 2}[phase]
    if phase == "control":
        assert out.status == "ok"
        assert state.watermark_seq > 0
    else:
        assert states == ["committed"]
        assert out.status == "aborted_forget_race"
        assert state.watermark_seq == 0 and state.watermark_at is None
        assert files.get("u1", "MEMORY") is None


@pytest.mark.parametrize("phase", ["before_call", "pending", "before_save", "control"])
def test_prepared_after_forget(pool, tmp_path, monkeypatch, phase):
    import tests.assistant.test_async_compact as c

    world = build_forget_world(pool, tmp_path, harness=RsiHarnessForget())
    store = PgSessionStore(pool)
    files = PgMemoryFileStore(pool)
    info = c._seed_session(store, sid="review_compact", turns=8, body_chars=300)
    entries = store.entries(info.session_id)
    st = c.fold(info, entries)
    policy = c.CompactPolicy(
        history_budget=800, keep_turns=4, keep_budget=600, hard_cap=10000, summary_max_tokens=400
    )
    orig = files.save_prepared_compact
    states = []

    def delayed(item):
        states.append(
            world.service.forget_session("u1", info.session_id, requested_by="review").state
        )
        orig(item)

    snapshot_gen = files.forget_generation("u1")
    if phase == "before_save":
        monkeypatch.setattr(files, "save_prepared_compact", delayed)
    elif phase == "before_call":
        # The session is still present, but its snapshot predates a forget.
        bump_forget_generation(files, "u1")
    elif phase == "pending":
        world.service.request_session("u1", info.session_id, requested_by="test")

    gateway = c._StubCompactGateway()
    comp = c.AsyncCompactor()
    try:
        assert comp.maybe_schedule(
            st,
            gateway=gateway,
            snapshot_gen=snapshot_gen,
            files_store=files,
            user_id="u1",
            session_id=info.session_id,
            session_version=c.session_version(entries),
            old_epoch=0,
            policy=policy,
            clock=lambda: c.NOW,
        )
        assert comp.wait_if_running("u1", info.session_id, timeout_s=10)
        if phase == "before_save":
            assert states == ["committed"]
            assert not store.entries(info.session_id)
        assert len(gateway.calls) == (0 if phase in ("before_call", "pending") else 1)
        entry = files.get_prepared_compact(info.session_id)
        if phase == "control":
            assert entry is not None and entry.forget_generation == snapshot_gen
        else:
            assert entry is None
    finally:
        comp.shutdown(wait=True)
