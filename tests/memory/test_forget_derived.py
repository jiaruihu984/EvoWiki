"""Cross-session derived content must disappear as soon as forget starts."""

from types import SimpleNamespace

import psycopg
import pytest

from evowiki.assistant.loop.context import EpochSnapshotCache
from evowiki.assistant.loop.runner import _resolve_epoch_memory
from evowiki.assistant.pg_store import PgSessionStore
from evowiki.conversation.session import fold, session_out
from evowiki.memory import forget
from evowiki.memory.files_store import PgMemoryFileStore
from evowiki.store.migrate import MIGRATIONS_DIR
from tests.memory.forget_world import build


def test_forget_derived_payloads(pool, tmp_path, monkeypatch):
    append = PgSessionStore.append

    def seed(self, sid, eid, kind, payload, *args, **kwargs):
        if sid == "C" and kind == "tool" and payload["message_id"] == "c2":
            payload = dict(payload, sources=[{"title": "PRIVATE-TOOL"}])
            for name, extra in [
                ("show_visual", {"visual": {"visual_id": "v", "title": "PRIVATE-VIS",
                                             "block": {}, "fallback": "PRIVATE-FALLBACK"}}),
                ("remember", {"memory_delta": "PRIVATE-DELTA"}),
            ]:
                append(self, sid, eid + name, kind, {
                    "message_id": "c2", "call_id": eid + name, "name": name,
                    "args": {}, "ok": True, "content": "ok", "summary": "OK",
                    "sources": [], "effect": "read", **extra,
                }, *args, **kwargs)
        if sid == "C" and kind == "assistant" and payload["message_id"] == "c2-ans":
            payload = dict(payload, intermediate=[{"call_id": "c", "text": "PRIVATE-INTERMEDIATE"}],
                           sources=[{"title": "PRIVATE-SOURCE", "url": "https://example.invalid/PRIVATE-URL"}])
        return append(self, sid, eid, kind, payload, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(PgSessionStore, "append", seed)
        w = build(pool, tmp_path)

    info = w.sessions.info("C")
    files = PgMemoryFileStore(w.pool)
    cache = EpochSnapshotCache()
    gen = files.forget_generation("u1")
    cache.get_or_freeze("C", epoch=0, forget_generation=gen, as_of_seq=0, load=lambda: "")
    deps = SimpleNamespace(store=w.sessions, memory_cache=cache, memory=SimpleNamespace(
        files=files, store=w.mem, memory_snapshot=lambda uid: ""))

    def verify_mask():
        entries = w.sessions.entries("C")
        assert "PRIVATE-" not in str(entries)
        assert "PRIVATE-" not in session_out(fold(info, entries)).model_dump_json()

    clean = w.entries("D")
    assert "PRIVATE-VIS" in session_out(fold(info, w.sessions.entries("C"))).model_dump_json()
    rid = w.service.request_session("u1", "A", revoke_rule_ids=["si1"], requested_by="test")
    verify_mask()
    w.harness.fail = RuntimeError("temporarily unavailable")
    assert w.service.run(rid).state == "failed"
    verify_mask()
    assert "PRIVATE-" in str(w.entries("C"))
    w.harness.fail = None
    assert w.service.run(rid).state == "committed"
    verify_mask()
    assert "PRIVATE-" not in str(w.entries("C"))
    assert w.entries("D") == clean
    assert "PRIVATE-" not in _resolve_epoch_memory(deps, info)[1]


@pytest.mark.parametrize("legacy_audit_only", [False, True])
def test_legacy_committed_redaction_upgrade(pool, admin_pool, tmp_path, monkeypatch, legacy_audit_only):
    append = PgSessionStore.append

    def same_text(self, sid, eid, kind, payload, *args, **kwargs):
        if sid == "D" and kind == "assistant":
            payload = dict(payload, text=forget.PLACEHOLDER, sources=[{"title": "KEEP"}])
        return append(self, sid, eid, kind, payload, *args, **kwargs)

    monkeypatch.setattr(PgSessionStore, "append", same_text)
    w = build(pool, tmp_path)
    clean = w.entries("D")
    assert "KEEP" in str(clean)
    redact = forget._redacted

    def old_redaction(kind, payload, gone):
        result = redact(kind, payload, gone)
        result["sources"] = [{"title": "PRIVATE-LEGACY"}]
        if kind == "assistant":
            result["intermediate"] = [{"text": "PRIVATE-INTERMEDIATE"}]
        else:
            result.update(memory_delta="PRIVATE-DELTA", visual={"title": "PRIVATE-VIS"})
        return result

    with monkeypatch.context() as patch:
        patch.setattr(forget, "_redacted", old_redaction)
        assert w.service.forget_session("u1", "A", requested_by="test").state == "committed"
    assert "PRIVATE-DELTA" in str(w.entries("C"))
    assert "PRIVATE-" not in str(w.sessions.entries("C"))
    w.harness.fail = RuntimeError("temporarily unavailable")
    rid = w.service.request_session("u1", "D", requested_by="test")
    assert w.service.run(rid).state == "failed"
    assert "PRIVATE-" not in str(w.sessions.entries("C"))

    migration = (MIGRATIONS_DIR / "0133_forget_derived_fields.sql").read_text(encoding="utf-8")
    before = w.entries("C")
    with admin_pool.connection() as conn:
        if legacy_audit_only:
            conn.execute("delete from forget_frontier where request_id in "
                         "(select request_id from forget_request where state='committed')")
        with conn.transaction(force_rollback=True):
            conn.execute(migration)
        conn.commit()
    assert w.entries("C") == before

    def audit():
        with pool.connection() as conn:
            return conn.execute("select request_id, rows from forget_audit "
                                "where step='migration:0133:derived_fields' order by id").fetchall()

    assert not audit()
    with admin_pool.connection() as conn:
        conn.execute(migration)
    assert "PRIVATE-" not in str(w.entries("C"))
    assert w.entries("D") == clean
    counts = audit()
    assert counts and sum(r["rows"] for r in counts) >= 2
    assert all(r["request_id"] != rid for r in counts)
    with admin_pool.connection() as conn:
        conn.execute(migration)
    assert audit() == counts
    with pool.connection() as conn:
        guards = conn.execute("select tgname from pg_trigger where tgrelid='assistant_entry'::regclass "
                              "and tgenabled='O'").fetchall()
        assert {"assistant_entry_append_only", "memory_entry_write_fence"} <= {g["tgname"] for g in guards}
        with pytest.raises(psycopg.errors.RaiseException, match="append-only"), conn.transaction():
            conn.execute("update assistant_entry set payload=payload where session_id='C'")
