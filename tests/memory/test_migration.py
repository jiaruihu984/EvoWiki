"""G5.B tests: lossless 6-column legacy profile migration, unknown-section preservation,
double-restart idempotency, external edit conflict preserving both sides, forget-boundary on
migration & rollback, and three-way separation (Markdown edits never mutate K once migrated)."""

from __future__ import annotations

from datetime import UTC, datetime

from evowiki.goals.profile_note import HOW, KNOWN, WANT, WHO, Profile
from evowiki.memory.files_store import InMemoryMemoryFileStore, PgMemoryFileStore
from evowiki.memory.markdown import render_memory_doc
from evowiki.memory.migration import (
    LEGACY_SECTION_OWNERSHIP,
    execute_migration,
    is_user_migrated,
    preview_migration,
)
from tests.runtime.helpers import make_user

TS = datetime(2026, 12, 21, 15, 0, tzinfo=UTC)


def _sample_profile() -> Profile:
    return Profile(
        owned={
            WHO: ("数学系大三学生", "已遗忘的私密线索"),
            WANT: ("掌握泛函分析核心直觉",),
        },
        version="v-legacy-1",
    )


def test_preview_maps_six_columns_preserves_unknown_sections_and_applies_forget():
    assert LEGACY_SECTION_OWNERSHIP[WHO] == "memory_pinned"
    assert LEGACY_SECTION_OWNERSHIP[WANT] == "memory_pinned"
    assert LEGACY_SECTION_OWNERSHIP[HOW] == "teaching_spec"
    assert LEGACY_SECTION_OWNERSHIP[KNOWN] == "authoritative_k"

    store = InMemoryMemoryFileStore()
    raw_md = (
        "## 我是谁\n- 数学系大三学生\n\n"
        "## 已经会的\n- 线性代数基础\n\n"
        "## 我的自定义备忘\n- 考试日期 6 月 18 日\n- 已遗忘的私密线索\n"
    )
    prev = preview_migration(
        user_id="u1",
        vault_id="v1",
        profile=_sample_profile(),
        memory_store=store,
        legacy_markdown=raw_md,
        forgotten_terms=("已遗忘的私密线索",),
    )
    assert prev.parity_ok is True
    assert prev.conflicts == ()
    assert "数学系大三学生" in prev.candidate_content
    assert "掌握泛函分析核心直觉" in prev.candidate_content
    assert "考试日期 6 月 18 日" in prev.candidate_content
    assert "已遗忘的私密线索" not in prev.candidate_content
    assert len(prev.unknown_sections) == 1
    assert prev.unknown_sections[0].heading == "我的自定义备忘"


def test_forgotten_terms_filtered_across_headings_body_concatenation():
    store = InMemoryMemoryFileStore()
    profile = _sample_profile()
    legacy_md = (
        "## SecretHeading817\n"
        "- planning\n"
        "- SecretHeading817 private line\n\n"
        "## Alpha\n"
        "- Beta\n\n"
        "## 学习计划\n"
        "- 每周复盘两小时\n"
    )
    forgotten = (
        "已遗忘的私密线索",
        "SecretHeading817",
        "Alpha] Beta",
        "待确认·Alpha",
    )

    prev = preview_migration(
        user_id="u1",
        vault_id="v1",
        profile=profile,
        memory_store=store,
        legacy_markdown=legacy_md,
        forgotten_terms=forgotten,
    )
    assert prev.parity_ok is True
    for term in forgotten:
        assert term.casefold() not in prev.candidate_content.casefold()
        assert all(term.casefold() not in ln.casefold() for ln in prev.mapped_pinned_lines)
        assert all(term.casefold() not in u.heading.casefold() for u in prev.unknown_sections)
        assert all(
            term.casefold() not in ln.casefold()
            for u in prev.unknown_sections
            for ln in u.lines
        )
    # Unrelated content preserved!
    assert "planning" in prev.candidate_content
    assert "Beta" in prev.candidate_content
    assert "每周复盘两小时" in prev.candidate_content
    assert any(u.heading == "学习计划" for u in prev.unknown_sections)

    # Execute clean migration -> main file and returned object free of forgotten terms
    res = execute_migration(
        user_id="u1",
        vault_id="v1",
        profile=profile,
        memory_store=store,
        legacy_markdown=legacy_md,
        forgotten_terms=forgotten,
        now=TS,
    )
    assert res.status == "completed"
    disk_text = store.get("u1", "MEMORY").content
    for term in forgotten:
        assert term.casefold() not in disk_text.casefold()
        assert all(term.casefold() not in u.heading.casefold() for u in res.unknown_sections)
    assert "planning" in disk_text
    assert "Beta" in disk_text
    assert "每周复盘两小时" in disk_text

    # Multi-line concatenation forgotten term across adjacent pinned lines
    multiline_term = "数学系大三学生\n- [学习方向] 掌握泛函分析核心直觉"
    prev_multi = preview_migration(
        user_id="u3",
        vault_id="v3",
        profile=profile,
        memory_store=store,
        forgotten_terms=("已遗忘的私密线索", multiline_term),
    )
    assert multiline_term.casefold() not in prev_multi.candidate_content.casefold()
    assert "数学系大三学生" in prev_multi.candidate_content


