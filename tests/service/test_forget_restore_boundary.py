"""G1.5 (data boundary): end-to-end isolated-DB forget -> backup -> restore -> restart ->
cache/search/recall/anchor rebuild verification.

Proves that when User A forgets a session (with historical attachment titles, binary files,
searchable chunks, memory episodes/items, and anchor summaries) AFTER backup S0:
- Restoring S0 into an isolated DB, restarting twice, re-running reconcile, and clearing/rebuilding
  all search/memory/anchor caches NEVER resurrects A's forgotten content (read, recall, inject, or
  background anchor rebuild).
- User B's similar control data remains completely intact across backup, restore, and restarts.
"""

import sys
import uuid
from datetime import UTC, datetime

import evowiki_backup as cli
import psycopg
import psycopg.sql
import pytest
from fastapi.testclient import TestClient
from psycopg.conninfo import conninfo_to_dict, make_conninfo

from evowiki.assistant.pg_store import PgSessionStore
from evowiki.conversation.session import fold
from evowiki.memory import lexical as memory_lexical
from evowiki.memory import search as memory_search
from evowiki.memory import tombstone
from evowiki.memory.forget import PLACEHOLDER, residue
from evowiki.memory.ports import MemoryPorts
from evowiki.memory.recall import NO_RECALL, recall_block
from evowiki.memory.store import Episode, PgMemoryStore
from evowiki.memory.tombstone import Ledger
from evowiki.memory.turns import read_turn
from evowiki.retrieval.embed import HashingEmbedder
from evowiki.service import backup
from evowiki.service.app import create_app
from evowiki.service.deps import build_services
from evowiki.service.wiring.store_wiring import build_forget
from evowiki.sources import search as source_search
from evowiki.sources import store as source_store
from evowiki.sources.models import ChunkRow, SectionRow, SourceRow
from evowiki.store import dreaming
from tests.memory.forget_world import build as build_forget_world
from tests.pg import bin_dir


def _clear_all_caches() -> None:
    for cache in (
        source_search._lexical_cache,
        source_search._source_tokens,
        source_search._complete_vector_cache,
    ):
        cache.clear()
    memory_lexical.invalidate("u1")
    memory_lexical.invalidate("u2")


def _seed_source(conn, embedder: HashingEmbedder, *, user_id: str, source_id: str,
                 old_title: str, new_title: str, session_id: str, body: str,
                 payload: bytes, at: datetime) -> None:
    source_store.insert_source(
        conn,
        SourceRow(source_id, user_id, "md", old_title, f"sha-{source_id}", len(payload), 1,
                  "ready", None, (), None, {"end": "done", "mode": "full"},
                  f"EvoWiki/{source_id}.md", at, at, None),
        payload, "text/markdown",
    )
    source_store.rename(conn, user_id, source_id, new_title)
    source_store.add_use(conn, user_id, source_id, "ask", session_id=session_id, now=at)
    sec_id = f"sec-{source_id}"
    chk_id = f"chk-{source_id}"
    source_store.replace_sections(conn, user_id, source_id, [
        SectionRow(sec_id, source_id, None, 0, 1, new_title, 1, 1, body, len(body),
                   f"摘要：{body}", "text"),
    ])
    vec = embedder.embed_documents([body])[0]
    source_store.replace_chunks(conn, user_id, source_id, [
        ChunkRow(chk_id, sec_id, source_id, 0, 1, body),
    ], [vec], embedder)


def _seed_control_b_memory(pool, embedder: HashingEmbedder, at: datetime) -> None:
    """Give control user u2 (session E) searchable/recallable turns, episode & anchor."""
    sessions = PgSessionStore(pool)
    sessions.append("E", "E-e1", "user",
                    {"message_id": "e1", "text": "对照用户讨论量子退火能量谷底", "selection": None}, at)
    sessions.append("E", "E-e2", "assistant",
                    {"message_id": "e1-ans", "text": "量子退火通过隧穿效应跳出局部最优解",
                     "sources": [], "recalled": [], "retrieval_version": "memory-recall@v1"}, at)
    mstore = PgMemoryStore(pool)
    mstore.upsert_episode(Episode(
        user_id="u2", session_id="E", message_id="e1", answer_message_id="e1-ans",
        trace_run_id="assistant:E:e1", turn_index=0, page_id="p_b", at=at,
        user_text="对照用户讨论量子退火能量谷底",
        answer_text="量子退火通过隧穿效应跳出局部最优解",
    ))
    with pool.connection() as conn, conn.transaction():
        assert dreaming.publish(
            conn, "u2", "anchor", "page:p_b",
            expected_version=0,
            payload={"statements": [{"text": "对照用户对量子退火能量谷底的理解", "sources": ["turn:E/e1"]}],
                     "learning": [{"text": "量子退火通过隧穿效应跳出局部最优解", "sources": ["turn:E/e1"]}],
                     "item_ids": []},
            watermarks={},
            sources=["session:E", "turn:E/e1"],
            fingerprint="fp-b",
            now=at,
        ) is True


