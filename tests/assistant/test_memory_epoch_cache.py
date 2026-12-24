"""G5.C tests: `read_memory` hot tool in CORE (18 hot + 3 meta = 21), unified `remember` tool,
user isolation, priority rule injection, and epoch-stable `MEMORY.md` snapshot (system prompt
remains byte-identical across mid-epoch `remember` writes while deltas go into user context)."""

from __future__ import annotations

from datetime import UTC, datetime

from evowiki.agent.tools import ToolContext
from evowiki.assistant.carryover import CarryOver
from evowiki.assistant.compact import DEFAULT_POLICY
from evowiki.assistant.contracts import MessageIn
from evowiki.assistant.loop.context import TurnDeps, _context
from evowiki.assistant.skills import CORE, library
from evowiki.assistant.tools import build_tools
from evowiki.assistant.tools.memory import ReadMemoryTool, RememberTool
from evowiki.behavior.apply import AssistantContext
from evowiki.contracts.memory import MEMORY_PRIORITY_RULE
from evowiki.conversation.session import MemorySessionStore, SessionInfo, fold
from evowiki.goals.page_reader import InMemoryPageStore
from evowiki.llm.gateway import Gateway
from evowiki.llm.models import GatewayConfig, ModelRef
from evowiki.memory.files_store import InMemoryMemoryFileStore
from evowiki.memory.markdown import render_memory_doc
from evowiki.memory.ports import MemoryPorts
from evowiki.memory.store import InMemoryMemoryStore

NOW = datetime(2026, 12, 21, 16, 0, tzinfo=UTC)


def _ports() -> tuple[MemoryPorts, InMemoryMemoryFileStore]:
    files = InMemoryMemoryFileStore()
    ports = MemoryPorts(
        store=InMemoryMemoryStore(),
        embedder=None,
        sessions=MemorySessionStore(),
        clock=lambda: NOW,
        files=files,
    )
    return ports, files


def test_core_has_21_tools_including_read_memory_and_remember_in_skill():
    assert "read_memory" in CORE
    assert len(CORE) == 21  # 18 hot + 3 meta (load_skill, read_ref, call_tool)
    rem_skill = next(s for s in library().skills if s.key == "remember")
    assert "remember" in rem_skill.tools

    ports, _ = _ports()
    built = build_tools(pages=InMemoryPageStore({}), kview=object(), memory=ports)  # type: ignore[arg-type]
    assert "read_memory" in built
    assert "remember" in built


def test_read_memory_and_remember_enforce_user_isolation_and_pinned_protection():
    ports, files = _ports()
    files.put("u1", "MEMORY", render_memory_doc("全局记忆", user_pinned="- 我是 u1 的锁定背景"), kind="index", actor="user", now=NOW)
    files.put("u1", "linear-algebra", render_memory_doc("线性代数", user_pinned="- 喜欢几何直觉"), kind="topic", actor="user", now=NOW)
    files.put("u2", "linear-algebra", render_memory_doc("线性代数", user_pinned="- u2 私密内容"), kind="topic", actor="user", now=NOW)

    read_tool = ReadMemoryTool(ports)
    rem_tool = RememberTool(ports)
    ctx1 = ToolContext(user_id="u1", session_id="s1")

    # Reading MEMORY returns index + topic list for u1 only
    res_idx = read_tool.run({"topic_slug": "MEMORY"}, ctx1)
    assert res_idx.error is None
    assert "u1 的锁定背景" in res_idx.content
    assert "linear-algebra" in res_idx.content
    assert "u2 私密内容" not in res_idx.content

    # Reading topic returns u1's topic only
    res_topic = read_tool.run({"topic_slug": "linear-algebra"}, ctx1)
    assert res_topic.error is None
    assert "喜欢几何直觉" in res_topic.content
    assert "u2 私密内容" not in res_topic.content

    # Missing topic fails cleanly
    assert read_tool.run({"topic_slug": "nonexistent-topic"}, ctx1).error is not None

    # remember appends to user_pinned without overwriting existing pinned line and emits memory_delta
    res_rem = rem_tool.run(
        {"content": "每天晚上学 45 分钟"},
        ctx1,
    )
    assert res_rem.error is None, res_rem.content
    assert res_rem.data["memory_delta"] == "- 每天晚上学 45 分钟"
    updated = files.get("u1", "MEMORY")
    assert updated is not None
    assert "u1 的锁定背景" in updated.content
    assert "每天晚上学 45 分钟" in updated.content


