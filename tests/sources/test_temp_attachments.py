"""Card A3 permanent regression tests (R-25, R-11, R-16):

- R-25: `origin == "chat_temp"` with empty uses is never eligible for automatic matching across
  scheduling (`start_match`, `start_pending_matches`), checking (`_check`), candidate querying
  (`_candidates`), judging (`_judge`), and committing (`_commit`), both with and without section
  vectors, while manually imported untagged sources and explicit `supplement` conversions keep
  working, and revoking the last non-chat use or recovering an already-queued task fails closed.
- R-11: `TranscriptCache.put_if_epoch` atomically checks `(user_evict_epoch, source_evict_epoch)`
  under `TranscriptCache._lock`, preventing evicted transcripts from re-entering either the
  in-memory cache or persistent `TranscriptStore` when eviction races during the provider call,
  after the provider call before cache write, or before store write.
- R-16: Real Postgres + DBOS `ForgetService` reachability proof and end-to-end protection for
  mid-batch forget / source deletion vs unrelated-session `forget_generation` bumps.
"""

from __future__ import annotations

import hashlib
import json
from io import BytesIO
from types import SimpleNamespace

import pytest

from evowiki.agent import dbos_app, durable
from evowiki.assistant.attachments import GONE_DETAIL, PgAttachmentReader
from evowiki.assistant.contracts import MessageIn
from evowiki.assistant.loop.context import TurnDeps
from evowiki.assistant.loop.runner import run_turn
from evowiki.conversation.session import SessionInfo
from evowiki.llm.chat import ChatTurn
from evowiki.memory.files_store import PgMemoryFileStore
from evowiki.memory.forget import forget_materials
from evowiki.sources import store
from evowiki.sources import uses as material_uses
from evowiki.sources.add_source import add_source as add_material
from evowiki.sources.images import image_part
from evowiki.sources.models import SourceRow
from evowiki.sources.reembed import reembed_stale
from evowiki.sources.runs import InlineSourceRuns
from evowiki.sources.vision_pages import (
    ImageTranscript,
    TranscriptCache,
    VisionTranscriber,
)
from evowiki.wikiapp import source_events, source_match_flow
from evowiki.wikiapp.source_match import MatchPlan, MatchVerdict
from tests.assistant.fakes import T0, Data, Ids, tools
from tests.memory.forget_world import build as build_forget_world
from tests.sources import test_explicit_vision as vis
from tests.sources import test_match_flow as mf
from tests.sources._fakes import FakeLLM
from tests.sources.test_importer import env  # noqa: F401
from tests.sources.test_match_flow import flow  # noqa: F401


def _add_chat_temp(pool, import_deps_fn, *, sid: str, session_id: str,
                   content: bytes, with_vectors: bool, embedder) -> SourceRow:
    runs = InlineSourceRuns(import_deps_fn())
    row, created = add_material(
        pool,
        runs,
        "u1",
        fetcher=None,
        upload=SimpleNamespace(filename=f"{sid}.md", file=BytesIO(content)),
        fields={"session_id": session_id},
        use="ask",
        clock=lambda: mf.NOW,
        new_id=lambda _: sid,
        source_added=source_events.source_added,
    )
    assert created and row.origin == "chat_temp"
    if with_vectors:
        reembed_stale(pool, embedder)
    return row


# ================================================================================================
# R-25: chat_temp untagged eligibility across scheduling, _check, _candidates, _judge, _commit
# ================================================================================================


def test_r25_match_wanted_helper_matrix():
    assert material_uses.match_wanted([], origin=None) is True
    assert material_uses.match_wanted([], origin="https://example.com/a.pdf") is True
    assert material_uses.match_wanted([], origin="chat_temp") is False
    assert material_uses.match_wanted([{"use": "ask"}], origin="chat_temp") is False
    assert material_uses.match_wanted([{"use": "ask"}], origin=None) is False
    assert material_uses.match_wanted([{"use": "learn"}], origin="chat_temp") is False
    assert material_uses.match_wanted([{"use": "learn"}], origin=None) is False
    assert material_uses.match_wanted([{"use": "supplement"}], origin="chat_temp") is True
    assert material_uses.match_wanted([{"use": "ask"}, {"use": "supplement"}], origin="chat_temp") is True
    assert source_match_flow.wanted([], origin="chat_temp") is False
    assert source_match_flow.wanted([], origin=None) is True
    assert source_match_flow.wanted(["supplement"], origin="chat_temp") is True


