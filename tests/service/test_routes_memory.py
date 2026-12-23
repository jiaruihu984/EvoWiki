"""Card B3 (R-03) HTTP integration tests for `/assistant/memory/*` production routes:
- `GET /assistant/memory/migration` (dry-run preview + status)
- `POST /assistant/memory/migration` (legacy 6-column migration, new-user init, idempotent retry, conflict)
- `POST /assistant/memory/autodream` (manual trigger, language_rule adaptation)
- `GET /assistant/memory/files` & `GET /assistant/memory/files/{slug}` (list/view MEMORY.md + topics/*.md)
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from evowiki.assistant.pg_store import PgSessionStore
from evowiki.conversation.session import SessionInfo
from evowiki.goals.language import language_rule
from evowiki.goals.profile_note import KNOWN, WANT, WHO, Profile
from evowiki.llm.chat import ChatTurn, ToolCall
from evowiki.llm.gateway import Gateway
from evowiki.llm.log import CallLog
from evowiki.llm.models import GatewayConfig, ModelRef
from evowiki.llm.scripted import ScriptedChatProvider
from evowiki.memory.autodream import AUTODREAM_PURPOSE
from evowiki.memory.files_store import PgMemoryFileStore
from evowiki.memory.markdown import content_sha256, render_memory_doc
from evowiki.memory.migration import is_user_migrated
from evowiki.profile.store import PgProfileStore
from evowiki.retrieval.embed import HashingEmbedder
from evowiki.service.app import create_app
from evowiki.service.wiring.assistant_wiring import build_assistant
from tests.memory.generation import bump_forget_generation
from tests.service.conftest import H, signup

NOW = datetime(2026, 12, 22, 12, 0, tzinfo=UTC)


def _wire_app(services, tmp_path: Path):
    dream_requests: list[object] = []
    step = {"n": 0}

    def _chat(_model, req):
        if req.purpose == AUTODREAM_PURPOSE:
            dream_requests.append(req)
            step["n"] += 1
            if step["n"] % 3 == 1:
                return ChatTurn(tool_calls=(ToolCall(id=f"s_{step['n']}", name="search_new_sessions", args={}),))
            if step["n"] % 3 == 2:
                return ChatTurn(
                    tool_calls=(
                        ToolCall(
                            id=f"w_{step['n']}",
                            name="write_memory_file",
                            args={
                                "slug": "MEMORY",
                                "title": "",
                                "auto_dreamed": "- AutoDream consolidated: prefers visual linear algebra intuition",
                            },
                        ),
                        ToolCall(
                            id=f"t_{step['n']}",
                            name="write_memory_file",
                            args={
                                "slug": "linear-algebra",
                                "title": "Linear Algebra",
                                "auto_dreamed": "- Covered eigenvalues and rank",
                            },
                        ),
                    )
                )
            return ChatTurn(text="Consolidated.")
        return ChatTurn(text="ok")

    prov = ScriptedChatProvider("scripted", _chat)
    ref = ModelRef(provider="scripted", model="m")
    gw = Gateway(
        GatewayConfig(generator=ref, verifier=ref, allow_single_provider=True),
        CallLog(tmp_path / "memory_routes.jsonl"),
        mode="record",
        providers={"scripted": prov},
    )
    services.gateway = gw
    services.assistant = build_assistant(
        services.pool,
        gw,
        HashingEmbedder(),
        services.clock,
    )
    client = TestClient(create_app(services), base_url="http://127.0.0.1")
    return client, dream_requests


def _make_legacy_unmigrated_user(services, uid: str, *, lang: str = "zh") -> None:
    """Seed a pre-existing legacy user row without running new-user memory initialization."""
    from evowiki.schema import Lang
    from evowiki.store.locks import user_writer
    from evowiki.store.users import UserRow, create_user
    from evowiki.store.wiki import append_wiki_events
    from evowiki.wikiapp.events import LanguageSet

    l_enum = Lang.EN if lang == "en" else Lang.ZH
    with user_writer(services.pool, uid) as tx:
        create_user(
            tx.conn,
            UserRow(user_id=uid, background="none", condition="S2", lang=l_enum, created_at=services.clock()),
        )
        ev = LanguageSet(language=l_enum)
        append_wiki_events(tx, [(services.new_id("wev"), services.clock(), ev.type, ev.model_dump(mode="json"))])


def test_d06_initialized_user_can_confirm_local_profile_once(services, tmp_path: Path):
    client, _ = _wire_app(services, tmp_path)
    try:
        uid = "u_local"
        signup(client, uid, lang="zh")
        route = "/assistant/memory/migration"
        target = "/assistant/memory/files/MEMORY"
        text = "## About me\n- Local engineer\n## What I want to learn\n- Learn geometry"
        key = "local-md-" + content_sha256(text)[:48]
        prev = client.get(route, headers=H(uid), params={"vault_id": key}).json()
        assert prev["migrated"] and prev["migration_status"] == "not_started"
        req = {"vault_id": key, "legacy_markdown": text, "mode": "migrate",
               "expected_baseline_sha": prev["target_baseline_sha"]}
        before = client.get(target, headers=H(uid)).json()
        edit = {"expected_version": before["version"], "content": render_memory_doc("Server", user_pinned="- Keep me")}
        assert client.put(target, headers=H(uid), json=edit).status_code == 200
        assert client.post(route, headers=H(uid), json=req).status_code == 409
        req["expected_baseline_sha"] = client.get(target, headers=H(uid)).json()["sha256"]
        assert client.post(route, headers=H(uid), json=req).status_code == 200
        after = client.get(target, headers=H(uid)).json()
        assert all(after["content"].count(line) == 1 for line in ("Local engineer", "Learn geometry", "Keep me"))
        assert client.post(route, headers=H(uid), json=req).json()["status"] == "already_completed"
        assert client.get(target, headers=H(uid)).json() == after
        assert client.get(route, headers=H(uid), params={"vault_id": key}).json()["migration_status"] == "completed"
    finally:
        client.close()


def test_f08_http_legacy_migration_autodream_files_and_wrapup_switch(services, tmp_path: Path):
    client, dream_requests = _wire_app(services, tmp_path)
    try:
        _make_legacy_unmigrated_user(services, "u_leg", lang="zh")
        _make_legacy_unmigrated_user(services, "u_other", lang="zh")

        # Seed legacy 6-column profile data in Postgres
        pstore = PgProfileStore(services.pool, services.clock)
        pstore.update(
            "u_leg",
            lambda _p: Profile(
                owned={
                    WHO: ("计算机系大二学生",),
                    WANT: ("打牢概率论与线性代数基础",),
                },
                version="legacy-v1",
            ),
        )

        # 1. GET /assistant/memory/migration -> dry-run preview (zero writes)
        r_prev = client.get("/assistant/memory/migration", headers=H("u_leg"))
        assert r_prev.status_code == 200, r_prev.text
        prev = r_prev.json()
        assert prev["migrated"] is False
        assert prev["migration_status"] == "not_started"
        assert prev["has_legacy_data"] is True
        assert prev["uses_autodream"] is False
        assert prev["parity_ok"] is True
        assert prev["conflicts"] == []
        assert any("计算机系大二学生" in ln for ln in prev["mapped_pinned_lines"])
        assert any("打牢概率论与线性代数基础" in ln for ln in prev["mapped_pinned_lines"])
        assert KNOWN in prev["skipped_derived_sections"]
        assert PgMemoryFileStore(services.pool).get("u_leg", "MEMORY") is None

        # 2. GET /assistant/memory/files before migration -> empty list
        r_empty = client.get("/assistant/memory/files", headers=H("u_leg"))
        assert r_empty.status_code == 200
        assert r_empty.json()["migrated"] is False
        assert r_empty.json()["files"] == []

        # 3. POST /assistant/memory/migration -> executes lossless migration
        r_exec = client.post(
            "/assistant/memory/migration",
            json={"vault_id": "default", "expected_baseline_sha": prev["target_baseline_sha"]},
            headers=H("u_leg"),
        )
        assert r_exec.status_code == 200, r_exec.text
        exec_body = r_exec.json()
        assert exec_body["status"] == "completed"
        assert exec_body["migrated"] is True
        assert exec_body["memory_sha256"] == prev["candidate_sha256"]
        assert is_user_migrated(services.pool, "u_leg") is True

        # 4. Repeat POST /assistant/memory/migration -> idempotent already_completed
        r_rep = client.post("/assistant/memory/migration", json={"vault_id": "default"}, headers=H("u_leg"))
        assert r_rep.status_code == 200, r_rep.text
        assert r_rep.json()["status"] == "already_completed"
        assert r_rep.json()["memory_sha256"] == exec_body["memory_sha256"]

        # 5. Seed sessions and verify wrapup automatically switched to AutoDream path!
        sessions = PgSessionStore(services.pool)
        t0 = services.clock() - timedelta(hours=1)
        for i in range(5):
            sid = f"http_s_{i}"
            sessions.create(SessionInfo(session_id=sid, user_id="u_leg", page_id=None, note_concept_id=None, created_at=t0 + timedelta(minutes=i)))
            sessions.append(sid, f"eu_{i}", "user", {"message_id": f"m_{i}", "text": f"特征值问题 {i}"}, t0 + timedelta(minutes=i))
            sessions.append(sid, f"ea_{i}", "assistant", {"message_id": f"a_{i}", "text": f"特征值几何意义 {i}"}, t0 + timedelta(minutes=i))

        # 6. POST /assistant/memory/autodream -> manual AutoDream updates auto_dreamed & writes topic
        r_dream = client.post("/assistant/memory/autodream", headers=H("u_leg"))
        assert r_dream.status_code == 200, r_dream.text
        dream = r_dream.json()
        assert dream["status"] == "ok"
        assert dream["sessions_scanned"] == 5
        assert "MEMORY" in dream["files_written"]
        assert "linear-algebra" in dream["files_written"]
        assert dream["watermark_seq"] == 5
        assert dream["watermark_session_id"] == "http_s_4"
        assert language_rule("zh") in dream_requests[0].system

        # 7. GET /assistant/memory/files & /files/{slug} return MEMORY.md + topics and enforce user isolation
        r_files = client.get("/assistant/memory/files", headers=H("u_leg"))
        assert r_files.status_code == 200
        files_body = r_files.json()
        assert files_body["migrated"] is True
        assert files_body["autodream"]["last_status"] == "ok"
        assert [f["slug"] for f in files_body["files"]] == ["MEMORY", "linear-algebra"]
        mem_content = files_body["files"][0]["content"]
        assert "计算机系大二学生" in mem_content
        assert "prefers visual linear algebra intuition" in mem_content

        r_topic = client.get("/assistant/memory/files/linear-algebra", headers=H("u_leg"))
        assert r_topic.status_code == 200
        assert "Covered eigenvalues and rank" in r_topic.json()["content"]

        # Cross-user isolation: u_other cannot see u_leg's files
        r_other = client.get("/assistant/memory/files", headers=H("u_other"))
        assert r_other.status_code == 200
        assert r_other.json()["files"] == []
        assert client.get("/assistant/memory/files/linear-algebra", headers=H("u_other")).status_code == 404
    finally:
        services.assistant.shutdown(wait=True)


def test_f08_http_new_user_init_conflict_and_english_autodream(services, tmp_path: Path):
    client, dream_requests = _wire_app(services, tmp_path)
    try:
        signup(client, "u_en_new", lang="en")
        _make_legacy_unmigrated_user(services, "u_conflict", lang="zh")

        # 1. New English user (POST /users auto-initializes canonical memory & marks migrated, C03!)
        r_prev = client.get("/assistant/memory/migration", headers=H("u_en_new"))
        assert r_prev.status_code == 200
        assert r_prev.json()["has_legacy_data"] is False
        assert r_prev.json()["migrated"] is True
        assert is_user_migrated(services.pool, "u_en_new") is True

        r_init = client.post("/assistant/memory/migration", headers=H("u_en_new"))
        assert r_init.status_code == 200, r_init.text
        assert r_init.json()["status"] == "already_completed"
        assert r_init.json()["migrated"] is True

        # Trigger manual AutoDream for English user -> receives language_rule("en")
        sessions = PgSessionStore(services.pool)
        t0 = services.clock() - timedelta(minutes=30)
        sessions.create(SessionInfo(session_id="en_s1", user_id="u_en_new", page_id=None, note_concept_id=None, created_at=t0))
        sessions.append("en_s1", "en_u1", "user", {"message_id": "em1", "text": "Explain SVD intuitively"}, t0)
        sessions.append("en_s1", "en_a1", "assistant", {"message_id": "ea1", "text": "SVD decomposes a matrix into rotation-scale-rotation."}, t0)

        r_dream = client.post("/assistant/memory/autodream", headers=H("u_en_new"))
        assert r_dream.status_code == 200, r_dream.text
        assert r_dream.json()["status"] == "ok"
        assert len(dream_requests) >= 1
        assert language_rule("en") in dream_requests[0].system

        # 2. Legacy user with existing unmigrated MEMORY.md and mismatched baseline -> 409 conflict
        PgProfileStore(services.pool, services.clock).update(
            "u_conflict",
            lambda _p: Profile(owned={WHO: ("物理老师",)}, version="v1"),
        )
        PgMemoryFileStore(services.pool).put(
            "u_conflict",
            "MEMORY",
            render_memory_doc("全局记忆", user_pinned="- 已存在的手动记忆"),
            kind="index",
            actor="user",
            now=services.clock(),
        )
        r_conf = client.post(
            "/assistant/memory/migration",
            json={"expected_baseline_sha": "deadbeef" * 8},
            headers=H("u_conflict"),
        )
        assert r_conf.status_code == 409, r_conf.text
        assert r_conf.json()["status"] == "conflict"
        assert r_conf.json()["migrated"] is False
        assert "已存在的手动记忆" in PgMemoryFileStore(services.pool).get("u_conflict", "MEMORY").content  # type: ignore[union-attr]
    finally:
        services.assistant.shutdown(wait=True)


MIGRATION_URL = "/assistant/memory/migration"


def _migration_client(services, tmp_path):
    client, _ = _wire_app(services, tmp_path)
    _make_legacy_unmigrated_user(services, "u_leg", lang="zh")
    PgProfileStore(services.pool, services.clock).update(
        "u_leg", lambda _: Profile(owned={WHO: ("LegacyUser",)}, version="legacy-v1")
    )
    return client, PgMemoryFileStore(services.pool)


def _write_user_memory(files):
    return files.put(
        "u_leg",
        "MEMORY",
        render_memory_doc("M", user_pinned="- PinMarker", auto_dreamed="- AutoMarker"),
        kind="index",
        actor="user",
        now=NOW,
    )


@pytest.mark.parametrize("phase", ["before", "race", "edit", "forget", "retry"])
def test_migration_preserves_user_edits(services, tmp_path, monkeypatch, phase):
    from evowiki.memory import migration

    c, files = _migration_client(services, tmp_path)
    try:
        h = H("u_leg")
        if phase in ("before", "edit"):
            _write_user_memory(files)
        p = c.get(MIGRATION_URL, headers=h).json()
        data = {"expected_baseline_sha": p["target_baseline_sha"]}
        if phase in ("race", "edit", "forget"):
            real = migration.preview_migration

            def after(**kw):
                out = real(**kw)
                if phase == "forget":
                    bump_forget_generation(files, "u_leg")
                elif phase == "edit":
                    files.put("u_leg", "MEMORY", "new manual edit", kind="index", actor="user", now=NOW)
                else:
                    _write_user_memory(files)
                return out

            monkeypatch.setattr(migration, "preview_migration", after)
        r = c.post(MIGRATION_URL, headers=h, json=data)
        if phase == "retry":
            assert r.status_code == 200 and is_user_migrated(services.pool, "u_leg")
            _write_user_memory(files)
            r = c.post(MIGRATION_URL, headers=h, json=data)
            assert is_user_migrated(services.pool, "u_leg")
            assert r.json()["migrated"] is True
        assert r.status_code == (200 if phase == "before" else 409)
        if phase == "forget":
            assert files.get("u_leg", "MEMORY") is None
            return
        content = files.get("u_leg", "MEMORY").content
        if phase == "edit":
            assert content == "new manual edit"
            return
        if phase == "before":
            assert "LegacyUser" in content
            assert c.post(MIGRATION_URL, headers=h, json=data).status_code == 200
        assert "PinMarker" in content and "AutoMarker" in content
    finally:
        c.close()


@pytest.mark.parametrize("phase", ["pending", "failed", "committed"])
def test_pending_files(services, tmp_path, phase):
    import tests.memory.forget_world as fw

    c, _ = _wire_app(services, tmp_path)
    try:
        w = fw.build(services.pool, tmp_path)
        files = PgMemoryFileStore(services.pool)
        marker = fw.WORDS["a1"]
        files.put(
            "u1",
            "MEMORY",
            render_memory_doc("M", auto_dreamed="- " + marker),
            kind="index",
            actor="autodream",
            now=NOW,
        )
        rid = w.service.request_session("u1", "A", revoke_rule_ids=["si1"], requested_by="test")
        if phase == "failed":
            w.harness.fail = RuntimeError("retry")
        if phase != "pending":
            assert w.service.run(rid).state == phase
        if phase != "committed":
            assert c.post(MIGRATION_URL, headers=H("u1"), json={}).status_code == 409
        assert c.get("/assistant/memory/files", headers=H("u2")).status_code == 200
        for path in ["files", "files?slug=MEMORY", "files/MEMORY", "migration"]:
            r = c.get("/assistant/memory/" + path, headers=H("u1"))
            assert r.status_code == (200 if phase == "committed" else 409)
            assert marker not in r.text
    finally:
        c.close()