def test_epoch_frozen_memory_snapshot_keeps_system_byte_stable_and_skips_live_profile_append():
    ports, files = _ports()
    files.put("u1", "MEMORY", render_memory_doc("全局记忆", user_pinned="- 原始背景"), kind="index", actor="user", now=NOW)

    class _StubData:
        def language(self, _u: str) -> str: return "zh"
        def page(self, _u: str, _p: str): return None
        def k_text(self, _u: str, _c): return ""
        def pages(self, _u: str): return ()
        def prereqs(self, _u: str, _c): return {}
        def named_nodes(self, _u: str, _t: str): return ()

    deps = TurnDeps(
        gateway=None,  # type: ignore[arg-type]
        store=MemorySessionStore(),
        data=_StubData(),  # type: ignore[arg-type]
        tools=lambda _i, _now: (),
        clock=lambda: NOW,
        new_id=lambda p: f"{p}_1",
        memory=ports,
    )
    info = SessionInfo(session_id="s1", user_id="u1", page_id=None, note_concept_id=None, created_at=NOW)
    st = fold(info, [])

    # Turn 1 freezes the epoch snapshot
    epoch_snap = ports.memory_snapshot("u1")
    actx = AssistantContext(context_budget=4000, selection_max=1000, paragraph_max=1000, top_k_pages=5)
    sys1, _h1, _asked1, _ = _context(
        deps, info, MessageIn(text="讲讲特征值"), st, CarryOver(page_summary=""), actx, DEFAULT_POLICY,
        memory_snapshot=epoch_snap,
    )
    assert MEMORY_PRIORITY_RULE in sys1
    assert "<memory_snapshot>" in sys1
    assert "原始背景" in sys1

    # Mid-epoch remember writes to store, but epoch_snap stays frozen and delta goes to user context
    RememberTool(ports).run({"content": "刚记住的偏好"}, ToolContext(user_id="u1", session_id="s1"))
    sys2, _h2, asked2, _ = _context(
        deps, info, MessageIn(text="再举个例子"), st, CarryOver(page_summary=""), actx, DEFAULT_POLICY,
        memory_snapshot=epoch_snap,
        memory_deltas=("- 刚记住的偏好",),
    )
    # System prompt is byte-identical across turns in the same epoch!
    assert sys2 == sys1
    assert "[本会话刚记住（本纪元增量）]" in asked2.context
    assert "刚记住的偏好" in asked2.context