@pytest.mark.parametrize("with_vectors", [False, True])
def test_r25_chat_temp_untagged_never_scheduled_or_matched(flow, monkeypatch, with_vectors):  # noqa: F811
    pool, repo, deps, box = flow
    row = _add_chat_temp(
        pool,
        box["import_deps"],
        sid="temp_src",
        session_id="removed-chat",
        content=mf.MATERIAL + b"\nSecretChatContent\n",
        with_vectors=with_vectors,
        embedder=deps.embedder,
    )
    with pool.connection() as conn:
        assert forget_materials(conn, "u1", "removed-chat", [], mf.NOW)["source_use"] == 1
        assert store.uses_of(conn, "u1", row.source_id) == []

    box["llm"] = llm = FakeLLM(MatchPlan(verdicts=[MatchVerdict(n=1, sections=[1], why="leak")]))
    embed_calls: list[int] = []
    orig_embed = deps.embedder.embed_documents

    def count_embed(texts):
        embed_calls.append(len(texts))
        return orig_embed(texts)

    monkeypatch.setattr(deps.embedder, "embed_documents", count_embed)
    scheduled: list[tuple[str, str]] = []
    monkeypatch.setattr(source_match_flow, "_start", lambda wid, u, s: scheduled.append((wid, s)))
    source_match_flow.install(deps)
    try:
        # 1. Startup catch-up schedules normal untagged s1 ONLY, never chat_temp.
        count = source_match_flow.start_pending_matches(pool)
        assert count == 1
        assert [s for _, s in scheduled] == ["s1"]

        # 2. Direct start_match also skips chat_temp.
        scheduled.clear()
        source_match_flow.start_match("u1", row.source_id)
        assert scheduled == []
    finally:
        source_match_flow.uninstall()

    # 3. Direct run_match (simulating an already-queued task) skips cleanly with 0 embed/LLM/writes/notifies.
    assert mf.go(deps, sid=row.source_id) == "skipped"
    assert embed_calls == []
    assert llm.calls == []
    assert mf.matched(repo) == []
    assert box["notified"] == []


def test_r25_chat_temp_explicit_supplement_conversion_matches_and_notifies(flow, monkeypatch):  # noqa: F811
    pool, repo, deps, box = flow
    row = _add_chat_temp(
        pool,
        box["import_deps"],
        sid="temp_promoted",
        session_id="chat-1",
        content=mf.MATERIAL,
        with_vectors=False,
        embedder=deps.embedder,
    )
    runs = InlineSourceRuns(box["import_deps"]())
    added = material_uses.apply_use(
        pool,
        runs,
        "u1",
        row.source_id,
        "supplement",
        mf.NOW,
        source_events.source_added,
    )
    assert added.use == "supplement"

    scheduled: list[tuple[str, str]] = []
    monkeypatch.setattr(source_match_flow, "_start", lambda wid, u, s: scheduled.append((wid, s)))
    source_match_flow.install(deps)
    try:
        source_match_flow.start_pending_matches(pool)
    finally:
        source_match_flow.uninstall()
    assert any(s == row.source_id and added.use_id in wid for wid, s in scheduled)

    box["llm"] = FakeLLM(MatchPlan(verdicts=[MatchVerdict(n=1, sections=[1], why="promoted")]))
    with durable.virtual_workflow(source_match_flow.workflow_id("u1", row.source_id, added.use_id)):
        res = source_match_flow.run_match("u1", row.source_id, deps, use_id=added.use_id)
    assert res == "matched"
    assert any(ev.source_id == row.source_id for ev in mf.matched(repo))
    assert box["notified"] == ["u1"]


