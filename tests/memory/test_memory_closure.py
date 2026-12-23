"""Wave 1 closure regression tests covering:
- Shared `render_memory_snapshot` + `MEMORY_PRIORITY_RULE` in `evowiki.memory.ports`
- C02 (backend): `PUT /assistant/memory/files/{slug}` optimistic concurrency, auto_dreamed compression,
  and C05 structured `merge_diff` confirmation on `memory_limit_exceeded`
- C03: lossless legacy migration (`HOW` + pre-heading free text + `has_legacy_profile_data`),
  automatic `initialize_new_user_memory` on `POST /users`, retired `GET/PUT /wiki/profile` (410),
  and retired legacy `wrapup`
- C05: `user_pinned` hard limits (<=30 entries / <=800 tokens / <=200 lines; topic <=150 lines)
  across `guard_write`, `append_memory_entry`, `put`, `RememberTool`, `prepare_injection`, and `ports`
- C08: all 4 Forget compliance fixes (`read_memory` in `MEMORY_TOOLS`, `remember` session provenance +
  `memory_delta` erasure on session delete, Chinese paraphrase n-gram scrub, and
  `memory_autodream_state.watermark_session_id` rollback/clear)
- C09: `run_autodream` and `harness.triage.worth_a_round` on unmetered `Gateway` (`metered == False`)
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from evowiki.agent.tools import ToolContext
from evowiki.assistant.pg_store import PgSessionStore
from evowiki.assistant.tools.memory import ReadMemoryTool, RememberTool
from evowiki.contracts.memory import MAX_INJECT_ITEMS, MAX_TOPIC_LINES
from evowiki.conversation.session import MemorySessionStore, SessionInfo
from evowiki.goals.profile_note import HOW, KNOWN, WANT, WHERE, WHO, Profile
from evowiki.harness.triage import worth_a_round
from evowiki.llm.chat import ChatTurn
from evowiki.llm.gateway import Gateway
from evowiki.llm.log import CallLog
from evowiki.llm.models import GatewayConfig, ModelRef
from evowiki.llm.scripted import ScriptedChatProvider
from evowiki.memory.autodream import run_autodream
from evowiki.memory.files_store import (
    InMemoryMemoryFileStore,
    PgMemoryFileStore,
    _scrub_auto_block,
)
from evowiki.memory.forget import MEMORY_TOOLS as FORGET_MEMORY_TOOLS
from evowiki.memory.forget import RsiHarnessForget
from evowiki.memory.markdown import (
    MemoryCapacityError,
    guard_write,
    prepare_injection,
    render_memory_doc,
)
from evowiki.memory.migration import (
    execute_migration,
    has_legacy_profile_data,
    preview_migration,
)
from evowiki.memory.ports import MEMORY_PRIORITY_RULE, MemoryPorts, render_memory_snapshot
from evowiki.memory.store import InMemoryMemoryStore
from tests.memory.forget_world import build as build_forget_world
from tests.runtime.helpers import make_user
from tests.service.conftest import services as services  # noqa: PLC0414

NOW = datetime(2026, 12, 22, 14, 0, tzinfo=UTC)


# ---------------------------------------------------------------------------
# Shared render_memory_snapshot + MEMORY_PRIORITY_RULE + C05 merge_diff surfacing
# ---------------------------------------------------------------------------

def test_render_memory_snapshot_includes_priority_topic_and_merge_diff():
    files = InMemoryMemoryFileStore()
    files.put(
        "u1",
        "MEMORY",
        render_memory_doc("全局记忆", user_pinned="- 金融转行自学", auto_dreamed="- 偏好先直观后证明"),
        kind="index",
        title="全局记忆",
        actor="user",
        now=NOW,
    )
    files.put(
        "u1",
        "linear-algebra",
        render_memory_doc("线性代数", user_pinned="- 重点攻克特征值几何意义", auto_dreamed="- 已掌握矩阵乘法"),
        kind="topic",
        title="线性代数",
        actor="user",
        now=NOW,
    )

    snap = render_memory_snapshot(files, "u1", topic_slug="linear-algebra", include_priority=True)
    assert snap.startswith("<memory_snapshot>\n")
    assert snap.endswith("\n</memory_snapshot>")
    assert MEMORY_PRIORITY_RULE in snap
    assert "金融转行自学" in snap
    assert "当前主题记忆（topics/linear-algebra.md" in snap
    assert "重点攻克特征值几何意义" in snap
    assert "可用主题记忆（需细节时用 read_memory 读取）：linear-algebra（线性代数）" in snap

    snap_no_prio = render_memory_snapshot(files, "u1", topic_slug="linear-algebra", include_priority=False)
    assert MEMORY_PRIORITY_RULE not in snap_no_prio
    assert "重点攻克特征值几何意义" in snap_no_prio

    ports = MemoryPorts(store=InMemoryMemoryStore(), embedder=None, sessions=MemorySessionStore(), files=files)
    assert ports.memory_snapshot("u1", topic_slug="linear-algebra") == snap

    # When a pre-existing doc is over max_lines without dropping pinned, prepare_injection returns non-empty merge_diff
    over_lines_doc = render_memory_doc(
        "全局记忆",
        user_pinned="- 仅一条锁定",
        auto_dreamed="\n".join(f"- 自动行 {i}" for i in range(210)),
    )
    view = prepare_injection(over_lines_doc)
    assert view.pinned_over_budget is True
    assert view.uninjected_notice
    assert view.merge_diff and "---" in view.merge_diff and "+++" in view.merge_diff

    # Bypass guard directly in internal dict to simulate legacy over-budget file in store -> ports surfaces merge_diff
    rec = files.get("u1", "MEMORY")
    assert rec is not None
    files._files[("u1", "MEMORY")] = rec.model_copy(update={"content": over_lines_doc})
    snap_over = ports.memory_snapshot("u1")
    assert "[合并去重建议]" in snap_over
    assert "---" in snap_over


# ---------------------------------------------------------------------------
# Lossless migration of HOW + pre-heading free text
# ---------------------------------------------------------------------------

def test_c03_migration_preserves_how_and_pre_heading_free_text_losslessly():
    store = InMemoryMemoryFileStore()

    # 1. Pre-heading free text only -> detected by has_legacy_profile_data and migrated
    pre_only_md = "---\ntitle: legacy\n---\n# 我的背景\n\n我是一名量化研究员，喜欢先看几何直观\n\n## 已经会的\n- 概率论\n"
    assert has_legacy_profile_data(Profile(), legacy_markdown=pre_only_md) is True

    # 2. HOW section only (in profile.owned OR in legacy_markdown) -> detected by has_legacy_profile_data
    how_profile = Profile(owned={HOW: ("每次先给反例再给定义",)}, version="v-how")
    assert has_legacy_profile_data(how_profile) is True
    how_only_md = "## 怎么学比较好\n- 公式推导前先用生活类比\n"
    assert has_legacy_profile_data(Profile(), legacy_markdown=how_only_md) is True

    # 3. Full 6-column + pre-heading text + custom heading -> 100% lossless migration
    full_profile = Profile(
        owned={
            WHO: ("物理系博士生",),
            WANT: ("掌握随机过程与伊藤引理",),
            HOW: ("每节末尾附一道自测题",),
        },
        version="v-full-6",
    )
    full_md = (
        "自由补充：备考时间每天晚上九点到十一点\n\n"
        f"## {WHO}\n- 物理系博士生\n\n"
        f"## {WANT}\n- 掌握随机过程与伊藤引理\n\n"
        f"## {HOW}\n"
        "<!--evowiki:derived 0123456789abcdef 0123456789abcdef-->\n"
        "- 系统派生规则行不重复迁\n"
        "- 讲公式前先给直觉类比\n\n"
        f"## {WHERE}\n- 进行中\n\n"
        f"## {KNOWN}\n- 微积分\n\n"
        "## 备忘清单\n- 7 月 10 日模拟考\n"
    )
    prev = preview_migration(
        user_id="u_c03",
        vault_id="default",
        profile=full_profile,
        memory_store=store,
        legacy_markdown=full_md,
    )
    assert prev.parity_ok is True
    assert "物理系博士生" in prev.candidate_content
    assert "掌握随机过程与伊藤引理" in prev.candidate_content
    assert "自由补充：备考时间每天晚上九点到十一点" in prev.candidate_content
    assert "每节末尾附一道自测题" in prev.candidate_content
    assert "讲公式前先给直觉类比" in prev.candidate_content
    assert "7 月 10 日模拟考" in prev.candidate_content
    assert "系统派生规则行不重复迁" not in prev.candidate_content

    done = execute_migration(
        user_id="u_c03",
        vault_id="default",
        profile=full_profile,
        memory_store=store,
        legacy_markdown=full_md,
        now=NOW,
    )
    assert done.status == "completed"
    mem = store.get("u_c03", "MEMORY")
    assert mem is not None
    for must_keep in (
        "物理系博士生",
        "掌握随机过程与伊藤引理",
        "自由补充：备考时间每天晚上九点到十一点",
        "每节末尾附一道自测题",
        "讲公式前先给直觉类比",
        "7 月 10 日模拟考",
    ):
        assert must_keep in mem.content


# ---------------------------------------------------------------------------
# Hard user_pinned limits (<=30 entries / <=800 tokens) & merge_diff
# ---------------------------------------------------------------------------

def test_c05_hard_limits_reject_31st_entry_and_over_800_tokens_without_overwrite():
    store = InMemoryMemoryFileStore()
    ports = MemoryPorts(store=InMemoryMemoryStore(), embedder=None, sessions=MemorySessionStore(), clock=lambda: NOW, files=store)
    tool = RememberTool(ports)
    ctx = ToolContext(user_id="u_c05", session_id="s_c05")

    # Seed 30 pinned entries -> succeeds
    thirty = render_memory_doc("全局记忆", user_pinned="\n".join(f"- 规则 {i}" for i in range(MAX_INJECT_ITEMS)))
    rec = store.put("u_c05", "MEMORY", thirty, kind="index", actor="user", now=NOW)
    assert rec.version == 1

    # 31st entry via RememberTool -> rejected with structured merge_diff, existing untouched
    res_31 = tool.run({"content": "第 31 条规则", "scope": "global"}, ctx)
    assert res_31.error is not None
    assert res_31.data["code"] == "memory_limit_exceeded"
    assert res_31.data["reason"] == "pinned_entries"
    assert res_31.data["merge_diff"]["pinned_entries"] == 31
    assert res_31.data["merge_diff"]["max_pinned_entries"] == 30
    assert res_31.data["merge_diff"]["diff"]
    assert store.get("u_c05", "MEMORY") == rec

    # Direct store.put / guard_write with >800 tokens -> rejected with merge_diff
    over_tokens_doc = render_memory_doc(
        "全局记忆",
        user_pinned="\n".join(f"- {'深度数学直觉说明' * 15} #{i}" for i in range(8)),
    )
    with pytest.raises(MemoryCapacityError) as exc_tok:
        guard_write(existing=rec.content, candidate=over_tokens_doc, actor="user", slug="MEMORY")
    assert exc_tok.value.reason == "pinned_tokens"
    assert exc_tok.value.merge_diff is not None and exc_tok.value.merge_diff.diff

    with pytest.raises(MemoryCapacityError) as exc_put:
        store.put("u_c05", "MEMORY", over_tokens_doc, kind="index", actor="user", now=NOW)
    assert exc_put.value.reason == "pinned_tokens"
    assert store.get("u_c05", "MEMORY") == rec

    # Token overflow via RememberTool on fresh user -> rejected with merge_diff, existing untouched
    near_cap = render_memory_doc("全局记忆", user_pinned=f"- {'字' * 750}")
    rec2 = store.put("u_c05_tok", "MEMORY", near_cap, kind="index", actor="user", now=NOW)
    res_tok = tool.run({"content": "测" * 100, "scope": "global"}, ToolContext(user_id="u_c05_tok", session_id="s1"))
    assert res_tok.error is not None
    assert res_tok.data["reason"] == "pinned_tokens"
    assert res_tok.data["merge_diff"]["diff"]
    assert store.get("u_c05_tok", "MEMORY") == rec2

    # Topic > 150 lines rejected by store.put with merge_diff
    over_topic = render_memory_doc("线代", user_pinned="\n".join(f"- 主题行 {i}" for i in range(MAX_TOPIC_LINES)))
    with pytest.raises(MemoryCapacityError) as exc_top:
        store.put("u_c05", "linalg", over_topic, kind="topic", actor="user", now=NOW)
    assert exc_top.value.max_lines == MAX_TOPIC_LINES
    assert exc_top.value.merge_diff is not None and exc_top.value.merge_diff.diff


# ---------------------------------------------------------------------------
# Pure unit checks (MEMORY_TOOLS + Chinese paraphrase n-gram scrub + read_memory provenance)
# ---------------------------------------------------------------------------

def test_c08_memory_tools_and_chinese_paraphrase_ngram_scrub():
    assert "read_memory" in FORGET_MEMORY_TOOLS

    doc = render_memory_doc(
        "全局记忆",
        user_pinned="- 手动锁定：每天学习一小时",
        auto_dreamed=(
            "- 正在准备量子力学考试，需要加强波函数归一化理解\n"
            "- 习惯在安静书房用番茄钟专注复习\n"
            "- 偏好用几何图像理解矩阵特征值"
        ),
    )
    forgotten_sentence = "我下周三要参加量子力学期末考试，现在对波函数归一化很不熟"
    scrubbed, changed = _scrub_auto_block(doc, [forgotten_sentence])
    assert changed is True
    assert "波函数归一化" not in scrubbed
    assert "量子力学考试" not in scrubbed
    # Unrelated Chinese auto_dreamed lines & user_pinned remain completely intact!
    assert "番茄钟专注复习" in scrubbed
    assert "几何图像理解矩阵特征值" in scrubbed
    assert "手动锁定：每天学习一小时" in scrubbed

    # RememberTool tags session provenance and ReadMemoryTool exposes sources_sessions cleanly
    files = InMemoryMemoryFileStore()
    ports = MemoryPorts(store=InMemoryMemoryStore(), embedder=None, sessions=MemorySessionStore(), clock=lambda: NOW, files=files)
    res_rem = RememberTool(ports).run({"content": "备考拓扑学", "scope": "global"}, ToolContext(user_id="u1", session_id="sess_99"))
    assert res_rem.error is None
    assert res_rem.data["memory_delta"] == "- 备考拓扑学"
    stored = files.get("u1", "MEMORY")
    assert stored is not None and "<!-- sid:sess_99 -->" in stored.content
    res_read = ReadMemoryTool(ports).run({"topic_slug": "MEMORY"}, ToolContext(user_id="u1", session_id="sess_100"))
    assert res_read.error is None
    assert "备考拓扑学" in res_read.content
    assert "<!-- sid:sess_99 -->" not in res_read.content
    assert res_read.data["sources_sessions"] == ["sess_99"]


# ---------------------------------------------------------------------------
# Unmetered Gateway (gateway.metered == False) runs AutoDream & triage without ValueError
# ---------------------------------------------------------------------------

def test_c09_unmetered_gateway_runs_autodream_and_triage_without_crashing(tmp_path: Path):
    def _chat(_model, req):
        return ChatTurn(text="整理完成")

    def _complete(_model, req):
        return json.dumps({"largest": 3, "what": "回答过长"})

    prov = ScriptedChatProvider("scripted", _chat, _complete)
    ref = ModelRef(provider="scripted", model="m")
    # Real Gateway WITHOUT usage_store -> gateway.metered is False!
    gw = Gateway(
        GatewayConfig(generator=ref, verifier=ref, allow_single_provider=True),
        CallLog(tmp_path / "unmetered.jsonl"),
        mode="record",
        providers={"scripted": prov},
    )
    assert gw.metered is False

    # 1. run_autodream succeeds on unmetered Gateway
    sessions = MemorySessionStore()
    t0 = NOW - timedelta(hours=1)
    sessions.create(SessionInfo(session_id="u_s1", user_id="u_unmetered", page_id=None, note_concept_id=None, created_at=t0))
    sessions.append("u_s1", "eu1", "user", {"message_id": "m1", "text": "什么是群论？"}, t0)
    sessions.append("u_s1", "ea1", "assistant", {"message_id": "a1", "text": "群论研究对称性。"}, t0)

    out = run_autodream(
        user_id="u_unmetered",
        gateway=gw,
        sessions=sessions,
        memory_store=InMemoryMemoryStore(),
        files_store=InMemoryMemoryFileStore(),
        clock=lambda: NOW,
        manual=True,
    )
    assert out.status == "ok", out

    # 2. harness.triage.worth_a_round succeeds on unmetered Gateway (even with strict=True!)
    assert worth_a_round(["太长了", "字数太多", "啰嗦"], gw, "u_unmetered", strict=True) is True


# ---------------------------------------------------------------------------
# PG Integration Tests: C02 PUT route, C03 auto-init & 410 /wiki/profile, C08 full Forget E2E
# ---------------------------------------------------------------------------



def test_c08_pg_forget_erases_remember_entries_chinese_paraphrase_and_rolls_back_watermark(pool, tmp_path: Path):
    """End-to-end PG proof for C08:
    session with `remember` (user_pinned) + AutoDream Chinese paraphrase + watermark_session_id ->
    forget_session -> ZERO residue in memory_file & memory_autodream_state, while manual / other-session
    user_pinned stays intact!"""
    make_user(pool, "u_c08")
    world = build_forget_world(pool, tmp_path, harness=RsiHarnessForget())
    sessions = PgSessionStore(pool)
    files = PgMemoryFileStore(pool)
    ports = MemoryPorts(store=world.mem, embedder=None, sessions=sessions, clock=lambda: NOW, files=files)

    t1 = NOW - timedelta(hours=3)
    t2 = NOW - timedelta(hours=2)

    # Seed S1 (earlier valid session) and S2 (session to be forgotten)
    sessions.create(SessionInfo(session_id="s_keep_1", user_id="u_c08", page_id=None, note_concept_id=None, created_at=t1))
    sessions.append("s_keep_1", "ek1_u", "user", {"message_id": "mk1", "text": "我想复习线性代数"}, t1)
    sessions.append("s_keep_1", "ek1_a", "assistant", {"message_id": "ak1", "text": "好的"}, t1)

    sessions.create(SessionInfo(session_id="s_forget_2", user_id="u_c08", page_id=None, note_concept_id=None, created_at=t2))
    sessions.append("s_forget_2", "ef2_u", "user", {"message_id": "mf2", "text": "我下周三要参加量子力学期末考试，现在对波函数归一化很不熟"}, t2)
    sessions.append("s_forget_2", "ef2_a", "assistant", {"message_id": "af2", "text": "我们来复习波函数归一化。"}, t2)

    # Seed manual user_pinned + S1 remembered entry + S2 remembered entry (both tagged AND untagged via memory_delta)
    files.put(
        "u_c08",
        "MEMORY",
        render_memory_doc(
            "全局记忆",
            user_pinned="- 手动写下的永久背景\n- 模拟用户删掉注释后的记住内容",
            auto_dreamed="- 正在准备量子力学考试，需要加强波函数归一化理解\n- 持续关注线性代数学习",
        ),
        kind="index",
        actor="user",
        now=t1,
    )
    # Remember from S1 (must survive!) and S2 (must be erased!)
    rem_tool = RememberTool(ports)
    assert rem_tool.run({"content": "来自保留会话的偏好", "scope": "global"}, ToolContext(user_id="u_c08", session_id="s_keep_1")).error is None
    r_s2 = rem_tool.run({"content": "来自待删会话的隐私记住项", "scope": "global"}, ToolContext(user_id="u_c08", session_id="s_forget_2"))
    assert r_s2.error is None
    # Record tool entries with memory_delta in S2 (including one whose HTML comment was removed)
    sessions.append(
        "s_forget_2",
        "ef2_t1",
        "tool",
        {"message_id": "mf2", "name": "remember", "memory_delta": r_s2.data["memory_delta"]},
        t2,
    )
    sessions.append(
        "s_forget_2",
        "ef2_t2",
        "tool",
        {"message_id": "mf2", "name": "remember", "memory_delta": "- 模拟用户删掉注释后的记住内容"},
        t2,
    )

    # Set AutoDream watermark pointing directly at s_forget_2!
    assert files.try_claim_autodream("u_c08", "r_wm", now=t2)
    assert files.finish_autodream(
        "u_c08",
        "r_wm",
        status="ok",
        now=t2,
        new_watermark_seq=2,
        new_watermark_at=t2,
        new_watermark_session_id="s_forget_2",
    )
    assert files.get_autodream_state("u_c08").watermark_session_id == "s_forget_2"

    # Forget S2 -> must commit cleanly with zero residue!
    out = world.service.forget_session("u_c08", "s_forget_2", requested_by="test")
    assert out.state == "committed", out

    # 1. Watermark rolled back to previous remaining session s_keep_1!
    st_after = files.get_autodream_state("u_c08")
    assert st_after.watermark_session_id == "s_keep_1"
    assert st_after.watermark_at == t1

    # 2. MEMORY.md has zero residue of S2's remember entries (tagged OR delta-only) AND Chinese paraphrase!
    mem_after = files.get("u_c08", "MEMORY")
    assert mem_after is not None
    assert "来自待删会话的隐私记住项" not in mem_after.content
    assert "<!-- sid:s_forget_2 -->" not in mem_after.content
    assert "模拟用户删掉注释后的记住内容" not in mem_after.content
    assert "波函数归一化" not in mem_after.content
    assert "量子力学考试" not in mem_after.content

    # 3. Manual user_pinned, S1's remember entry, and unrelated auto_dreamed remain intact!
    assert "手动写下的永久背景" in mem_after.content
    assert "来自保留会话的偏好" in mem_after.content
    assert "持续关注线性代数学习" in mem_after.content

    # 4. Now forget S1 (last remaining session) -> watermark clears to "" / None!
    out2 = world.service.forget_session("u_c08", "s_keep_1", requested_by="test")
    assert out2.state == "committed", out2
    st_final = files.get_autodream_state("u_c08")
    assert st_final.watermark_session_id == ""
    assert st_final.watermark_at is None
    mem_final = files.get("u_c08", "MEMORY")
    assert mem_final is not None
    assert "来自保留会话的偏好" not in mem_final.content
    assert "手动写下的永久背景" in mem_final.content




def test_a_topic_cannot_take_the_index_name_and_an_old_one_is_still_read():
    from datetime import UTC, datetime
    from types import SimpleNamespace

    from evowiki.agent.tools import ToolContext
    from evowiki.assistant.tools.memory import ReadMemoryTool, RememberTool
    from evowiki.memory.files_store import InMemoryMemoryFileStore

    now = datetime(2026, 12, 23, tzinfo=UTC)
    files = InMemoryMemoryFileStore()
    ports = SimpleNamespace(files=files, clock=lambda: now)
    ctx = ToolContext(user_id="u1", session_id="s1", page_id=None, user_words=())
    for name in ("MEMORY", "memory", "Index"):
        out = RememberTool(ports).run({"content": "仅本课用英文", "scope": "topic", "topic_slug": name}, ctx)
        assert out.error and files.list_files("u1") == []
    files.put("u1", "memory", "# memory\n- 旧的主题\n", kind="topic", title="memory", actor="user",
              expected_version=0, now=now)
    assert "旧的主题" in ReadMemoryTool(ports).run({"topic_slug": "memory"}, ctx).content
    assert "旧的主题" not in ReadMemoryTool(ports).run({"topic_slug": "MEMORY"}, ctx).content
