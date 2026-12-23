"""Card D2 permanent regression tests (R-15):

- R-15: Duplicate images across multiple pages (or sources) trigger only 1 vision model call while
  registering reverse `(user_id, source_id, page)` references on cache hits (in `transcribe_images`,
  `get_cached`, and `get_historical`), preserving `put_if_epoch` eviction safety and cleaning up
  all reverse indexes on `evict_source`, `evict_user`, `prune_stale_generation`, and LRU eviction.
- F-24: `PgTranscriptStore` (migration 0136) persists transcripts across service restarts with
  strict `user_id` tenant isolation, 30-day TTL (`expires_at`), `forget_generation` invalidation,
  transactional `put_if_epoch` race protection compatible with A3 R-11/R-16, and `deps.py` wiring.
- F-25: Daily `store.retention.run` physically reclaims expired `harness_failed_mutation`, expired
  `rsi_weak_signal`, orphan/stale `assistant_prepared_compact`, and expired/stale `vision_transcript`
  rows idempotently without touching active valid summaries or other users' data.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

import pytest
from psycopg.types.json import Jsonb

from evowiki.assistant.attachments import Attachment, Placement, Plan
from evowiki.assistant.loop.attachments_wire import _attach_historical_transcripts
from evowiki.contracts.h1_rules import FailedMutation
from evowiki.llm.chat import ChatTurn
from evowiki.memory.files_store import PgMemoryFileStore
from evowiki.service import deps
from evowiki.service.deps import build_services
from evowiki.sources.images import image_part
from evowiki.sources.models import PageRead, SourceRow
from evowiki.sources.vision_pages import (
    ImageTranscript,
    PgTranscriptStore,
    TranscriptCache,
    VisionTranscriber,
)
from evowiki.store import retention
from evowiki.store.harness_rsi_ledger import PgHarnessRsiStore, WeakSignalRecord
from evowiki.store.retention import RetentionPolicy
from tests.memory.generation import bump_forget_generation
from tests.runtime.helpers import FixedClock, seed_runtime
from tests.sources import test_explicit_vision as vis

NOW = datetime.now(UTC).replace(microsecond=0)
POLICY = RetentionPolicy()


def _setup_vision(tmp_path, *, store=None, cache=None, script=None, picks=None):
    gw, _, _, _, prov_a, prov_b = vis._build_gateway(
        tmp_path,
        vis_a_script=script
        or [
            ChatTurn(text='{"summary":"page-one-summary","extracted_text":"E=mc^2"}'),
            ChatTurn(text='{"summary":"second-call-summary"}'),
            ChatTurn(text='{"summary":"third-call-summary"}'),
        ],
        vis_b_script=[
            ChatTurn(text='{"summary":"gemini-summary"}'),
        ],
        picks=picks
        or {
            ("uA", "vision"): "openai/gpt-5.4",
            ("uB", "vision"): "openai/gpt-5.4",
        },
    )
    gens = {"uA": 0, "uB": 0}
    t = VisionTranscriber(
        gw,
        cache=cache,
        forget_gen_fn=lambda uid: gens[uid],
        store=store,
    )
    return gw, prov_a, prov_b, gens, t


def _img(data: bytes, source_id: str, page: int | None) -> object:
    return image_part(data, f"{source_id}_p{page}.png").model_copy(
        update={"source_id": source_id, "page": page},
    )


def _one(pool, sql: str, params=()):
    with pool.connection() as conn:
        return conn.execute(sql, params).fetchone()


# ================================================================================================
# R-15: Duplicate page reverse indexing + eviction hygiene
# ================================================================================================


def test_r15_duplicate_pages_single_call_both_retrievable_and_all_evictions_clean(tmp_path):
    _, prov, _, gens, t = _setup_vision(tmp_path)
    p1 = _img(vis.PNG_1, "docA", 1)
    p2 = _img(vis.PNG_1, "docA", 2)
    other_src = _img(vis.PNG_1, "docB", 1)

    out = t.transcribe_images([p1, p2, other_src], user_id="uA")
    assert len(prov.chat_calls) == 1
    assert len(out) == 3
    assert t.get_historical(user_id="uA", source_id="docA", page=1).summary == "page-one-summary"
    assert t.get_historical(user_id="uA", source_id="docA", page=2).summary == "page-one-summary"
    assert t.get_historical(user_id="uA", source_id="docB", page=1).summary == "page-one-summary"

    # 1. Evict only this document, then remove the final reference.
    assert t.evict_source("uA", "docA") == 1
    assert t.get_historical(user_id="uA", source_id="docA", page=1) is None
    assert t.get_historical(user_id="uA", source_id="docA", page=2) is None
    assert t.get_historical(user_id="uA", source_id="docB", page=1) is not None
    assert t.evict_source("uA", "docB") == 1
    assert t.get_historical(user_id="uA", source_id="docB", page=1) is None
    assert t.cache._by_source == {}
    assert t.cache._by_source_page == {}
    assert t.cache._key_sources == {}

    # 2. evict_user cleans uA's multi-page refs while leaving uB untouched
    t.transcribe_images([p1, p2], user_id="uA")
    t.transcribe_images([p1, p2], user_id="uB")
    assert len(prov.chat_calls) == 3
    assert t.evict_user("uA") == 1
    assert t.get_historical(user_id="uA", source_id="docA", page=1) is None
    assert t.get_historical(user_id="uA", source_id="docA", page=2) is None
    assert t.get_historical(user_id="uB", source_id="docA", page=1) is not None
    assert t.get_historical(user_id="uB", source_id="docA", page=2) is not None

    # 3. prune_stale_generation (via forget_gen bump) cleans ALL reverse refs
    gens["uB"] = 1
    assert t.get_historical(user_id="uB", source_id="docA", page=1) is None
    assert t.get_historical(user_id="uB", source_id="docA", page=2) is None
    assert t.cache._by_source == {}
    assert t.cache._by_source_page == {}

    # 4. LRU eviction cleans ALL reverse refs for the evicted key
    _, prov_lru, _, _, t_lru = _setup_vision(
        tmp_path / "lru",
        cache=TranscriptCache(max_entries=1),
    )
    t_lru.transcribe_images([p1, p2], user_id="uA")
    assert len(prov_lru.chat_calls) == 1
    assert t_lru.get_historical(user_id="uA", source_id="docA", page=1) is not None
    assert t_lru.get_historical(user_id="uA", source_id="docA", page=2) is not None

    img2 = _img(vis.PNG_2, "docC", 1)
    t_lru.transcribe_images([img2], user_id="uA")
    assert len(prov_lru.chat_calls) == 2
    assert t_lru.get_historical(user_id="uA", source_id="docA", page=1) is None
    assert t_lru.get_historical(user_id="uA", source_id="docA", page=2) is None
    assert t_lru.get_historical(user_id="uA", source_id="docC", page=1) is not None
    assert ("uA", "docA") not in t_lru.cache._by_source
    assert ("uA", "docA", 1) not in t_lru.cache._by_source_page
    assert ("uA", "docA", 2) not in t_lru.cache._by_source_page


def test_r15_get_cached_and_get_historical_register_source_ref_and_respect_eviction_epoch(
    tmp_path, monkeypatch,
):
    backing = TranscriptCache()
    _, prov, _, _, t = _setup_vision(tmp_path, store=backing)
    p1 = _img(vis.PNG_1, "docA", 1)
    p2 = _img(vis.PNG_1, "docA", 2)
    p3 = _img(vis.PNG_1, "docA", 3)

    t.transcribe_images([p1], user_id="uA")
    assert len(prov.chat_calls) == 1

    # get_cached hit registers page 2 in both memory cache and backing store
    assert t.get_cached(p2, user_id="uA") is not None
    assert t.get_historical(user_id="uA", source_id="docA", page=2) is not None
    assert backing.get_latest(user_id="uA", source_id="docA", page=2, forget_generation=0) is not None

    # get_historical(sha256=..., source_id=..., page=3) registers page 3 too
    assert t.get_historical(user_id="uA", sha256=p3.sha256, source_id="docA", page=3) is not None
    assert t.get_historical(user_id="uA", source_id="docA", page=3) is not None
    assert backing.get_latest(user_id="uA", source_id="docA", page=3, forget_generation=0) is not None

    # Race check: if source is evicted during a cache-hit lookup inside transcribe_images,
    # put_if_epoch refuses to re-index the evicted source in either cache or store!
    p4 = _img(vis.PNG_1, "docRace", 4)
    orig_get = backing.get

    def get_then_evict(key):
        val = orig_get(key)
        t.evict_source("uA", "docRace")
        return val

    monkeypatch.setattr(backing, "get", get_then_evict)
    out = t.transcribe_images([p4], user_id="uA")
    assert out == []
    assert t.get_historical(user_id="uA", source_id="docRace", page=4) is None
    assert backing.get_latest(user_id="uA", source_id="docRace", page=4, forget_generation=0) is None


def test_r15_pdf_duplicate_figure_pages_recovered_in_followup_wire(tmp_path):
    """End-to-end check with `attachments_wire._attach_historical_transcripts`: a 2-page PDF
    whose figure pages share identical bytes makes 1 vision call and recovers BOTH pages on
    a follow-up turn without marking missing."""
    _, prov, _, _, t = _setup_vision(tmp_path)
    p1 = _img(vis.PNG_1, "pdf1", 1)
    p2 = _img(vis.PNG_1, "pdf1", 2)
    t.transcribe_images([p1, p2], user_id="uA")
    assert len(prov.chat_calls) == 1

    src = SourceRow(
        source_id="pdf1",
        user_id="uA",
        kind="pdf",
        title="讲义.pdf",
        sha256="pdf-sha",
        bytes=100,
        pages=2,
        status="ready",
        error=None,
        unreadable_pages=(),
        toc_mode=None,
        progress={},
        origin=None,
        created_at=NOW,
        updated_at=NOW,
        deleted_at=None,
    )
    att = Attachment(
        source=src,
        uses=(),
        linked=False,
        sections=(),
        reads={
            1: PageRead(page=1, text="p1", by="vision", figure=True),
            2: PageRead(page=2, text="p2", by="vision", figure=True),
        },
    )
    plan_in = Plan(
        parts={},
        statement="source_id=pdf1 之前那一轮已经看过，见当时的回答",
        reads={},
        needs_eyes=False,
    )
    placement = Placement(turns=(("m1", ("pdf1",)),), folded=())
    plan_out = _attach_historical_transcripts(
        plan_in, placement, {"pdf1": att}, "uA", reader=None, transcriber=t,
    )
    docs = plan_out.parts["m1"]
    assert len(docs) == 2
    assert 'page="1"' in docs[0].text and "page-one-summary" in docs[0].text
    assert 'page="2"' in docs[1].text and "page-one-summary" in docs[1].text
    assert "失效" not in plan_out.statement


# ================================================================================================
# F-24: PgTranscriptStore persistence, TTL, forget invalidation, isolation, race safety & wiring
# ================================================================================================


def test_f24_pg_cross_restart_persistence_and_duplicate_pages(pool, tmp_path):
    now = [NOW]
    store1 = PgTranscriptStore(pool, ttl_days=30, clock=lambda: now[0])
    _, prov1, _, _, t1 = _setup_vision(tmp_path / "run1", store=store1)

    p1 = _img(vis.PNG_1, "doc1", 1)
    p2 = _img(vis.PNG_1, "doc1", 2)
    p3 = _img(vis.PNG_1, "doc1", 3)

    out1 = t1.transcribe_images([p1, p2], user_id="uA")
    assert len(prov1.chat_calls) == 1
    assert [x.summary for x in out1] == ["page-one-summary", "page-one-summary"]

    # Simulate service restart: brand-new VisionTranscriber with empty TranscriptCache and
    # a gateway whose provider has NO scripted turns (any external call raises StopIteration).
    store2 = PgTranscriptStore(pool, ttl_days=30, clock=lambda: now[0])
    _, prov2, _, _, t2 = _setup_vision(
        tmp_path / "run2",
        cache=TranscriptCache(),
        store=store2,
        script=[],
    )
    assert t2.get_historical(user_id="uA", source_id="doc1", page=1).summary == "page-one-summary"
    assert t2.get_historical(user_id="uA", source_id="doc1", page=2).summary == "page-one-summary"
    assert len(prov2.chat_calls) == 0

    # Transcribing page 3 (same image bytes) after restart hits PG with 0 model calls AND
    # persists the (doc1, page=3) reference in PG for future restarts!
    out2 = t2.transcribe_images([p1, p3], user_id="uA")
    assert len(prov2.chat_calls) == 0
    assert [x.summary for x in out2] == ["page-one-summary", "page-one-summary"]

    store3 = PgTranscriptStore(pool, ttl_days=30, clock=lambda: now[0])
    _, prov3, _, _, t3 = _setup_vision(
        tmp_path / "run3",
        cache=TranscriptCache(),
        store=store3,
        script=[],
    )
    assert t3.get_historical(user_id="uA", source_id="doc1", page=3).summary == "page-one-summary"
    assert len(prov3.chat_calls) == 0


def test_f24_pg_ttl_expiry_and_retention_physical_cleanup(pool, tmp_path):
    now = [NOW - timedelta(days=35)]
    pg_store = PgTranscriptStore(pool, ttl_days=30, clock=lambda: now[0])
    _, prov, _, _, t = _setup_vision(tmp_path, store=pg_store)

    old_img = _img(vis.PNG_1, "old_doc", 1)
    fresh_img = _img(vis.PNG_2, "fresh_doc", 1)

    t.transcribe_images([old_img], user_id="uA")
    assert len(prov.chat_calls) == 1

    # Advance to T - 1 day and write a fresh transcript
    now[0] = NOW - timedelta(days=1)
    t.transcribe_images([fresh_img], user_id="uA")
    assert len(prov.chat_calls) == 2

    # Advance to NOW: old_doc (35d old > 30d TTL) is immediately invisible to reads
    now[0] = NOW
    t_fresh = VisionTranscriber(
        t._gateway,
        cache=TranscriptCache(),
        forget_gen_fn=lambda _: 0,
        store=pg_store,
    )
    assert t_fresh.get_cached(old_img, user_id="uA") is None
    assert t_fresh.get_historical(user_id="uA", source_id="old_doc", page=1) is None
    assert t_fresh.get_historical(user_id="uA", sha256=old_img.sha256) is None
    assert t_fresh.get_historical(user_id="uA", source_id="fresh_doc", page=1) is not None

    # Physical cleanup via daily retention.run deletes old_doc (+ cascaded ref) and keeps fresh_doc
    with pool.connection() as conn:
        rep = retention.run(conn, POLICY, now=NOW, requested_by="test")
    assert rep.counts["expire:vision_transcript"] == 1
    assert _one(pool, "select count(*) as n from vision_transcript")["n"] == 1
    assert _one(pool, "select count(*) as n from vision_transcript_ref")["n"] == 1
    assert _one(pool, "select source_id from vision_transcript_ref")["source_id"] == "fresh_doc"

    # Re-running retention is idempotent
    with pool.connection() as conn:
        rep2 = retention.run(conn, POLICY, now=NOW, requested_by="test")
    assert rep2.counts["expire:vision_transcript"] == 0
    assert _one(pool, "select count(*) as n from vision_transcript")["n"] == 1


def test_f24_pg_multi_tenant_isolation_forget_invalidation_and_model_switch_evict(pool, tmp_path):
    files = PgMemoryFileStore(pool)
    pg_store = PgTranscriptStore(pool, ttl_days=30, clock=lambda: NOW)
    picks = {("uA", "vision"): "openai/gpt-5.4", ("uB", "vision"): "openai/gpt-5.4"}
    gw, prov_a, _, _, _ = _setup_vision(
        tmp_path / "iso",
        store=pg_store,
        script=[
            ChatTurn(text='{"summary":"uA-private"}'),
            ChatTurn(text='{"summary":"uB-private"}'),
        ],
        picks=picks,
    )
    t = VisionTranscriber(gw, forget_gen_fn=files.forget_generation, store=pg_store)
    img_a = _img(vis.PNG_1, "shared_id", 1)
    img_b = _img(vis.PNG_1, "shared_id", 1)

    out_a = t.transcribe_images([img_a], user_id="uA")
    out_b = t.transcribe_images([img_b], user_id="uB")
    assert len(prov_a.chat_calls) == 2
    assert out_a[0].summary == "uA-private"
    assert out_b[0].summary == "uB-private"

    # Also store a second model's transcript for uB/shared_id to verify evict_source cleans ALL models
    gw_b2, _, prov_b2, _, _ = _setup_vision(
        tmp_path / "iso_b2",
        store=pg_store,
        picks={("uB", "vision"): "gemini/gemini-2.5-flash"},
    )
    t_b2 = VisionTranscriber(gw_b2, forget_gen_fn=files.forget_generation, store=pg_store)
    out_b2 = t_b2.transcribe_images([img_b], user_id="uB")
    assert len(prov_b2.chat_calls) == 1
    assert out_b2[0].summary == "gemini-summary"

    # Bump uA's forget_generation in PG: uA loses access immediately; uB is completely untouched
    bump_forget_generation(files, "uA", now=NOW)
    t_after = VisionTranscriber(
        gw,
        cache=TranscriptCache(),
        forget_gen_fn=files.forget_generation,
        store=pg_store,
    )
    assert t_after.get_historical(user_id="uA", source_id="shared_id", page=1) is None
    assert t_after.get_historical(user_id="uA", sha256=img_a.sha256) is None
    assert _one(pool, "select count(*) as n from vision_transcript where user_id = 'uA'")["n"] == 0
    assert t_after.get_historical(user_id="uB", source_id="shared_id", page=1) is not None
    assert _one(pool, "select count(*) as n from vision_transcript where user_id = 'uB'")["n"] == 2

    # evict_source for uB deletes BOTH models' transcripts and ALL refs for uB/shared_id
    assert t_after.evict_source("uB", "shared_id") >= 1
    assert _one(pool, "select count(*) as n from vision_transcript where user_id = 'uB'")["n"] == 0
    assert _one(pool, "select count(*) as n from vision_transcript_ref where user_id = 'uB'")["n"] == 0


def test_f24_pg_put_if_epoch_blocks_cross_instance_raced_eviction(pool, tmp_path, monkeypatch):
    """A3 R-11 compatibility on real PostgreSQL: if another instance evicts `doc_race` while
    instance 1 is awaiting the vision provider, `PgTranscriptStore.put_if_epoch` rejects the
    stale write atomically via `vision_transcript_evict_epoch`."""
    store1 = PgTranscriptStore(pool, clock=lambda: NOW)
    store2 = PgTranscriptStore(pool, clock=lambda: NOW)
    gw, _, _, _, t1 = _setup_vision(tmp_path, store=store1)
    img = _img(vis.PNG_1, "doc_race", 1)

    real_converse = gw.converse

    def interleave_other_instance(*args, **kwargs):
        res = real_converse(*args, **kwargs)
        # Evict via a separate PgTranscriptStore instance (simulating another worker/process)
        store2.evict_source("uA", "doc_race")
        return res

    monkeypatch.setattr(gw, "converse", interleave_other_instance)
    out = t1.transcribe_images([img], user_id="uA")
    assert out[0].summary == "page-one-summary"
    assert _one(pool, "select count(*) as n from vision_transcript")["n"] == 0
    assert _one(pool, "select count(*) as n from vision_transcript_ref")["n"] == 0


def test_f24_build_services_wires_pg_transcript_store(db_url, pool, monkeypatch):
    seed_runtime(pool)
    monkeypatch.setattr(deps, "runtime_providers", lambda _e: {"deepseek": object()})
    svc = build_services(
        {
            "EVOWIKI_DATABASE_URL": db_url,
            "EVOWIKI_EMBEDDER": "hash",
            "DEEPSEEK_API_KEY": "fake-deepseek",
            "EVOWIKI_RUNTIME_PROVIDER": "deepseek",
        },
        clock=FixedClock(NOW),
    )
    try:
        vt = svc.assistant.turn_deps.vision_transcriber
        assert vt is not None
        assert isinstance(vt._store, PgTranscriptStore)
    finally:
        svc.pool.close()


# ================================================================================================
# F-25: Daily retention.py physical cleanup for expired & orphan auxiliary records
# ================================================================================================


def test_f25_retention_cleans_expired_and_orphan_records_idempotently(pool):
    old_ts = NOW - timedelta(days=120)
    recent_ts = NOW - timedelta(days=5)
    old_meta = NOW - timedelta(days=200)

    with pool.connection() as conn:
        for uid in ("u1", "u2"):
            conn.execute(
                "insert into app_user (user_id, background, condition, lang, created_at) "
                "values (%s, 'none', 'S2', 'en', %s) on conflict do nothing",
                (uid, NOW),
            )
        # Live sessions for u1 and u2, plus a session marked forgotten for u1
        for sid, uid in (
            ("s1_live", "u1"),
            ("s1_stale_fgen", "u1"),
            ("s1_old_created", "u1"),
            ("s1_forgotten", "u1"),
            ("s2_live", "u2"),
        ):
            conn.execute(
                "insert into assistant_session (session_id, user_id, created_at) "
                "values (%s, %s, %s)",
                (sid, uid, recent_ts),
            )
        conn.execute(
            "insert into forgotten_session (user_id, session_id, at) "
            "values ('u1', 's1_forgotten', %s)",
            (recent_ts,),
        )
        # u1 forget generation = 2; u2 remains at 0 (no row)
        conn.execute(
            "insert into memory_forget_gen (user_id, gen, updated_at) values ('u1', 2, %s)",
            (recent_ts,),
        )
        conn.commit()

    # 1. harness_failed_mutation: 1 expired (u1), 2 active (u1, u2)
    rsi_store = PgHarnessRsiStore(pool)
    rsi_store.record_failed_mutation(
        "u1",
        FailedMutation(
            mutation_id="mut_expired",
            scope="assistant",
            summary="expired mutation",
            failed_stage="L1_probe",
            why="old",
            created_at=old_ts,
        ),
        ttl_days=30,  # expires_at = NOW - 90d <= NOW
    )
    rsi_store.record_failed_mutation(
        "u1",
        FailedMutation(
            mutation_id="mut_u1_active",
            scope="assistant",
            summary="active u1",
            failed_stage="L1_probe",
            why="recent",
            created_at=recent_ts,
        ),
        ttl_days=90,
    )
    rsi_store.record_failed_mutation(
        "u2",
        FailedMutation(
            mutation_id="mut_u2_active",
            scope="assistant",
            summary="active u2",
            failed_stage="L1_probe",
            why="recent",
            created_at=recent_ts,
        ),
        ttl_days=90,
    )

    # 2. rsi_weak_signal: 1 old (u1, >90d), 2 recent (u1, u2)
    rsi_store.record_weak_signal(
        WeakSignalRecord(
            signal_id="sig_old",
            user_id="u1",
            failure_class="too_verbose",
            kind="interrupted_generation",
            session_id="s1_live",
            local_day=old_ts.date(),
            summary="old friction",
            created_at=old_ts,
        )
    )
    rsi_store.record_weak_signal(
        WeakSignalRecord(
            signal_id="sig_u1_recent",
            user_id="u1",
            failure_class="too_verbose",
            kind="interrupted_generation",
            session_id="s1_live",
            local_day=recent_ts.date(),
            summary="recent u1",
            created_at=recent_ts,
        )
    )
    rsi_store.record_weak_signal(
        WeakSignalRecord(
            signal_id="sig_u2_recent",
            user_id="u2",
            failure_class="too_verbose",
            kind="skipped_section",
            session_id="s2_live",
            local_day=recent_ts.date(),
            summary="recent u2",
            created_at=recent_ts,
        )
    )

    # 3. assistant_prepared_compact: 4 orphans/stale + 2 active valid summaries (u1, u2)
    with pool.connection() as conn:
        rows = [
            ("s_missing", "u1", 2, recent_ts),          # orphan: session does not exist
            ("s1_forgotten", "u1", 2, recent_ts),       # orphan: session in forgotten_session
            ("s1_stale_fgen", "u1", 1, recent_ts),      # stale: forget_generation 1 < 2
            ("s1_old_created", "u1", 2, old_ts),        # expired: created_at < text_cut
            ("s1_live", "u1", 2, recent_ts),            # ACTIVE valid u1 summary -> MUST KEEP
            ("s2_live", "u2", 0, recent_ts),            # ACTIVE valid u2 summary -> MUST KEEP
        ]
        for sid, uid, fgen, created_at in rows:
            conn.execute(
                """
                insert into assistant_prepared_compact
                  (session_id, user_id, old_epoch, up_to_message_id, session_version,
                   forget_generation, payload, active_skills, created_at)
                values (%s, %s, 0, 'm1', 1, %s, %s, '[]'::jsonb, %s)
                """,
                (sid, uid, fgen, Jsonb({"summary": f"sum-{sid}"}), created_at),
            )

        # 4. vision_transcript + refs + old source evict epoch
        tr_payload = Jsonb(ImageTranscript(summary="ok").model_dump(mode="json"))
        tr_rows = [
            # (uid, sha, fgen, expires_at, source_id)
            ("u1", "sha_expired", 2, NOW - timedelta(days=1), "src_exp"),
            ("u1", "sha_stale_gen", 1, NOW + timedelta(days=20), "src_stale"),
            ("u1", "sha_u1_valid", 2, NOW + timedelta(days=20), "src_u1_ok"),
            ("u2", "sha_u2_valid", 0, NOW + timedelta(days=20), "src_u2_ok"),
        ]
        for uid, sha, fgen, exp_at, src_id in tr_rows:
            conn.execute(
                """
                insert into vision_transcript
                  (user_id, sha256, vision_model_key, prompt_version, visibility,
                   forget_generation, payload, created_at, last_accessed_at, expires_at)
                values (%s, %s, 'openai/gpt-5.4', 'assistant-vision@v2', 'chat', %s, %s, %s, %s, %s)
                """,
                (uid, sha, fgen, tr_payload, recent_ts, recent_ts, exp_at),
            )
            conn.execute(
                """
                insert into vision_transcript_ref
                  (user_id, source_id, page_key, sha256, vision_model_key,
                   prompt_version, visibility, forget_generation, updated_at)
                values (%s, %s, 1, %s, 'openai/gpt-5.4', 'assistant-vision@v2', 'chat', %s, %s)
                """,
                (uid, src_id, sha, fgen, recent_ts),
            )
        conn.execute(
            """
            insert into vision_transcript_evict_epoch (user_id, source_id, epoch, updated_at)
            values ('u1', 'old_src', 1, %s), ('u1', '', 1, %s), ('u1', 'recent_src', 1, %s)
            """,
            (old_meta, old_meta, recent_ts),
        )
        conn.commit()

    # Dry run reports exact counts without deleting anything
    with pool.connection() as conn:
        dry = retention.run(conn, POLICY, now=NOW, requested_by="test", dry_run=True)
    assert dry.counts["expire:harness_failed_mutation"] == 1
    assert dry.counts["expire:rsi_weak_signal"] == 1
    assert dry.counts["expire:assistant_prepared_compact"] == 4
    assert dry.counts["expire:vision_transcript"] == 2
    assert dry.counts["meta:vision_transcript_evict_epoch"] == 1
    assert _one(pool, "select count(*) as n from assistant_prepared_compact")["n"] == 6

    # Real run physically deletes only expired/orphan rows
    with pool.connection() as conn:
        rep = retention.run(conn, POLICY, now=NOW, requested_by="test")
    assert rep.counts["expire:harness_failed_mutation"] == 1
    assert rep.counts["expire:rsi_weak_signal"] == 1
    assert rep.counts["expire:assistant_prepared_compact"] == 4
    assert rep.counts["expire:vision_transcript"] == 2
    assert rep.counts["meta:vision_transcript_evict_epoch"] == 1

    with pool.connection() as conn:
        muts = {r["mutation_id"] for r in conn.execute("select mutation_id from harness_failed_mutation")}
        sigs = {r["signal_id"] for r in conn.execute("select signal_id from rsi_weak_signal")}
        comps = {
            (r["user_id"], r["session_id"])
            for r in conn.execute("select user_id, session_id from assistant_prepared_compact")
        }
        trs = {
            (r["user_id"], r["sha256"])
            for r in conn.execute("select user_id, sha256 from vision_transcript")
        }
        refs = {
            (r["user_id"], r["source_id"])
            for r in conn.execute("select user_id, source_id from vision_transcript_ref")
        }
        epochs = {
            (r["user_id"], r["source_id"])
            for r in conn.execute("select user_id, source_id from vision_transcript_evict_epoch")
        }

    assert muts == {"mut_u1_active", "mut_u2_active"}
    assert sigs == {"sig_u1_recent", "sig_u2_recent"}
    assert comps == {("u1", "s1_live"), ("u2", "s2_live")}
    assert trs == {("u1", "sha_u1_valid"), ("u2", "sha_u2_valid")}
    assert refs == {("u1", "src_u1_ok"), ("u2", "src_u2_ok")}
    # User-level epoch ('') and recent source epoch kept; only old source epoch pruned
    assert epochs == {("u1", ""), ("u1", "recent_src")}

    # Idempotency: running retention again removes 0 rows and leaves active summaries/users intact
    with pool.connection() as conn:
        again = retention.run(conn, POLICY, now=NOW, requested_by="test")
    assert again.counts["expire:harness_failed_mutation"] == 0
    assert again.counts["expire:rsi_weak_signal"] == 0
    assert again.counts["expire:assistant_prepared_compact"] == 0
    assert again.counts["expire:vision_transcript"] == 0
    assert again.counts["meta:vision_transcript_evict_epoch"] == 0
    assert _one(pool, "select count(*) as n from assistant_prepared_compact")["n"] == 2
    assert _one(pool, "select count(*) as n from vision_transcript")["n"] == 2
    assert json.dumps(rep.counts)


@pytest.mark.parametrize("mode", ["expired", "unpruned", "evict", "evict_other"])
def test_warm_cache_respects_shared_store(pool, tmp_path, mode):
    t = [NOW]
    db = PgTranscriptStore(pool, ttl_days=1, clock=lambda: t[0])
    gw, prov, _, _, a = _setup_vision(tmp_path, store=db)
    img = _img(vis.PNG_1, "doc1", 1)
    a.transcribe_images([img], user_id="uA")
    b = VisionTranscriber(gw, forget_gen_fn=lambda uid: 0, store=db)
    if mode == "evict_other":
        a.transcribe_images([_img(vis.PNG_1, "doc2", 1)], user_id="uA")
        assert b.get_historical(user_id="uA", source_id="doc2", page=1)
        a.evict_source("uA", "doc1")
        assert a.get_historical(user_id="uA", source_id="doc1", page=1) is None
        assert b.get_historical(user_id="uA", source_id="doc1", page=1) is None
        fresh = VisionTranscriber(gw, forget_gen_fn=lambda uid: 0, store=db)
        assert fresh.get_historical(user_id="uA", source_id="doc2", page=1)
        return
    if mode in ("expired", "unpruned"):
        t[0] += timedelta(days=2)
        if mode == "expired":
            with pool.connection() as conn:
                conn.execute("delete from vision_transcript")
    else:
        b.evict_source("uA", "doc1")
    assert a.get_cached(img, user_id="uA") is None
    assert a.get_historical(user_id="uA", sha256=img.sha256, source_id="doc1", page=1) is None
    got = a.get_historical(user_id="uA", source_id="doc1", page=1)
    a.transcribe_images([_img(vis.PNG_1, "doc1", 2)], user_id="uA")
    assert got is None and len(prov.chat_calls) == 2
    assert a.get_historical(user_id="uA", source_id="doc1", page=1) is None
    assert b.get_historical(user_id="uA", source_id="doc1", page=2) is not None


def test_after_forget_gen(pool, tmp_path):
    files = PgMemoryFileStore(pool)
    db = PgTranscriptStore(pool)
    gw, *_ = _setup_vision(tmp_path, store=db)
    a = VisionTranscriber(gw, forget_gen_fn=files.forget_generation, store=db)
    a.transcribe_images([_img(vis.PNG_1, "doc1", 1)], user_id="uA")
    assert a.get_historical(user_id="uA", source_id="doc1", page=1)
    bump_forget_generation(files, "uA")
    assert a.get_historical(user_id="uA", source_id="doc1", page=1) is None