def test_r25_revoke_last_non_chat_use_vs_keep_valid_supplement_and_stage_guards(flow, monkeypatch):  # noqa: F811
    pool, repo, deps, box = flow
    row = _add_chat_temp(
        pool,
        box["import_deps"],
        sid="temp_revoke",
        session_id="chat-2",
        content=mf.MATERIAL,
        with_vectors=True,
        embedder=deps.embedder,
    )
    with pool.connection() as conn:
        sup_id = store.add_use(conn, "u1", row.source_id, "supplement", now=mf.NOW)
        # Forget chat session (removes `ask`), keep `supplement` -> still eligible!
        assert forget_materials(conn, "u1", "chat-2", [], mf.NOW)["source_use"] == 1
        assert material_uses.match_wanted(store.uses_of(conn, "u1", row.source_id), origin=row.origin)

    # Now revoke the last non-chat use (`supplement`) between _check and _candidates!
    box["llm"] = llm = FakeLLM(MatchPlan(verdicts=[MatchVerdict(n=1, sections=[1], why="no")]))
    embed_calls: list[int] = []
    orig_embed = deps.embedder.embed_documents
    monkeypatch.setattr(
        deps.embedder,
        "embed_documents",
        lambda texts: (embed_calls.append(len(texts)), orig_embed(texts))[1],
    )
    orig_check = source_match_flow._check

    def check_then_revoke(*args, **kwargs):
        out = orig_check(*args, **kwargs)
        with pool.connection() as conn:
            assert store.delete_use(conn, "u1", sup_id) is True
        return out

    monkeypatch.setattr(source_match_flow, "_check", check_then_revoke)
    with durable.virtual_workflow(source_match_flow.workflow_id("u1", row.source_id, sup_id)):
        assert source_match_flow.run_match("u1", row.source_id, deps, use_id=sup_id) == "skipped"
    assert embed_calls == []
    assert llm.calls == []
    assert mf.matched(repo) == []
    assert box["notified"] == []

    # Re-add supplement, then revoke between _candidates and _judge -> 0 LLM calls!
    monkeypatch.setattr(source_match_flow, "_check", orig_check)
    with pool.connection() as conn:
        sup_id2 = store.add_use(conn, "u1", row.source_id, "supplement", now=mf.NOW)
    orig_cands = source_match_flow._candidates

    def cands_then_revoke(*args, **kwargs):
        out = orig_cands(*args, **kwargs)
        with pool.connection() as conn:
            assert store.delete_use(conn, "u1", sup_id2) is True
        return out

    monkeypatch.setattr(source_match_flow, "_candidates", cands_then_revoke)
    with durable.virtual_workflow(source_match_flow.workflow_id("u1", row.source_id, sup_id2)):
        assert source_match_flow.run_match("u1", row.source_id, deps, use_id=sup_id2) == "skipped"
    assert llm.calls == []
    assert mf.matched(repo) == []
    assert box["notified"] == []

    # Control: keep valid supplement while revoking only `ask` -> matches normally!
    monkeypatch.setattr(source_match_flow, "_candidates", orig_cands)
    with pool.connection() as conn:
        ask_id = store.add_use(conn, "u1", row.source_id, "ask", now=mf.NOW)
        sup_id3 = store.add_use(conn, "u1", row.source_id, "supplement", now=mf.NOW)
        assert store.delete_use(conn, "u1", ask_id) is True
    with durable.virtual_workflow(source_match_flow.workflow_id("u1", row.source_id, sup_id3)):
        assert source_match_flow.run_match("u1", row.source_id, deps, use_id=sup_id3) == "matched"
    assert len(llm.calls) == 1
    assert any(ev.source_id == row.source_id for ev in mf.matched(repo))
    assert box["notified"] == ["u1"]