def test_remember_refuses_when_full_without_silent_loss_or_fake_delta():
    from evowiki.contracts.memory import MAX_INJECT_ITEMS, MAX_MEMORY_LINES, MAX_TOPIC_LINES
    from evowiki.memory.markdown import apply_autodream_patch, parse_memory_doc

    ports, files = _ports()
    tool = RememberTool(ports)
    ctx = ToolContext(user_id="u1", session_id="s1")

    # 1. Full global MEMORY (200 lines of auto_dreamed):
    # a new line of his compresses auto_dreamed first to fit within 200 lines
    full_global = apply_autodream_patch(
        None,
        title="全局记忆",
        new_auto_dreamed="\n".join(f"- old{i}" for i in range(250)),
        max_lines=MAX_MEMORY_LINES,
    )
    assert len(full_global.splitlines()) == MAX_MEMORY_LINES
    files.put("u1", "MEMORY", full_global, kind="index", actor="user", now=NOW)

    # Promoting existing auto_dreamed entry to user_pinned on a full 200-line file succeeds without losing old items
    promo_res = tool.run({"content": "old0"}, ctx)
    assert promo_res.error is None, promo_res.content
    assert promo_res.data["memory_delta"] == "- old0"
    promo_doc = files.get("u1", "MEMORY")
    assert promo_doc is not None
    assert len(promo_doc.content.splitlines()) == MAX_MEMORY_LINES
    parsed_promo = parse_memory_doc(promo_doc.content)
    assert "- old0" in parsed_promo.pinned_blocks[0]
    assert "- old192" in promo_doc.content

    # Writing a new pinned item when auto_dreamed has room compresses auto_dreamed cleanly
    res_pin_compress = tool.run({"content": "NewItem817"}, ctx)
    assert res_pin_compress.error is None, res_pin_compress.content
    assert res_pin_compress.data["memory_delta"] == "- NewItem817"
    after_compress = files.get("u1", "MEMORY")
    assert after_compress is not None
    assert len(after_compress.content.splitlines()) <= MAX_MEMORY_LINES
    assert "NewItem817" in after_compress.content

    # 2. Full topic file (150 lines of user_pinned, no auto room): refused with merge_diff
    full_topic = render_memory_doc("线性代数", user_pinned="\n".join(f"- t{i}" for i in range(143)))
    assert len(full_topic.splitlines()) == MAX_TOPIC_LINES
    files.put("u1", "linear-algebra", full_topic, kind="topic", title="线性代数", actor="user", now=NOW)
    res_t = tool.run(
        {"content": "NewTopicItem", "topic_slug": "linear-algebra"},
        ctx,
    )
    assert res_t.error is not None
    assert "已满" in res_t.content
    assert "memory_delta" not in res_t.data
    assert res_t.data.get("merge_diff") is not None
    stored_t = files.get("u1", "linear-algebra")
    assert stored_t is not None
    assert stored_t.version == 1
    assert stored_t.content == full_topic

    # 3. Global MEMORY at 30 user_pinned items: 31st pinned item refuses with merge_diff and preserves user_pinned verbatim
    maxed_pinned = render_memory_doc("全局记忆", user_pinned="\n".join(f"- pin{i}" for i in range(MAX_INJECT_ITEMS)))
    files.put("u2", "MEMORY", maxed_pinned, kind="index", actor="user", now=NOW)
    ctx2 = ToolContext(user_id="u2", session_id="s2")
    res_p = tool.run({"content": "OverflowPin"}, ctx2)
    assert res_p.error is not None
    assert "memory_delta" not in res_p.data
    assert res_p.data.get("code") == "memory_limit_exceeded"
    assert res_p.data.get("reason") == "pinned_entries"
    assert res_p.data.get("merge_diff") and res_p.data["merge_diff"]["diff"]
    stored_p = files.get("u2", "MEMORY")
    assert stored_p is not None
    assert stored_p.version == 1
    assert stored_p.content == maxed_pinned

    # Duplicate against maxed user_pinned file succeeds without failing capacity
    res_dup_pin = tool.run({"content": "pin0"}, ctx2)
    assert res_dup_pin.error is None
    assert res_dup_pin.data.get("already_present") is True
    assert "memory_delta" not in res_dup_pin.data


