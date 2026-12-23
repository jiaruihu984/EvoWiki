from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from evowiki.agent.tools import ToolContext
from evowiki.assistant.tools.memory import ReadMemoryTool, RememberTool
from evowiki.memory.files_store import PgMemoryFileStore
from evowiki.memory.ports import MemoryPorts
from evowiki.service.rsi_runs import _memory_items
from evowiki.wikiapp.refine_spec import render_memory_snapshot_for_user
from tests.memory.forget_world import build


@pytest.mark.parametrize("phase", ["before", "pending", "failed", "committed"])
def test_consumer_boundary(pool, tmp_path, phase):
    w = build(pool, tmp_path)
    files = PgMemoryFileStore(pool)
    ports = MemoryPorts(
        store=w.mem,
        embedder=None,
        sessions=w.sessions,
        clock=lambda: datetime.now(UTC),
        files=files,
    )
    marker = "ZebraArchive901"
    assert (
        RememberTool(ports)
        .run(
            {"content": marker, "scope": "global"},
            ToolContext(user_id="u1", session_id="A"),
        )
        .error
        is None
    )
    if phase != "before":
        rid = w.service.request_session("u1", "A", revoke_rule_ids=["si1"], requested_by="test")
        if phase == "failed":
            w.harness.fail = RuntimeError("retry")
        if phase != "pending":
            assert w.service.run(rid).state == phase
    ctx = ToolContext(user_id="u1", session_id="C")
    values = {
        "read_memory": ReadMemoryTool(ports).run({"topic_slug": "MEMORY"}, ctx).content,
        "page": render_memory_snapshot_for_user(files, "u1"),
        "rubric": str(_memory_items(SimpleNamespace(memory_files=files, pool=pool), "u1")),
    }
    seen = [k for k, v in values.items() if marker in v]
    if phase in ("pending", "failed"):
        version = files.get("u1", "MEMORY").version
        out = RememberTool(ports).run(
            {"content": "AnotherEntry", "scope": "global"}, ctx
        )
        assert out.error
        assert files.get("u1", "MEMORY").version == version
    assert seen == (list(values) if phase == "before" else [])


def test_frozen_snapshot_and_outbound_request_invalidated(pool, tmp_path):
    from evowiki.assistant.loop.context import EpochSnapshotCache
    from evowiki.assistant.loop.runner import _memory_send_guard, _resolve_epoch_memory
    from evowiki.llm.deadline import RequestCancelled

    w = build(pool, tmp_path)
    files = PgMemoryFileStore(pool)
    info = w.sessions.info("C")
    deps = SimpleNamespace(
        store=w.sessions,
        memory_cache=EpochSnapshotCache(),
        memory=SimpleNamespace(files=files, store=w.mem, memory_snapshot=lambda uid: "sensitive"),
    )
    check = _memory_send_guard(deps, info)
    assert _resolve_epoch_memory(deps, info)[0] == "sensitive"
    check()
    rid = w.service.request_session("u1", "A", revoke_rule_ids=["si1"], requested_by="test")
    assert _resolve_epoch_memory(deps, info) == ("", ())
    with pytest.raises(RequestCancelled):
        check()
    assert w.service.run(rid).state == "committed"
    with pytest.raises(RequestCancelled):
        check()


@pytest.mark.parametrize("commit", [False, True])
def test_erasure_between_read_and_write_cannot_retry_old_content(
    pool, tmp_path, monkeypatch, commit
):
    w = build(pool, tmp_path)
    files = PgMemoryFileStore(pool)
    ports = MemoryPorts(
        store=w.mem,
        embedder=None,
        sessions=w.sessions,
        clock=lambda: datetime.now(UTC),
        files=files,
    )
    original = files.put
    calls = []

    def race(*args, **kwargs):
        calls.append(kwargs["expected_forget_gen"])
        rid = w.service.request_session("u1", "A", revoke_rule_ids=["si1"], requested_by="test")
        if commit:
            assert w.service.run(rid).state == "committed"
        return original(*args, **kwargs)

    monkeypatch.setattr(files, "put", race)
    result = RememberTool(ports).run(
        {"content": "ZebraRace903", "scope": "global"},
        ToolContext(user_id="u1", session_id="C"),
    )
    assert result.error and len(calls) == 1
    rec = files.get("u1", "MEMORY")
    assert not rec or "ZebraRace903" not in rec.content