def test_r25_old_workflow_recovery_checks_candidates_judge_and_commit_directly(flow, monkeypatch):  # noqa: F811
    """Even if an old workflow already passed `_check` before upgrade, resuming into `_candidates`,
    `_judge`, or `_commit` on an untagged `chat_temp` source fails closed with 0 side effects."""
    pool, repo, deps, box = flow
    row = _add_chat_temp(
        pool,
        box["import_deps"],
        sid="temp_old_wf",
        session_id="chat-old",
        content=mf.MATERIAL,
        with_vectors=True,
        embedder=deps.embedder,
    )
    with pool.connection() as conn:
        forget_materials(conn, "u1", "chat-old", [], mf.NOW)
        secs = store.sections(conn, "u1", row.source_id)
        assert secs

    box["llm"] = llm = FakeLLM(MatchPlan(verdicts=[MatchVerdict(n=1, sections=[1], why="old")]))
    embed_calls: list[int] = []
    monkeypatch.setattr(deps.embedder, "embed_documents", lambda texts: embed_calls.append(len(texts)) or [])

    assert source_match_flow._check(deps, "u1", row.source_id) is None
    assert source_match_flow._candidates(deps, "u1", row.source_id) == "skipped"
    assert embed_calls == []
    assert source_match_flow._judge(
        deps, "u1", row.source_id, row.title, [["pmean", 0.9, [secs[0].section_id]]],
    ) == {"skipped": True}
    assert llm.calls == []
    assert source_match_flow._commit(
        deps, "u1", row.source_id, row.title,
        [{"page_id": "pmean", "title": "Mean", "why": "old", "section_ids": [secs[0].section_id], "locators": []}],
    ) is False
    assert mf.matched(repo) == []
    assert box["notified"] == []


# ================================================================================================
# R-11: Conditional epoch-checked cache & store writes under TranscriptCache._lock
# ================================================================================================


class _PlainStore:
    """Minimal TranscriptStore without put_if_epoch to verify fallback safety."""

    def __init__(self):
        self.items: dict[tuple, ImageTranscript] = {}
        self.by_src: dict[tuple[str, str], set[tuple]] = {}

    def get(self, key):
        return self.items.get(key)

    def get_latest(self, *, user_id, sha256=None, source_id=None, page=None,
                   prompt_version="", visibility="chat", forget_generation=0):
        for k, v in self.items.items():
            if k[0] == user_id and k[5] == forget_generation and (sha256 is None or k[1] == sha256):
                return v
        return None

    def put(self, key, value, *, source_id=None, page=None):
        self.items[key] = value
        if source_id:
            self.by_src.setdefault((key[0], source_id), set()).add(key)

    def evict_user(self, user_id):
        keys = [k for k in self.items if k[0] == user_id]
        for k in keys:
            self.items.pop(k, None)
        return len(keys)

    def evict_source(self, user_id, source_id):
        keys = list(self.by_src.pop((user_id, source_id), ()))
        for k in keys:
            self.items.pop(k, None)
        return len(keys)


def _vision_setup(tmp_path, *, store_obj=None, script=None):
    gw, _, _, _, provider, _ = vis._build_gateway(
        tmp_path,
        vis_a_script=script or [
            ChatTurn(text='{"summary":"first"}'),
            ChatTurn(text='{"summary":"second"}'),
        ],
        picks={("uA", "vision"): "openai/gpt-5.4", ("uB", "vision"): "openai/gpt-5.4"},
    )
    gens = {"uA": 0, "uB": 0}
    t = VisionTranscriber(gw, forget_gen_fn=lambda uid: gens[uid], store=store_obj)
    a = image_part(vis.PNG_1, "a.png").model_copy(update={"source_id": "a", "page": 1})
    b = image_part(vis.PNG_2, "b.png").model_copy(update={"source_id": "b", "page": 1})
    return gw, provider, gens, t, a, b