def test_g15_post_restore_forget_boundary_across_restart_search_recall_and_cache_rebuild(
        db_url, app_db_url, pool, tmp_path):
    """A forgets session A (historical title, attachment, chunks, memory, anchor) after S0;
    isolated restore + repeated reconcile + two restarts + cache rebuild never resurrects A,
    while control user B's similar content remains completely intact."""
    embedder = HashingEmbedder()
    ledger_file = tmp_path / "g15-forget-ledger.jsonl"
    world = build_forget_world(pool, tmp_path)
    at = datetime.now(UTC)

    with pool.connection() as conn, conn.transaction():
        _seed_source(
            conn, embedder, user_id="u1", source_id="src_a",
            old_title="机密旧标题_量子退火_A", new_title="公开标题_量子退火_A",
            session_id="A", body="机密正文：量子退火秘密推导 alpha99",
            payload=b"secret-pdf-payload-a", at=at,
        )
        _seed_source(
            conn, embedder, user_id="u2", source_id="src_b",
            old_title="对照旧标题_量子退火_B", new_title="对照公开标题_量子退火_B",
            session_id="E", body="对照正文：量子退火公开讲义 beta88",
            payload=b"control-pdf-payload-b", at=at,
        )
        assert dreaming.publish(
            conn, "u1", "anchor", "page:p_a",
            expected_version=0,
            payload={"statements": [{"text": "关于量子退火秘密推导 alpha99 的锚点摘要", "sources": ["turn:A/a1"]}],
                     "learning": [{"text": "量子退火秘密推导 alpha99", "sources": ["turn:A/a1"]}],
                     "item_ids": []},
            watermarks={},
            sources=["session:A", "turn:A/a1"],
            fingerprint="fp-a",
            now=at,
        ) is True
    _seed_control_b_memory(pool, embedder, at)

    # Pre-warm caches before backup S0 and verify both A and B are searchable pre-forget.
    _clear_all_caches()
    assert [s.source_id for s in source_search.lexical_sources(pool, "u1", "alpha99")] == ["src_a"]
    assert [s.source_id for s in source_search.lexical_sources(pool, "u2", "beta88")] == ["src_b"]

    tx_ledger, tx_forget = build_forget({"EVOWIKI_FORGET_LEDGER": str(ledger_file)}, pool, lambda: at)
    tx_forget = tx_forget.__class__(
        pool, tx_ledger, harness=world.harness, spec=world.spec,
        clock=lambda: at, new_id=world.service._new_id,
    )

    pg_dump = str(bin_dir() / ("pg_dump.exe" if sys.platform == "win32" else "pg_dump"))
    cfg = backup.BackupConfig(
        db_url, conninfo_to_dict(db_url)["dbname"], tmp_path / "backups",
        tmp_path / "control" / "backup.json", ledger=ledger_file, pg_dump=pg_dump,
    )
    # 1. Snapshot S0 BEFORE forget
    s0 = backup.run_once(cfg, at, force=True)
    assert s0 is not None

    # 2. User A forgets session A + attachment src_a AFTER S0
    out = tx_forget.forget_session("u1", "A", requested_by="g15-drill", delete_source_ids=("src_a",))
    assert out.state == "committed"

    # 3. Restore S0 into an isolated test DB
    database = "restore_g15_" + uuid.uuid4().hex[:12]
    target = tmp_path / "restored-g15"
    restore_env = {
        "EVOWIKI_DATABASE_URL": app_db_url,
        "EVOWIKI_ADMIN_DATABASE_URL": db_url,
        "EVOWIKI_FORGET_LEDGER": str(ledger_file),
        "EVOWIKI_EMBEDDER": "hash",
        "EVOWIKI_PG_DUMP": pg_dump,
    }
    try:
        report = cli.restore_backup(restore_env, s0, database, target)
        assert report["ready"] and report["content_verified"] and report["forget_reconciled"]
        restored_ledger = target / "forget-ledger.jsonl"
        assert restored_ledger.is_file()
        assert out.request_id in Ledger(restored_ledger).requests()

        restored_env = {
            "EVOWIKI_DATABASE_URL": make_conninfo(app_db_url, dbname=database),
            "EVOWIKI_ADMIN_DATABASE_URL": make_conninfo(db_url, dbname=database),
            "EVOWIKI_FORGET_LEDGER": str(restored_ledger),
            "EVOWIKI_EMBEDDER": "hash",
            "EVOWIKI_OFFLINE": "1",
        }

        def assert_boundary_on_fresh_service() -> None:
            services = build_services(restored_env)
            try:
                # Repeated reconcile must be idempotent with zero residue.
                for _ in range(2):
                    rep = tombstone.reconcile(services.pool, services.forget_ledger, services.forget)
                    assert rep.recreated == [] and rep.run == [] and rep.verified >= 1
                with services.pool.connection() as conn:
                    assert residue(conn, "u1", "A", delete_source_ids=("src_a",)) == []

                _clear_all_caches()
                with TestClient(create_app(services), base_url="http://127.0.0.1") as client:
                    assert client.get("/health/ready").status_code == 200

                    # HTTP attachment & search boundary (A vs B)
                    assert client.get("/wiki/sources/src_a",
                                      headers={"X-EvoWiki-User": "u1"}).status_code == 404
                    assert client.get("/wiki/sources/src_a/file",
                                      headers={"X-EvoWiki-User": "u1"}).status_code == 404

                    detail_b = client.get("/wiki/sources/src_b", headers={"X-EvoWiki-User": "u2"})
                    assert detail_b.status_code == 200
                    assert detail_b.json()["title"] == "对照公开标题_量子退火_B"
                    file_b = client.get("/wiki/sources/src_b/file", headers={"X-EvoWiki-User": "u2"})
                    assert file_b.status_code == 200 and file_b.content == b"control-pdf-payload-b"

                    # Source search (cold rebuild + warm cache) for old title, new title, body
                    for _pass in range(2):
                        for q in ("机密旧标题_量子退火_A", "公开标题_量子退火_A", "alpha99"):
                            assert source_search.lexical_sources(services.pool, "u1", q) == []
                            assert source_search.search_sources(
                                services.pool, "u1", q, embedder=embedder) == []
                            r_a = client.post("/wiki/sources/search", json={"query": q},
                                              headers={"X-EvoWiki-User": "u1"})
                            assert r_a.status_code == 200 and r_a.json()["hits"] == []

                        assert [s.source_id for s in source_search.lexical_sources(
                            services.pool, "u2", "beta88")] == ["src_b"]
                        assert any(h.source_id == "src_b" for h in source_search.search_sources(
                            services.pool, "u2", "量子退火 beta88", embedder=embedder))

                # Direct session, store, turn, memory search, recall injection & anchor rebuild checks
                sessions = PgSessionStore(services.pool)
                assert all(s.session_id != "A" for s in sessions.user_sessions("u1"))
                with pytest.raises(LookupError):
                    sessions.info("A")
                assert any(s.session_id == "E" for s in sessions.user_sessions("u2"))
                assert sessions.info("E").user_id == "u2"
                with services.pool.connection() as conn:
                    src_a = source_store.get_source(conn, "u1", "src_a")
                    assert src_a is not None and src_a.deleted_at is not None
                    assert src_a.title == "[已删除]" and src_a.earlier_titles == () and src_a.origin is None
                    src_b = source_store.get_source(conn, "u2", "src_b")
                    assert src_b is not None and src_b.deleted_at is None
                    assert src_b.title == "对照公开标题_量子退火_B"
                    assert src_b.earlier_titles == ("对照旧标题_量子退火_B",)

                    # Background anchor rebuild referencing forgotten session A MUST be rejected
                    assert dreaming.sources_visible(conn, "u1", ["session:A", "turn:A/a1"]) is False
                    assert dreaming.publish(
                        conn, "u1", "anchor", "page:p_a",
                        expected_version=1,
                        payload={"summary": "试图重建已遗忘内容 alpha99", "learning": [], "item_ids": []},
                        watermarks={},
                        sources=["session:A", "turn:A/a1"],
                        fingerprint="fp-a-retry",
                        now=at,
                    ) is False

                # A's turns & tainted turns scrubbed
                assert read_turn(sessions, "u1", "A", "a1") is None
                tainted = read_turn(sessions, "u1", "B", "b2")
                assert tainted is None or PLACEHOLDER in tainted.answer_text

                mstore = PgMemoryStore(services.pool)
                ports = MemoryPorts(store=mstore, embedder=embedder, sessions=sessions)
                for mode in ("auto", "history"):
                    hits_a = memory_search.search(mstore, embedder, "u1", "pandas", mode=mode)
                    assert all(h.session_id != "A" for h in hits_a)
                    assert all("alpha99" not in h.text for h in hits_a)
                info_d = sessions.info("D")
                recalled_a = recall_block(
                    ports, info=info_d, query="pandas 量子退火 alpha99", page_id=None,
                    concept_ids=(), state=fold(info_d, sessions.entries("D")),
                    known_concepts=frozenset(), now=at,
                )
                if recalled_a is not NO_RECALL and recalled_a.message is not None:
                    assert "alpha99" not in recalled_a.message.text
                    assert all(r.session_id != "A" for r in recalled_a.recalled)

                hits_b = memory_search.search(mstore, embedder, "u2", "量子退火", mode="auto")
                assert any(h.session_id == "E" for h in hits_b)
            finally:
                services.pool.close()

        # Restart #1 + Restart #2 on the restored isolated database
        assert_boundary_on_fresh_service()
        assert_boundary_on_fresh_service()
    finally:
        with psycopg.connect(make_conninfo(db_url, dbname="postgres"), autocommit=True) as conn:
            conn.execute(psycopg.sql.SQL("drop database if exists {} with (force)")
                         .format(psycopg.sql.Identifier(database)))