def test_remember_merges_concurrent_pinned_update_via_expected_version_retry(pool, monkeypatch):
    from dataclasses import replace

    from evowiki.memory.files_store import PgMemoryFileStore
    from tests.runtime.helpers import make_user

    make_user(pool, "user_retry_merge")
    files = PgMemoryFileStore(pool)
    ports = replace(_ports()[0], files=files)
    orig_put = files.put
    orig_put(
        "user_retry_merge",
        "MEMORY",
        render_memory_doc("全局记忆", user_pinned="- original", auto_dreamed="- auto0"),
        kind="index",
        actor="user",
        now=NOW,
    )

    # 1. One-shot concurrent user_pinned edit during RememberTool(pin=True): retry merges both!
    injected = {"done": False}

    def interleave_once(*args, **kwargs):
        if not injected["done"]:
            injected["done"] = True
            orig_put(
                "user_retry_merge",
                "MEMORY",
                render_memory_doc("全局记忆", user_pinned="- original\n- ConcurrentPinned", auto_dreamed="- auto0"),
                kind="index",
                actor="user",
                now=NOW,
            )
        return orig_put(*args, **kwargs)

    monkeypatch.setattr(files, "put", interleave_once)
    res = RememberTool(ports).run(
        {"content": "ToolPinned"},
        ToolContext(user_id="user_retry_merge", session_id="s1"),
    )
    assert res.error is None, res.content
    assert res.data["memory_delta"] == "- ToolPinned"
    merged = files.get("user_retry_merge", "MEMORY")
    assert merged is not None
    assert "- original" in merged.content
    assert "- ConcurrentPinned" in merged.content
    assert "- ToolPinned" in merged.content
    assert merged.version == 3

    # 2. One-shot concurrent user_pinned edit during RememberTool(pin=False): retry preserves pinned & adds auto!
    injected_auto = {"done": False}

    def interleave_once_auto(*args, **kwargs):
        if not injected_auto["done"]:
            injected_auto["done"] = True
            latest = files.get("user_retry_merge", "MEMORY")
            assert latest is not None
            orig_put(
                "user_retry_merge",
                "MEMORY",
                latest.content.replace("- ToolPinned", "- ToolPinned\n- ConcurrentPinned2"),
                kind="index",
                actor="user",
                now=NOW,
            )
        return orig_put(*args, **kwargs)

    monkeypatch.setattr(files, "put", interleave_once_auto)
    res_auto = RememberTool(ports).run(
        {"content": "ToolAuto"},
        ToolContext(user_id="user_retry_merge", session_id="s1"),
    )
    assert res_auto.error is None, res_auto.content
    assert res_auto.data["memory_delta"] == "- ToolAuto"
    merged2 = files.get("user_retry_merge", "MEMORY")
    assert merged2 is not None
    assert "- ConcurrentPinned2" in merged2.content
    assert "- ToolAuto" in merged2.content
    assert merged2.version == 5

    # 3. Concurrent initial creation (expected_version=0): first create wins v1, retry merges into v2!
    injected_create = {"done": False}

    def interleave_once_create(*args, **kwargs):
        if not injected_create["done"]:
            injected_create["done"] = True
            orig_put(
                "user_retry_merge",
                "physics",
                render_memory_doc("物理", user_pinned="- CreatedFirst"),
                kind="topic",
                title="物理",
                actor="user",
                now=NOW,
            )
        return orig_put(*args, **kwargs)

    monkeypatch.setattr(files, "put", interleave_once_create)
    res_create = RememberTool(ports).run(
        {"content": "CreatedSecond", "topic_slug": "physics"},
        ToolContext(user_id="user_retry_merge", session_id="s1"),
    )
    assert res_create.error is None, res_create.content
    assert res_create.data["memory_delta"] == "- CreatedSecond"
    phys = files.get("user_retry_merge", "physics")
    assert phys is not None
    assert "- CreatedFirst" in phys.content
    assert "- CreatedSecond" in phys.content
    assert phys.version == 2


def test_remember_persistent_conflict_fails_without_overwrite_or_fake_delta(pool, monkeypatch):
    from dataclasses import replace

    from evowiki.memory.files_store import PgMemoryFileStore
    from tests.runtime.helpers import make_user

    make_user(pool, "user_retry_exhaust")
    files = PgMemoryFileStore(pool)
    ports = replace(_ports()[0], files=files)
    orig_put = files.put
    orig_put(
        "user_retry_exhaust",
        "MEMORY",
        render_memory_doc("全局记忆", user_pinned="- original"),
        kind="index",
        actor="user",
        now=NOW,
    )

    attempts = {"count": 0}

    def always_conflict(*args, **kwargs):
        attempts["count"] += 1
        orig_put(
            "user_retry_exhaust",
            "MEMORY",
            render_memory_doc("全局记忆", user_pinned="- original\n- MustNotLose"),
            kind="index",
            actor="user",
            now=NOW,
        )
        return orig_put(*args, **kwargs)

    monkeypatch.setattr(files, "put", always_conflict)
    res = RememberTool(ports).run(
        {"content": "BlockedItem"},
        ToolContext(user_id="user_retry_exhaust", session_id="s1"),
    )
    assert attempts["count"] == RememberTool.MAX_CONFLICT_ATTEMPTS
    assert res.error is not None
    assert "版本冲突" in res.content
    assert "memory_delta" not in res.data
    final_doc = files.get("user_retry_exhaust", "MEMORY")
    assert final_doc is not None
    assert "- MustNotLose" in final_doc.content
    assert "BlockedItem" not in final_doc.content