@pytest.mark.parametrize("evict_kind", ["source", "user"])
@pytest.mark.parametrize("window", ["during_call", "after_call_before_write"])
def test_r11_eviction_during_or_after_provider_call_never_populates_cache_or_store(
    tmp_path, monkeypatch, evict_kind, window,
):
    from evowiki.sources import vision_pages as vp

    backing = TranscriptCache()
    gw, _, _, t, a, _ = _vision_setup(tmp_path, store_obj=backing)

    def do_evict():
        if evict_kind == "source":
            t.evict_source("uA", "a")
        else:
            t.evict_user("uA")

    if window == "during_call":
        real_converse = gw.converse

        def interleave(*args, **kw):
            res = real_converse(*args, **kw)
            do_evict()
            return res

        monkeypatch.setattr(gw, "converse", interleave)
    else:
        real_parse = vp._parse_transcript

        def parse_then_evict(raw):
            parsed = real_parse(raw)
            do_evict()
            return parsed

        monkeypatch.setattr(vp, "_parse_transcript", parse_then_evict)

    out = t.transcribe_images([a], user_id="uA")
    assert out[0].summary == "first"
    assert t.get_cached(a, user_id="uA") is None
    assert t.get_historical(user_id="uA", source_id="a", page=1) is None
    assert t.get_historical(user_id="uA", sha256=a.sha256) is None
    assert backing.get_latest(user_id="uA", source_id="a", page=1, forget_generation=0) is None
    assert backing.get_latest(user_id="uA", sha256=a.sha256, forget_generation=0) is None


def test_r11_eviction_between_cache_put_and_plain_store_put_does_not_persist_to_store(
    tmp_path, monkeypatch,
):
    backing = _PlainStore()
    _gw, _, _, t, a, _ = _vision_setup(tmp_path, store_obj=backing)
    orig_put_if_epoch = t.cache.put_if_epoch

    def put_then_evict(*args, **kw):
        ok = orig_put_if_epoch(*args, **kw)
        t.evict_source("uA", "a")
        return ok

    monkeypatch.setattr(t.cache, "put_if_epoch", put_then_evict)
    t.transcribe_images([a], user_id="uA")
    assert t.get_cached(a, user_id="uA") is None
    assert backing.items == {}


def test_r11_unrelated_source_or_user_eviction_preserves_cache_and_store(tmp_path, monkeypatch):
    backing = TranscriptCache()
    gw, _, _, t, a, _ = _vision_setup(tmp_path, store_obj=backing)
    real_converse = gw.converse

    def interleave(*args, **kw):
        res = real_converse(*args, **kw)
        t.evict_source("uA", "other_src")
        t.evict_user("uB")
        return res

    monkeypatch.setattr(gw, "converse", interleave)
    out = t.transcribe_images([a], user_id="uA")
    assert out[0].summary == "first"
    assert t.get_cached(a, user_id="uA").summary == "first"
    assert t.get_historical(user_id="uA", source_id="a", page=1).summary == "first"
    assert backing.get_latest(user_id="uA", source_id="a", page=1, forget_generation=0).summary == "first"


# ================================================================================================
# R-16: Mid-batch forget_generation & real DBOS/ForgetService reachability + end-to-end protection
# ================================================================================================


def test_r16_direct_batch_stops_on_forget_gen_or_target_source_eviction(tmp_path, monkeypatch):
    # 1. forget_gen bump mid-batch: stops after image 1, 0 calls for image 2, 0 cache entries
    gw, prov, gens, t, a, b = _vision_setup(tmp_path / "fgen")
    real = gw.converse

    def bump_gen(*args, **kw):
        res = real(*args, **kw)
        gens["uA"] = 1
        return res

    monkeypatch.setattr(gw, "converse", bump_gen)
    out = t.transcribe_images([a, b], user_id="uA")
    assert len(prov.chat_calls) == 1
    assert len(out) == 1
    assert t.get_cached(a, user_id="uA") is None
    assert t.get_cached(b, user_id="uA") is None

    # 2. Target source `b` evicted during `a`: stops before `b` (`a` stays cached, `b` never sent)
    gw2, prov2, _, t2, a2, b2 = _vision_setup(tmp_path / "evict_b")
    real2 = gw2.converse

    def evict_b(*args, **kw):
        res = real2(*args, **kw)
        t2.evict_source("uA", "b")
        return res

    monkeypatch.setattr(gw2, "converse", evict_b)
    out2 = t2.transcribe_images([a2, b2], user_id="uA")
    assert len(prov2.chat_calls) == 1
    assert [x.summary for x in out2] == ["first"]
    assert t2.get_cached(a2, user_id="uA").summary == "first"
    assert t2.get_cached(b2, user_id="uA") is None


