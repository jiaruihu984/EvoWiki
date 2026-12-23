"""G5.A tests: canonical Markdown memory grammar, code-level `user_pinned` protection,
budget caps & non-destructive merge diff, crash-safe atomic Vault file IO, migration 0131
`PgMemoryFileStore`, optimistic concurrency, AutoDream single-flight, and forget generation."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from evowiki.assistant.pg_store import PgSessionStore
from evowiki.contracts.memory import (
    MAX_INJECT_ITEMS,
    MAX_INJECT_TOKENS,
    MAX_MEMORY_LINES,
    MAX_TOPIC_LINES,
    PinnedRegionProtectedError,
    PreparedCompact,
)
from evowiki.conversation.session import SessionInfo
from evowiki.memory.files_store import (
    InMemoryMemoryFileStore,
    PgMemoryFileStore,
    bump_forget_generation_in,
    scrub_auto_dreamed_in,
)
from evowiki.memory.markdown import (
    AUTO_END,
    AUTO_START,
    PINNED_START,
    MemoryCapacityError,
    append_memory_entry,
    apply_autodream_patch,
    entry_present_in_doc,
    format_memory_entry,
    guard_write,
    normalize_slug,
    parse_memory_doc,
    prepare_injection,
    render_memory_doc,
)
from evowiki.store.db import StateConflict

NOW = datetime(2026, 12, 21, 14, 0, tzinfo=UTC)


# ---------------------------------------------------------------------------
# 1. Pure unit tests: Markdown grammar, user_pinned protection, budgets, atomic IO
# ---------------------------------------------------------------------------

def test_render_parse_preserves_zh_en_latex_verbatim():
    pinned = "- 我正在备考数学分析，偏好先直观再证明\n- 核心公式：$\\int_0^1 x^2\\,dx = \\frac{1}{3}$ and $E = mc^2$"
    auto = "- 最近学习主题：概率论基础"
    doc = render_memory_doc("全局记忆", user_pinned=pinned, auto_dreamed=auto)
    parsed = parse_memory_doc(doc)
    assert not parsed.malformed
    assert parsed.has_pinned_markers and parsed.has_auto_markers
    assert pinned in parsed.pinned_blocks[0]
    assert auto in parsed.auto_blocks[0]


def test_autodream_cannot_modify_reorder_or_truncate_user_pinned():
    original = render_memory_doc(
        "全局记忆",
        user_pinned="- 第一条锁定规则\n- 第二条锁定规则",
        auto_dreamed="- 旧自动摘要",
    )
    # 1. Changing user_pinned text -> rejected
    tampered = original.replace("第一条锁定规则", "改写后的规则")
    with pytest.raises(PinnedRegionProtectedError):
        guard_write(existing=original, candidate=tampered, actor="autodream")

    # 2. Reordering user_pinned lines -> rejected
    reordered = render_memory_doc(
        "全局记忆",
        user_pinned="- 第二条锁定规则\n- 第一条锁定规则",
        auto_dreamed="- 新自动摘要",
    )
    with pytest.raises(PinnedRegionProtectedError):
        guard_write(existing=original, candidate=reordered, actor="autodream")

    # 3. Dropping user_pinned markers -> rejected
    dropped = f"# 全局记忆\n\n{AUTO_START}\n- 新自动摘要\n{AUTO_END}\n"
    with pytest.raises(PinnedRegionProtectedError):
        guard_write(existing=original, candidate=dropped, actor="autodream")

    # 4. Safe patch updates ONLY auto_dreamed and keeps user_pinned byte-for-byte identical
    patched = apply_autodream_patch(original, title="全局记忆", new_auto_dreamed="- 新自动摘要\n- 第二条")
    assert parse_memory_doc(patched).pinned_blocks == parse_memory_doc(original).pinned_blocks
    assert "新自动摘要" in patched
    assert "旧自动摘要" not in patched


def test_autodream_fails_closed_when_user_deleted_markers_or_markers_malformed():
    raw_user_doc = "# 全局记忆\n\n我手动删掉了注释标记，但这段手写内容绝不能被覆盖。\n"
    # Direct overwrite of raw text fails closed
    with pytest.raises(PinnedRegionProtectedError):
        guard_write(existing=raw_user_doc, candidate="# 全局记忆\n\n覆盖掉了\n", actor="autodream")

    # apply_autodream_patch preserves raw user text verbatim and appends auto_dreamed block
    patched = apply_autodream_patch(raw_user_doc, title="全局记忆", new_auto_dreamed="- 整理结果")
    assert "我手动删掉了注释标记，但这段手写内容绝不能被覆盖。" in patched
    assert "整理结果" in patched

    # Malformed marker in existing doc fails closed
    malformed = f"# 坏文档\n{PINNED_START}\n未闭合"
    with pytest.raises(PinnedRegionProtectedError):
        apply_autodream_patch(malformed, title="坏文档", new_auto_dreamed="- x")


def test_line_and_injection_caps_never_truncate_user_pinned_and_produce_merge_diff():
    # 40 user-pinned items (exceeds MAX_INJECT_ITEMS = 30)
    pinned_lines = "\n".join(f"- 用户锁定条目 #{i}：保留原文不可截断" for i in range(40))
    doc = render_memory_doc("全局记忆", user_pinned=pinned_lines, auto_dreamed="- 自动摘要")

    # AutoDream patch trims ONLY auto_dreamed if over MAX_MEMORY_LINES, never user_pinned
    many_auto = "\n".join(f"- 自动行 {i}" for i in range(250))
    patched = apply_autodream_patch(doc, title="全局记忆", new_auto_dreamed=many_auto, max_lines=MAX_MEMORY_LINES)
    assert len(patched.splitlines()) <= MAX_MEMORY_LINES
    for i in range(40):
        assert f"用户锁定条目 #{i}" in patched

    # Injection view respects <= 30 items and <= 800 tokens without altering source doc
    view = prepare_injection(doc, max_items=MAX_INJECT_ITEMS, max_tokens=MAX_INJECT_TOKENS)
    assert view.item_count <= MAX_INJECT_ITEMS
    assert view.token_estimate <= MAX_INJECT_TOKENS
    assert view.pinned_over_budget is True
    assert "原文件未做任何截断" in view.uninjected_notice
    assert "--- user_pinned(原文)" in view.merge_diff
    assert "+++ user_pinned(建议合并)" in view.merge_diff




def test_in_memory_store_enforces_autodream_delete_protection_and_slugs():
    store = InMemoryMemoryFileStore()
    assert normalize_slug("MEMORY") == "MEMORY"
    assert normalize_slug("Linear Algebra!") == "linear-algebra"
    with pytest.raises(ValueError):
        normalize_slug("   !!!   ")

    # MEMORY.md cannot be deleted by autodream
    store.put("u1", "MEMORY", render_memory_doc("全局", auto_dreamed="- a"), kind="index", actor="user", now=NOW)
    with pytest.raises(PinnedRegionProtectedError):
        store.delete("u1", "MEMORY", actor="autodream")

    # Topic with user_pinned cannot be deleted by autodream
    store.put("u1", "linalg", render_memory_doc("线代", user_pinned="- 重要"), kind="topic", actor="user", now=NOW)
    with pytest.raises(PinnedRegionProtectedError):
        store.delete("u1", "linalg", actor="autodream")

    # Topic with only auto_dreamed can be deleted by autodream
    store.put("u1", "temp-note", render_memory_doc("临时", auto_dreamed="- 临时"), kind="topic", actor="autodream", now=NOW)
    assert store.delete("u1", "temp-note", actor="autodream") is True


def test_apply_autodream_patch_exact_line_budget_no_off_by_one():
    full = apply_autodream_patch(
        None,
        title="全局记忆",
        new_auto_dreamed="\n".join(f"- old{i}" for i in range(250)),
        max_lines=MAX_MEMORY_LINES,
    )
    assert len(full.splitlines()) == MAX_MEMORY_LINES
    assert "- old192" in full
    assert "- old193" not in full

    # Re-patching an already-full 200-line doc with 193 auto lines must keep all 193 lines
    same_193 = "\n".join(f"- old{i}" for i in range(193))
    repatched = apply_autodream_patch(full, title="全局记忆", new_auto_dreamed=same_193, max_lines=MAX_MEMORY_LINES)
    assert len(repatched.splitlines()) == MAX_MEMORY_LINES
    assert "- old192" in repatched


def test_append_memory_entry_capacity_duplicates_promotion_and_pin_protection():
    # 1. Full global MEMORY (200 lines of auto_dreamed):
    # - pin=False refuses adding another auto line without silently dropping existing auto lines
    # - pin=True compresses auto_dreamed first so user_pinned fits cleanly within 200 lines!
    full_auto = apply_autodream_patch(
        None,
        title="全局记忆",
        new_auto_dreamed="\n".join(f"- auto{i}" for i in range(250)),
        max_lines=MAX_MEMORY_LINES,
    )
    assert len(full_auto.splitlines()) == MAX_MEMORY_LINES
    with pytest.raises(MemoryCapacityError) as exc_auto:
        append_memory_entry(full_auto, slug="MEMORY", title="全局记忆", entry="- brand-new", pin=False)
    assert exc_auto.value.max_lines == MAX_MEMORY_LINES
    assert exc_auto.value.merge_diff is not None and exc_auto.value.merge_diff.diff

    pinned_compressed = append_memory_entry(full_auto, slug="MEMORY", title="全局记忆", entry="- brand-new", pin=True)
    assert pinned_compressed.changed is True
    assert len(pinned_compressed.content.splitlines()) <= MAX_MEMORY_LINES
    assert entry_present_in_doc(pinned_compressed.content, "- brand-new", require_pinned=True)

    # Duplicate in auto_dreamed succeeds cleanly without failing capacity
    dup_auto = append_memory_entry(full_auto, slug="MEMORY", title="全局记忆", entry="- auto0", pin=False)
    assert dup_auto.already_present is True
    assert dup_auto.changed is False
    assert dup_auto.content == full_auto

    # Promoting an existing auto_dreamed line to user_pinned fits at 200/200 lines without dropping any item
    promoted = append_memory_entry(full_auto, slug="MEMORY", title="全局记忆", entry="- auto0", pin=True)
    assert promoted.changed is True
    assert len(promoted.content.splitlines()) == MAX_MEMORY_LINES
    assert entry_present_in_doc(promoted.content, "- auto0", require_pinned=True)
    assert "- auto192" in promoted.content

    # 2. Full topic file (150 lines of auto_dreamed):
    # - pin=False refuses new auto entry; pin=True compresses auto_dreamed to fit!
    full_topic = apply_autodream_patch(
        None,
        title="线性代数",
        new_auto_dreamed="\n".join(f"- topic{i}" for i in range(200)),
        max_lines=MAX_TOPIC_LINES,
    )
    assert len(full_topic.splitlines()) == MAX_TOPIC_LINES
    with pytest.raises(MemoryCapacityError) as exc_topic:
        append_memory_entry(full_topic, slug="linear-algebra", title="线性代数", entry="- extra", pin=False)
    assert exc_topic.value.max_lines == MAX_TOPIC_LINES
    topic_pin = append_memory_entry(full_topic, slug="linear-algebra", title="线性代数", entry="- extra", pin=True)
    assert topic_pin.changed is True and len(topic_pin.content.splitlines()) <= MAX_TOPIC_LINES
    assert entry_present_in_doc(topic_pin.content, "- extra", require_pinned=True)

    # 3. Full topic file (150 lines of user_pinned, no auto room): refuses both pin=False and pin=True with merge_diff
    full_topic_pinned = render_memory_doc("线性代数", user_pinned="\n".join(f"- tp{i}" for i in range(143)))
    assert len(full_topic_pinned.splitlines()) == MAX_TOPIC_LINES
    with pytest.raises(MemoryCapacityError) as exc_tp:
        append_memory_entry(full_topic_pinned, slug="linear-algebra", title="线性代数", entry="- extra", pin=True)
    assert exc_tp.value.merge_diff is not None and exc_tp.value.merge_diff.diff

    # 4. Global MEMORY at 30 user_pinned entries: 31st pin raises MemoryCapacityError with merge_diff!
    maxed_pinned = render_memory_doc("全局记忆", user_pinned="\n".join(f"- pin{i}" for i in range(MAX_INJECT_ITEMS)))
    with pytest.raises(MemoryCapacityError) as exc_31:
        append_memory_entry(maxed_pinned, slug="MEMORY", title="全局记忆", entry="- pin_31", pin=True)
    assert exc_31.value.reason == "pinned_entries"
    assert exc_31.value.merge_diff is not None and exc_31.value.merge_diff.diff
    # Duplicate against user_pinned succeeds even at cap
    dup_pin = append_memory_entry(maxed_pinned, slug="MEMORY", title="全局记忆", entry="- pin0", pin=False)
    assert dup_pin.already_present is True
    assert dup_pin.changed is False

    # 5. Malformed markers & marker injection fail closed
    malformed = f"# 坏文档\n{PINNED_START}\n未闭合"
    with pytest.raises(PinnedRegionProtectedError):
        append_memory_entry(malformed, slug="MEMORY", title="坏文档", entry="- x", pin=True)
    with pytest.raises(ValueError):
        format_memory_entry(f"bad {PINNED_START} marker")


# ---------------------------------------------------------------------------
# 2. Isolated PostgreSQL tests for migration 0131 & PgMemoryFileStore
# ---------------------------------------------------------------------------

def test_pg_memory_file_store_crud_concurrency_forget_gen_and_autodream_claim(pool):
    store = PgMemoryFileStore(pool)

    # 1. Create + optimistic concurrency + AutoDream pinned protection
    doc1 = render_memory_doc("全局记忆", user_pinned="- 我最喜欢反例教学", auto_dreamed="- 曾学过密码学秘密词")
    f1 = store.put("u1", "MEMORY", doc1, kind="index", title="全局记忆", actor="user", now=NOW)
    assert f1.version == 1
    assert store.get("u1", "MEMORY") == f1
    assert store.get("u2", "MEMORY") is None  # user isolation

    with pytest.raises(StateConflict):
        store.put("u1", "MEMORY", doc1, kind="index", actor="user", expected_version=99, now=NOW)

    with pytest.raises(PinnedRegionProtectedError):
        store.put("u1", "MEMORY", doc1.replace("反例教学", "篡改"), kind="index", actor="autodream", now=NOW)

    # 2. PreparedCompact saved, then invalidated when forget_generation bumps
    from tests.runtime.helpers import make_user

    make_user(pool, "u1")
    PgSessionStore(pool).create(
        SessionInfo(session_id="ses_1", user_id="u1", page_id=None, note_concept_id=None, created_at=NOW)
    )
    pc = PreparedCompact(
        user_id="u1",
        session_id="ses_1",
        old_epoch=0,
        up_to_message_id="m4",
        session_version=8,
        forget_generation=store.forget_generation("u1"),
        payload={"summary": "old"},
        active_skills=("remember",),
        created_at=NOW,
    )
    store.save_prepared_compact(pc)
    assert store.get_prepared_compact("ses_1") == pc

    # 3. Forget scrubs ONLY auto_dreamed, leaves user_pinned untouched, bumps forget_generation & clears prepared compact
    with pool.connection() as conn, conn.transaction():
        touched = scrub_auto_dreamed_in(conn, "u1", ["密码学秘密词", "反例教学"], now=NOW)
        gen = bump_forget_generation_in(conn, "u1", now=NOW)
    assert touched == 1
    assert gen == 1
    assert store.forget_generation("u1") == 1
    assert store.get_prepared_compact("ses_1") is None
    # A late worker cannot resurrect the old generation or overwrite the new one.
    assert not store.can_prepare_compact("u1", "ses_1", 0)
    assert not store.can_prepare_compact("other", "ses_1", 0)
    assert store.can_prepare_compact("u1", "ses_1", gen)
    fresh = pc.model_copy(update={"forget_generation": gen, "payload": {"summary": "new"}})
    store.save_prepared_compact(fresh)
    store.save_prepared_compact(pc)
    assert store.get_prepared_compact("ses_1") == fresh
    after = store.get("u1", "MEMORY")
    assert after is not None
    assert "密码学秘密词" not in after.content
    assert "我最喜欢反例教学" in after.content  # user_pinned untouched!

    # 4. AutoDream single-flight claim & watermark advance
    assert store.try_claim_autodream("u1", "run_1", now=NOW) is True
    assert store.try_claim_autodream("u1", "run_2", now=NOW + timedelta(seconds=10)) is False
    store.finish_autodream("u1", "run_1", status="ok", now=NOW + timedelta(seconds=30), new_watermark_seq=42, new_watermark_at=NOW)
    st = store.get_autodream_state("u1")
    assert st.running_run_id is None
    assert st.watermark_seq == 42
    assert st.last_status == "ok"
    assert store.try_claim_autodream("u1", "run_3", now=NOW + timedelta(seconds=60)) is True
    assert MAX_TOPIC_LINES == 150