def test_unwired_memory_files_does_not_expose_markdown_memory_tools(tmp_path):
    """When a legacy `TurnDeps` has `memory.files is None`, invalid `read_memory` and
    `remember` tools are filtered out rather than exposed as broken tools."""
    from evowiki.assistant.loop.runner import run_turn
    from evowiki.llm.chat import ChatTurn
    from evowiki.llm.log import CallLog
    from evowiki.llm.scripted import ScriptedChatProvider
    from tests.assistant.fakes import T0, Data, Ids

    store = MemorySessionStore()
    info = SessionInfo(session_id="s_no_files", user_id="u1", page_id=None, note_concept_id=None, created_at=T0)
    store.create(info)
    prov = ScriptedChatProvider("scripted", lambda _m, _r: ChatTurn(text="收到"))
    ref = ModelRef(provider="scripted", model="m")
    gw = Gateway(
        GatewayConfig(generator=ref, verifier=ref, allow_single_provider=True),
        CallLog(tmp_path / "c.jsonl"),
        mode="record",
        providers={"scripted": prov},
    )
    legacy_ports = MemoryPorts(store=InMemoryMemoryStore(), embedder=None, sessions=store, clock=lambda: T0, files=None)
    built = list(build_tools(pages=InMemoryPageStore({}), kview=object(), memory=legacy_ports).values())  # type: ignore[arg-type]
    deps = TurnDeps(
        gateway=gw,
        tools=built,
        store=store,
        data=Data(),
        new_id=Ids(),
        clock=lambda: T0,
        memory=legacy_ports,
    )
    events = list(run_turn(deps, info, MessageIn(text="你好")))
    assert events[-1].type == "done"
    sent_tools = {t.name for t in prov.chat_calls[0].tools}
    assert "read_memory" not in sent_tools
    assert "remember" not in sent_tools
    assert "search_memory" in sent_tools