def _insert_dbos_pending(conn, wid: str) -> None:
    conn.execute(
        "insert into dbos.workflow_status (workflow_uuid, status, name, inputs, output, priority) "
        "values (%s, 'PENDING', 'evowiki.assistant_turn', '', '', 0)",
        (wid,),
    )


def _insert_pg_image(conn, uid: str, sid: str, data: bytes, sessions: tuple[str, ...]) -> None:
    sha = hashlib.sha256(data).hexdigest()
    row = SourceRow(
        source_id=sid,
        user_id=uid,
        kind="image",
        title=f"{sid}.png",
        sha256=sha,
        bytes=len(data),
        pages=1,
        status="ready",
        error=None,
        unreadable_pages=(),
        toc_mode=None,
        progress={"end": "done", "mode": "ask"},
        origin="chat_temp",
        created_at=T0,
        updated_at=T0,
        deleted_at=None,
    )
    store.insert_source(conn, row, data, "image/png")
    for sess in sessions:
        store.add_use(conn, uid, sid, "ask", session_id=sess, now=T0)


def test_r16_same_session_forget_blocked_by_pending_dbos_turn(pool, tmp_path, app_db_url):
    """Same-session forget while `turn:D:m1` is PENDING in real DBOS `workflow_status` is blocked
    by `ForgetBusy`, leaving the session's sources and `forget_generation` untouched."""
    try:
        dbos_app.launch(app_db_url, app_version="a3-r16-same-sess")
    finally:
        dbos_app.shutdown()

    w = build_forget_world(pool, tmp_path)
    files = PgMemoryFileStore(pool)
    with pool.connection() as conn:
        _insert_pg_image(conn, "u1", "img_a", vis.PNG_1, ("D",))
        _insert_pg_image(conn, "u1", "img_b", vis.PNG_2, ("D",))
        _insert_dbos_pending(conn, "turn:D:m1")

    blocked = w.service.forget_session(
        "u1", "D", delete_source_ids=["img_a", "img_b"], requested_by="test",
    )
    assert blocked.state == "failed" and "ForgetBusy" in (blocked.error or "")
    assert files.forget_generation("u1") == 0
    with pool.connection() as conn:
        assert store.get_source(conn, "u1", "img_a").deleted_at is None
        assert store.get_source(conn, "u1", "img_b").deleted_at is None