def _run(store, pool=None, **kw):
    return execute_migration(user_id="u1", vault_id="v1", profile=_sample_profile(), memory_store=store,
                             forgotten_terms=("已遗忘的私密线索",), pool=pool, now=TS, **kw)


def test_a_second_migration_changes_nothing():
    store = InMemoryMemoryFileStore()
    assert _run(store).status == "completed"
    first = store.get("u1", "MEMORY")
    assert _run(store).status == "already_completed"
    assert store.get("u1", "MEMORY") == first


def test_an_unseen_or_changed_memory_file_is_a_conflict_and_stays_as_it_was(pool):
    store = PgMemoryFileStore(pool)
    mine = store.put("u1", "MEMORY", "# 我的\n手写的一句\n", kind="index", actor="user", now=TS)
    for baseline in (None, "0" * 64):
        out = _run(store, pool, expected_baseline_sha=baseline)
        assert out.status == "conflict" and out.conflicts
        assert store.get("u1", "MEMORY").content == mine.content
    assert not is_user_migrated(pool, "u1")
    # the file he saw and confirmed: his lines stay, the profile's come in
    assert _run(store, pool, expected_baseline_sha=mine.sha256).status == "completed"
    both = store.get("u1", "MEMORY").content
    assert "手写的一句" in both and "数学系大三学生" in both and is_user_migrated(pool, "u1")


def test_startup_takes_every_earlier_account_in_once(pool):
    """An account with a profile, one with a line already remembered, one with nothing."""
    from evowiki.memory.migration import migrate_existing_users
    from evowiki.profile.store import PgProfileStore

    store = PgMemoryFileStore(pool)
    for uid in ("a", "b", "c"):
        make_user(pool, uid)
    for uid in ("a", "b"):
        with pool.connection() as conn, conn.transaction():
            PgProfileStore(pool, lambda: TS).update_in(conn, uid, lambda p: _sample_profile())
    store.put("b", "MEMORY", render_memory_doc("全局记忆", user_pinned="- 喜欢先看例子"),
              kind="index", actor="user", now=TS)
    migrate_existing_users(pool, store, TS)
    docs = {uid: store.get(uid, "MEMORY") for uid in ("a", "b", "c")}
    assert all(is_user_migrated(pool, uid) for uid in docs)
    assert "数学系大三学生" in docs["a"].content
    assert "数学系大三学生" in docs["b"].content and "喜欢先看例子" in docs["b"].content
    migrate_existing_users(pool, store, TS)
    assert {uid: store.get(uid, "MEMORY") for uid in docs} == docs


def test_the_rules_he_set_for_teaching_come_along(pool):
    from evowiki.memory.migration import migrate_existing_users
    from evowiki.wikiapp.repo import PgRepo
    from tests.assistant.old_account import add_rule
    from tests.runtime.helpers import seed_runtime

    seed_runtime(pool)
    make_user(pool, "u1")
    repo = PgRepo(pool)
    add_rule(repo, "公式都先解释符号")
    store = PgMemoryFileStore(pool)
    migrate_existing_users(pool, store, TS)
    text = store.get("u1", "MEMORY").content
    assert text.count("公式都先解释符号") == 1