def test_g5_production_build_assistant_e2e_wiring(pool, tmp_path):
    """P1-13 full production wiring E2E over real Postgres + `build_assistant`:
    build_assistant -> read_memory -> remember write -> same-epoch memory_delta with byte-identical
    frozen snapshot prefix -> simulated restart reads persisted memory -> manual edit ->
    AsyncCompactor pre-compact + atomic apply + epoch refresh -> forget invalidates snapshot &
    PreparedCompact and scrubs auto_dreamed -> AutoDream production entry -> clean shutdown."""
    import json
    from dataclasses import replace
    from datetime import timedelta

    from evowiki.agent.compact import CompactPolicy
    from evowiki.assistant.async_compact import AsyncCompactor
    from evowiki.assistant.compact import COMPACT_PURPOSE
    from evowiki.assistant.contracts import SessionCreateIn
    from evowiki.assistant.loop.runner import run_turn
    from evowiki.llm.chat import ChatTurn, ToolCall
    from evowiki.llm.log import CallLog
    from evowiki.llm.scripted import ScriptedChatProvider
    from evowiki.memory.autodream import AUTODREAM_PURPOSE
    from evowiki.memory.files_store import PgMemoryFileStore
    from evowiki.retrieval.embed import HashingEmbedder
    from evowiki.service.wiring.assistant_wiring import build_assistant
    from tests.memory.test_autodream_and_forget_proof import build_forget_world
    from tests.runtime.helpers import make_user

    uid = "u_g5_e2e"
    make_user(pool, uid)
    world = build_forget_world(pool, tmp_path)
    embedder = HashingEmbedder()
    clock_box = {"now": NOW}

    def _clock():
        return clock_box["now"]

    # Scripted provider handles assistant turns, compaction JSON, and AutoDream tool calls
    chat_queue: list[ChatTurn] = [
        # Turn 1: call read_memory, then remember, then answer
        ChatTurn(tool_calls=(ToolCall(id="tc_r1", name="read_memory", args={"topic_slug": "MEMORY"}),)),
        ChatTurn(tool_calls=(ToolCall(id="tc_m1", name="remember", args={"asked": "帮我记下每晚八点复习线性代数", "content": "每晚八点复习线性代数"}),)),
        ChatTurn(text="好的，已经记下你每晚八点复习线性代数。"),
        # Turn 2 (same epoch): plain answer
        ChatTurn(text="我们可以从特征值的几何意义开始。"),
        # Turn 3 (after simulated restart): plain answer
        ChatTurn(text="重启后依然记得你的复习计划。"),
        # Turn 4 (same epoch after manual edit): read_memory live, then answer
        ChatTurn(tool_calls=(ToolCall(id="tc_r4", name="read_memory", args={"topic_slug": "MEMORY"}),)),
        ChatTurn(text="已读到你刚刚手动修改的记忆。" + "详" * 350),
        # Turn 5 (builds history past soft watermark to trigger AsyncCompactor post-turn)
        ChatTurn(text="继续深入讨论奇异值分解。" + "详" * 350),
        # Turn 6 (applies PreparedCompact atomically pre-turn, switches to epoch 1!)
        ChatTurn(text="新纪元回答：已经同步了你的手动编辑。" + "详" * 350),
        # Turn 7 (builds epoch-1 history past soft watermark to schedule another PreparedCompact)
        ChatTurn(text="再补充一个矩阵分解例子。" + "详" * 350),
        # Turn 8 (post-forget: snapshot invalidated immediately even in same epoch!)
        ChatTurn(text="遗忘后全新上下文回答。"),
    ]
    dream_step = {"n": 0}

    def _chat(_model, req):
        if req.purpose == AUTODREAM_PURPOSE:
            dream_step["n"] += 1
            if dream_step["n"] == 1:
                return ChatTurn(tool_calls=(ToolCall(id="ad_1", name="search_new_sessions", args={}),))
            if dream_step["n"] == 2:
                return ChatTurn(
                    tool_calls=(
                        ToolCall(
                            id="ad_2",
                            name="write_memory_file",
                            args={
                                "slug": "MEMORY",
                                "title": "全局记忆",
                                "auto_dreamed": "- AutoDream 整理：偏好几何直觉与矩阵分解",
                            },
                        ),
                    )
                )
            return ChatTurn(text="整理完成")
        return chat_queue.pop(0)

    compact_calls: list[object] = []

    def _complete(_model, req):
        assert req.purpose == COMPACT_PURPOSE
        compact_calls.append(req)
        return json.dumps(
            {
                "handoff": {"summary": "早先讨论了线性代数复习计划与特征值", "decisions": [], "active_requests": []},
                "learning": {"unclear": [], "understood": []},
            },
            ensure_ascii=False,
        )

    prov = ScriptedChatProvider("scripted", _chat, _complete)
    ref = ModelRef(provider="scripted", model="m")
    gw = Gateway(
        GatewayConfig(generator=ref, verifier=ref, allow_single_provider=True),
        CallLog(tmp_path / "e2e_calls.jsonl"),
        mode="record",
        providers={"scripted": prov},
    )

    svc = build_assistant(pool, gw, embedder, _clock, forget=world.service)
    try:
        assert isinstance(svc.turn_deps.memory.files, PgMemoryFileStore)
        assert isinstance(svc.turn_deps.async_compactor, AsyncCompactor)
        files = svc.turn_deps.memory.files

        # Seed initial MEMORY.md with both pinned and auto_dreamed (including a term to forget later)
        files.put(
            uid,
            "MEMORY",
            render_memory_doc(
                "全局记忆",
                user_pinned="- 初始锁定背景",
                auto_dreamed="- 初始自动笔记\n- SecretMarkerToForget",
            ),
            kind="index",
            actor="user",
            now=NOW,
        )

        sid = svc.create_session(uid, SessionCreateIn()).session_id
        info = svc.turn_deps.store.info(sid)

        # Turn 1: read_memory + remember
        ev1 = list(svc.send(uid, sid, MessageIn(text="帮我记下每晚八点复习线性代数")))
        assert ev1[-1].type == "done"
        t1_calls = [c for c in prov.chat_calls if c.purpose == "assistant.turn"]
        assert len(t1_calls) == 3
        sys_turn1 = t1_calls[0].system
        assert "<memory_snapshot>" in sys_turn1
        assert "初始锁定背景" in sys_turn1
        assert "每晚八点复习线性代数" not in sys_turn1
        # Tool result from read_memory saw MEMORY.md
        assert any("初始锁定背景" in m.text for m in t1_calls[1].messages if m.role == "tool")
        # RememberTool persisted into Postgres
        mem_after_t1 = files.get(uid, "MEMORY")
        assert mem_after_t1 is not None and "每晚八点复习线性代数" in mem_after_t1.content

        # Turn 2 (same epoch 0): system prompt prefix stays BYTE-IDENTICAL, while user context gets memory_delta!
        ev2 = list(svc.send(uid, sid, MessageIn(text="接下来讲什么？")))
        assert ev2[-1].type == "done"
        t2_req = [c for c in prov.chat_calls if c.purpose == "assistant.turn"][-1]
        assert t2_req.system == sys_turn1
        assert "[本会话刚记住（本纪元增量）]" in t2_req.messages[-1].text
        assert "每晚八点复习线性代数" in t2_req.messages[-1].text

        # Simulated process restart: brand-new build_assistant with fresh EpochSnapshotCache
        svc2 = build_assistant(pool, gw, embedder, _clock, forget=world.service)
        # Tight compaction policy so Turns 4-5 cross soft watermark (< hard_cap) and trigger AsyncCompactor
        tight_policy = CompactPolicy(
            history_budget=350, keep_turns=2, keep_budget=300, hard_cap=10_000, summary_max_tokens=300
        )
        svc2._deps = replace(svc2._deps, compaction=tight_policy)
        try:
            # Turn 3 on restarted service: reads persisted memory from Postgres into <memory_snapshot>
            ev3 = list(run_turn(svc2.turn_deps, info, MessageIn(text="重启后你还记得我的计划吗？")))
            assert ev3[-1].type == "done"
            t3_req = [c for c in prov.chat_calls if c.purpose == "assistant.turn"][-1]
            assert "每晚八点复习线性代数" in t3_req.system
            assert "SecretMarkerToForget" in t3_req.system
            assert "[本会话刚记住（本纪元增量）]" not in t3_req.messages[-1].text

            # Manual edit to MEMORY.md while epoch 0 is active
            cur_doc = files.get(uid, "MEMORY")
            assert cur_doc is not None
            edited = cur_doc.content.replace("- 初始锁定背景", "- 初始锁定背景\n- 手动编辑的新背景")
            files.put(uid, "MEMORY", edited, kind="index", actor="user", expected_version=cur_doc.version, now=NOW)

            # Turn 4 (still epoch 0): frozen snapshot prefix stays unchanged, while read_memory reads live edit
            ev4 = list(run_turn(svc2.turn_deps, info, MessageIn(text="看看我刚改的记忆" + "问" * 200)))
            assert ev4[-1].type == "done"
            t4_calls = [c for c in prov.chat_calls if c.purpose == "assistant.turn"][-2:]
            assert t4_calls[0].system == t3_req.system
            assert any("手动编辑的新背景" in m.text for m in t4_calls[1].messages if m.role == "tool")

            # Turn 5 crosses soft watermark (350 tokens) -> post-turn AsyncCompactor schedules background job!
            ev5 = list(run_turn(svc2.turn_deps, info, MessageIn(text="讲讲奇异值分解" + "问" * 200)))
            assert ev5[-1].type == "done"
            assert svc2.turn_deps.async_compactor.wait_if_running(uid, sid, timeout_s=5.0) is True
            assert files.get_prepared_compact(sid) is not None
            compacts_before_t6 = len(compact_calls)
            assert compacts_before_t6 >= 1

            # Turn 6: pre-turn applies PreparedCompact atomically with 0 extra compaction LLM calls,
            # places handoff in messages[0], and refreshes <memory_snapshot> with the manual edit!
            ev6 = list(run_turn(svc2.turn_deps, info, MessageIn(text="现在进入新纪元了吗？" + "问" * 200)))
            assert ev6[-1].type == "done"
            assert len(compact_calls) == compacts_before_t6  # zero synchronous compaction calls!
            assert files.get_prepared_compact(sid) is None
            t6_req = [c for c in prov.chat_calls if c.purpose == "assistant.turn"][-1]
            assert "手动编辑的新背景" in t6_req.system
            assert "早先讨论了线性代数复习计划与特征值" not in t6_req.system
            assert t6_req.messages[0].origin == "memory"
            assert "早先讨论了线性代数复习计划与特征值" in t6_req.messages[0].text

            # Turn 7 triggers a second background PreparedCompact in epoch 1
            ev7 = list(run_turn(svc2.turn_deps, info, MessageIn(text="再来一个例子" + "问" * 200)))
            assert ev7[-1].type == "done"
            assert svc2.turn_deps.async_compactor.wait_if_running(uid, sid, timeout_s=5.0) is True

            # Seed another session carrying SecretMarkerToForget and forget it via ForgetService!
            secret_sid = "s_secret_e2e"
            svc2.turn_deps.store.create(
                SessionInfo(session_id=secret_sid, user_id=uid, page_id=None, note_concept_id=None, created_at=NOW)
            )
            svc2.turn_deps.store.append(
                secret_sid, "es_u", "user", {"message_id": "ms_u", "text": "关于 SecretMarkerToForget"}, NOW
            )
            svc2.turn_deps.store.append(
                secret_sid, "es_a", "assistant", {"message_id": "ms_a", "text": "好的"}, NOW
            )
            gen_before = files.forget_generation(uid)
            assert world.service.forget_session(uid, secret_sid, requested_by="e2e").state == "committed"
            assert files.forget_generation(uid) == gen_before + 1
            # PreparedCompact cleared & auto_dreamed scrubbed while user_pinned stays intact!
            assert files.get_prepared_compact(sid) is None
            scrubbed_doc = files.get(uid, "MEMORY")
            assert scrubbed_doc is not None
            assert "SecretMarkerToForget" not in scrubbed_doc.content
            assert "初始锁定背景" in scrubbed_doc.content
            assert "手动编辑的新背景" in scrubbed_doc.content

            # Turn 8 (same epoch 1!): forget_generation bump invalidates frozen snapshot immediately!
            ev8 = list(run_turn(svc2.turn_deps, info, MessageIn(text="忘掉之后继续聊")))
            assert ev8[-1].type == "done"
            t8_req = [c for c in prov.chat_calls if c.purpose == "assistant.turn"][-1]
            assert "SecretMarkerToForget" not in t8_req.system
            assert "手动编辑的新背景" in t8_req.system

            # Explicitly initialize migration state before exercising AutoDream
            # (R-03: plain MEMORY.md presence does not flip AutoDream until migrated/initialized!)
            from evowiki.memory.migration import initialize_new_user_memory

            init_res = initialize_new_user_memory(
                user_id=uid,
                memory_store=files,
                pool=pool,
                now=NOW,
            )
            assert init_res.status == "completed"

            # Seed 5 effective sessions and exercise AutoDream production entry
            # (verifying migrated user runs AutoDream and skips legacy consolidation!)
            for i in range(5):
                dsid = f"s_dream_{i}"
                t_i = NOW + timedelta(minutes=i + 1)
                svc2.turn_deps.store.create(
                    SessionInfo(session_id=dsid, user_id=uid, page_id=None, note_concept_id=None, created_at=t_i)
                )
                svc2.turn_deps.store.append(dsid, f"du_{i}", "user", {"message_id": f"dm_{i}", "text": f"矩阵分解问题 {i}"}, t_i)
                svc2.turn_deps.store.append(dsid, f"da_{i}", "assistant", {"message_id": f"da_{i}", "text": f"几何直觉解释 {i}"}, t_i)

            clock_box["now"] = NOW + timedelta(hours=25)
            assert svc2.run_autodream(uid).status == "ok"
            dreamed_doc = files.get(uid, "MEMORY")
            assert dreamed_doc is not None
            assert "AutoDream 整理：偏好几何直觉与矩阵分解" in dreamed_doc.content
            assert "初始锁定背景" in dreamed_doc.content
            assert "手动编辑的新背景" in dreamed_doc.content
            assert files.get_autodream_state(uid).last_status == "ok"

            # Direct production entry on AssistantService respects cooldown gate (manual=False -> skipped_gate)
            skip_out = svc2.run_autodream(uid, manual=False)
            assert skip_out.status == "skipped_gate"
        finally:
            svc2.shutdown(wait=True)
            assert svc2.turn_deps.async_compactor._closed is True
    finally:
        svc.shutdown(wait=True)
        assert svc.turn_deps.async_compactor._closed is True


def test_a_long_topic_is_read_to_its_last_entry():
    ports, files = _ports()
    ctx = ToolContext(user_id="u1", session_id="s1")
    for i in range(9):
        assert RememberTool(ports).run({"topic_slug": "math", "content": f"第{i}条" + "字" * 850}, ctx).error is None
    tool = ReadMemoryTool(ports)
    first = tool.run({"topic_slug": "math"}, ctx)
    assert "part=2" in first.content and "第8条" not in first.content
    second = tool.run({"topic_slug": "math", "part": 2}, ctx)
    assert "第8条" in second.content and "读完了" in second.content
    both = first.content + second.content
    assert all(both.count(f"第{i}条") == 1 for i in range(9))
    assert "一共 2 部分" in tool.run({"topic_slug": "math", "part": 3}, ctx).error
    assert files.get("u1", "math") is not None