def test_r16_real_dbos_forget_reachability_and_turn_protection(pool, tmp_path, app_db_url, monkeypatch):
    """Proves with real Postgres + real DBOS schema + real ForgetService + real PgAttachmentReader:
    1. Cross-session shared-source forget (`A` deletes shared `img_a`, `img_b` while untainted
       `turn:D:m1` is PENDING) COMMITS (production-reachable!) and our fix aborts before calling
       vision on `img_b`, caches nothing, and fails the turn with `AttachmentGone` (0 assistant calls).
    2. Unrelated-session forget (`C` forgets with `delete_source_ids=[]` while `turn:D:m2` is
       PENDING) COMMITS and bumps `forget_generation`, while our fix verifies `D`, `img_c`, `img_d`
       are still live and completes the legitimate turn cleanly!
    """
    try:
        dbos_app.launch(app_db_url, app_version="a3-r16-test")
    finally:
        dbos_app.shutdown()

    w = build_forget_world(pool, tmp_path)
    files = PgMemoryFileStore(pool)
    pg_reader = PgAttachmentReader(pool)
    with pool.connection() as conn:
        _insert_pg_image(conn, "u1", "img_a", vis.PNG_1, ("A", "D"))
        _insert_pg_image(conn, "u1", "img_b", vis.PNG_2, ("A", "D"))
        _insert_pg_image(conn, "u1", "img_c", vis.PNG_1 + b"\x11", ("D",))
        _insert_pg_image(conn, "u1", "img_d", vis.PNG_2 + b"\x22", ("D",))
        _insert_dbos_pending(conn, "turn:D:m1")

    # 1. Cross-session shared-source forget (`A` deletes `img_a`, `img_b`) COMMITS while `turn:D:m1`
    #    is PENDING -> production-reachable! Verify `run_turn` aborts before `img_b`, caches nothing,
    #    and never calls the assistant LLM.
    gw, _, _, ds_prov, vis_prov, _ = vis._build_gateway(
        tmp_path / "gw_shared",
        ds_script=[ChatTurn(text="SHOULD_NOT_ANSWER")],
        vis_a_script=[
            ChatTurn(text=json.dumps({"summary": "secret-a"})),
            ChatTurn(text=json.dumps({"summary": "secret-b-must-not-call"})),
        ],
        picks={("u1", "vision"): "openai/gpt-5.4"},
    )
    transcriber = VisionTranscriber(gw, forget_gen_fn=files.forget_generation)
    real_converse = gw.converse
    forget_ran = []

    def forget_shared_mid_batch(*args, **kwargs):
        res = real_converse(*args, **kwargs)
        if not forget_ran:
            out = w.service.forget_session(
                "u1", "A", delete_source_ids=["img_a", "img_b"], requested_by="test",
            )
            forget_ran.append(out)
        return res

    monkeypatch.setattr(gw, "converse", forget_shared_mid_batch)
    info_d: SessionInfo = w.sessions.info("D")
    ids = Ids()
    deps = TurnDeps(
        gateway=gw,
        tools=tools(),
        store=w.sessions,
        data=Data(),
        new_id=ids,
        clock=lambda: T0,
        attachments=pg_reader,
        sees_images=lambda _acct: False,
        vision_transcriber=transcriber,
    )
    events = list(run_turn(deps, info_d, MessageIn(text="看两张图", attachments=("img_a", "img_b"))))
    assert len(forget_ran) == 1 and forget_ran[0].state == "committed"
    assert files.forget_generation("u1") == 1
    # Only 1 vision call (img_b NEVER sent), 0 assistant LLM calls, clean AttachmentGone error!
    assert len(vis_prov.chat_calls) == 1
    assert len(ds_prov.chat_calls) == 0
    assert events[-1].type == "error" and events[-1].code == "bad_request"
    assert events[-1].detail == GONE_DETAIL
    assert transcriber.get_historical(user_id="u1", source_id="img_a", page=1) is None
    assert transcriber.get_historical(user_id="u1", source_id="img_b", page=1) is None

    # 3. Unrelated-session forget (`C`, delete_source_ids=[]) commits while `turn:D:m2` is PENDING.
    #    `img_c` and `img_d` stay alive -> legitimate turn verifies live sources & completes!
    with pool.connection() as conn:
        _insert_dbos_pending(conn, "turn:D:m2")
    gw2, _, _, ds_prov2, vis_prov2, _ = vis._build_gateway(
        tmp_path / "gw_unrelated",
        ds_script=[ChatTurn(text="两张图都看懂了")],
        vis_a_script=[
            ChatTurn(text=json.dumps({"summary": "live-c"})),
            ChatTurn(text=json.dumps({"summary": "live-d"})),
        ],
        picks={("u1", "vision"): "openai/gpt-5.4"},
    )
    transcriber2 = VisionTranscriber(gw2, forget_gen_fn=files.forget_generation)
    orig_salted2 = gw2.salted
    unrelated_ran = []

    def salted_with_unrelated_forget(salt):
        sub = orig_salted2(salt)
        real_sub = sub.converse

        def wrapped(*args, **kwargs):
            res = real_sub(*args, **kwargs)
            if not unrelated_ran:
                out = w.service.forget_session("u1", "C", delete_source_ids=[], requested_by="test")
                unrelated_ran.append(out)
            return res

        sub.converse = wrapped  # type: ignore[method-assign]
        return sub

    monkeypatch.setattr(gw2, "salted", salted_with_unrelated_forget)
    deps2 = TurnDeps(
        gateway=gw2,
        tools=tools(),
        store=w.sessions,
        data=Data(),
        new_id=ids,
        clock=lambda: T0,
        attachments=pg_reader,
        sees_images=lambda _acct: False,
        vision_transcriber=transcriber2,
    )
    events2 = list(run_turn(deps2, info_d, MessageIn(text="看另外两张图", attachments=("img_c", "img_d"))))
    assert len(unrelated_ran) == 1 and unrelated_ran[0].state == "committed"
    assert files.forget_generation("u1") == 2
    assert events2[-1].type == "done"
    assert len(vis_prov2.chat_calls) == 2
    assert len(ds_prov2.chat_calls) == 1
    sent_parts = str(ds_prov2.chat_calls[0].messages[-1].parts)
    assert "live-c" in sent_parts and "live-d" in sent_parts


def test_r16_direct_source_delete_mid_batch_aborts_without_forget_gen_bump(
    pool, tmp_path, monkeypatch,
):
    """Direct `DELETE /wiki/sources/{id}` (`store.soft_delete`) does not bump `forget_generation`,
    yet mid-batch deletion of `img_b` during `img_a`'s call must still stop before sending `img_b`,
    leave 0 cache entries for `img_b`, and abort the turn with `AttachmentGone`."""
    w = build_forget_world(pool, tmp_path)
    pg_reader = PgAttachmentReader(pool)
    with pool.connection() as conn:
        _insert_pg_image(conn, "u1", "del_a", vis.PNG_1, ("D",))
        _insert_pg_image(conn, "u1", "del_b", vis.PNG_2, ("D",))

    gw, _, _, ds_prov, vis_prov, _ = vis._build_gateway(
        tmp_path / "gw_del",
        ds_script=[ChatTurn(text="SHOULD_NOT_ANSWER")],
        vis_a_script=[
            ChatTurn(text=json.dumps({"summary": "del-a"})),
            ChatTurn(text=json.dumps({"summary": "del-b-must-not-call"})),
        ],
        picks={("u1", "vision"): "openai/gpt-5.4"},
    )
    transcriber = VisionTranscriber(gw, forget_gen_fn=lambda _u: 0)
    real_converse = gw.converse
    deleted_once = []

    def delete_b_mid_batch(*args, **kwargs):
        res = real_converse(*args, **kwargs)
        if not deleted_once:
            with pool.connection() as conn:
                assert store.soft_delete(conn, "u1", "del_b", T0) is True
            deleted_once.append(True)
        return res

    monkeypatch.setattr(gw, "converse", delete_b_mid_batch)
    info_d = w.sessions.info("D")
    deps = TurnDeps(
        gateway=gw,
        tools=tools(),
        store=w.sessions,
        data=Data(),
        new_id=Ids(),
        clock=lambda: T0,
        attachments=pg_reader,
        sees_images=lambda _acct: False,
        vision_transcriber=transcriber,
    )
    events = list(run_turn(deps, info_d, MessageIn(text="对比", attachments=("del_a", "del_b"))))
    assert deleted_once == [True]
    assert len(vis_prov.chat_calls) == 1
    assert len(ds_prov.chat_calls) == 0
    assert events[-1].type == "error" and events[-1].code == "bad_request"
    assert events[-1].detail == GONE_DETAIL
    assert transcriber.get_historical(user_id="u1", source_id="del_b", page=1) is None
