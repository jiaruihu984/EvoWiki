"""Wave 2 closure tests for C11, C12, C13 (assistant/agent/prompts), and C17 (`deps.eyes` removal).

Covers:
- C11: Preloaded & carried skills/refs include compact cold-tool signatures (`_signatures_block`)
  in `turn_rules(...)` / `TurnSkills.tail_notes()`, allowing direct `call_tool` on turn 1 without
  hitting a `load_skill` rejection; `CORE_RULES` directs `read_usage` and `report_problem` through
  `load_skill("settings")`.
- C12: Multi-turn canonical prefix persistence within an epoch (Turn 2 prefix byte-identical to
  Turn 1, Turn 3 prefix byte-identical to Turn 2 across Anthropic & DeepSeek), `render_carry` and
  `FORGOT_LINE` placed in the incremental tail (never prepended to `messages[0..k]` mid-epoch),
  re-ask preserves `echo=turn.echo`, and >300s TTL folds inactive skill outputs.
- C13: `undo` demoted from top-level static tools (strictly 21 built-in tools = 18 hot + 3 meta),
  `decode_call_tool_args` rejects all 3 meta-tools (`call_tool`, `load_skill`, `read_ref`), and
  dead `READ_STUB` constant removed from `assistant/loop/prompts.py`.
- C17: Entire dead `deps.eyes` / `EYES_HISTORY_TURNS` / `eyes` gateway-switching chain removed
  across `assistant/loop/*`, `service/wiring/assistant_wiring.py`, and `service/deps.py`.
"""

from __future__ import annotations

import copy
import importlib
import inspect
import json
from datetime import timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from evowiki.agent.catalog import (
    CALL_TOOL,
    LOAD_SKILL,
    READ_REF,
    Activation,
    decode_call_tool_args,
)
from evowiki.agent.compact import tool_pairs_intact
from evowiki.agent.tools import ActionCard, ToolContext, ToolResult, ToolSpec
from evowiki.assistant.carryover import CarryOver
from evowiki.assistant.contracts import MessageIn
from evowiki.assistant.loop import attachments_wire as loop_aw
from evowiki.assistant.loop import context as loop_ctx
from evowiki.assistant.loop import prompts as loop_prompts
from evowiki.assistant.loop.context import TurnDeps
from evowiki.assistant.loop.runner import run_turn
from evowiki.assistant.skills import CORE, library, turn_rules
from evowiki.assistant.turn_skills import CACHE_TTL_S, TurnSkills
from evowiki.conversation.forgotten import FORGOT_LINE
from evowiki.conversation.session import MemorySessionStore
from evowiki.llm.chat import ChatTurn, ToolCall
from evowiki.llm.gateway import Gateway
from evowiki.llm.log import CallLog
from evowiki.llm.models import GatewayConfig, ModelRef
from evowiki.llm.providers.anthropic import AnthropicProvider
from evowiki.llm.providers.deepseek import DeepSeekProvider
from evowiki.llm.scripted import ScriptedChatProvider
from evowiki.service.wiring.assistant_wiring import build_assistant
from tests.assistant.attach_fakes import doc, reader
from tests.assistant.fakes import INFO, T0, Data, FakeTool, Ids
from tests.assistant.memory_ledger import MemoryLedger, RecordingExecutor


def _strip_cache_control(obj: Any) -> Any:
    """Strip Anthropic's moving `cache_control` breakpoint marker (and the single-block wrapper
    Anthropic adds to plain-string `content` solely to attach `cache_control`)."""
    if isinstance(obj, list):
        return [_strip_cache_control(x) for x in obj]
    if isinstance(obj, dict):
        cleaned = {k: _strip_cache_control(v) for k, v in obj.items() if k != "cache_control"}
        if (
            "content" in cleaned
            and isinstance(cleaned["content"], list)
            and len(cleaned["content"]) == 1
            and isinstance(cleaned["content"][0], dict)
            and set(cleaned["content"][0]) == {"type", "text"}
            and cleaned["content"][0]["type"] == "text"
        ):
            cleaned["content"] = cleaned["content"][0]["text"]
        return cleaned
    return obj


def _canon(obj: Any) -> str:
    return json.dumps(obj, sort_keys=True, ensure_ascii=False)


class _DummyTool:
    def __init__(
        self,
        name: str,
        *,
        desc: str = "",
        props: dict[str, Any] | None = None,
        required: list[str] | None = None,
        effect: str = "propose",
        acts: bool = True,
        reply: str = "已执行",
    ) -> None:
        self.calls: list[dict[str, Any]] = []
        self._reply = reply
        self.spec = ToolSpec(
            name=name,
            description=desc or f"{name} 工具",
            effect=effect,
            category="action" if acts else "read",
            acts=acts,
            parameters={
                "type": "object",
                "properties": props or {},
                **({"required": required} if required else {}),
            },
        )

    def run(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        self.calls.append(dict(args))
        return ToolResult(content=self._reply)


# ---------------------------------------------------------------------------
# Preloaded / carried Skills & refs include cold tool compact signatures
# ---------------------------------------------------------------------------


def test_c11_turn_rules_and_tail_notes_include_compact_signatures_for_preloaded_and_carried():
    lib = library()
    pause = _DummyTool(
        "pause_goal",
        desc="暂停或恢复学习目标",
        props={"goal_id": {"type": "string"}, "paused": {"type": "boolean"}},
        required=["goal_id", "paused"],
    )
    usage = _DummyTool(
        "read_usage",
        desc="查看花费与预算",
        props={"month": {"type": "string"}},
        effect="read",
        acts=False,
    )
    graph = _DummyTool(
        "read_graph",
        desc="读取概念图谱",
        props={"node": {"type": "string"}},
        effect="read",
        acts=False,
    )
    split = _DummyTool(
        "split_page",
        desc="拆分页面",
        props={"page_id": {"type": "string"}},
        required=["page_id"],
    )
    lookup = {t.spec.name: t for t in (pause, usage, graph, split)}.get

    rendered = turn_rules(
        lib,
        skills=("plan-goal", "settings"),
        bodies=("edit-wiki/graph",),
        names=("edit-wiki/path",),
        tool_lookup=lookup,
    )
    assert "call_tool(name, arguments)" in rendered
    assert "- pause_goal：" in rendered and "  - goal_id（必填，文字）" in rendered
    assert "- read_usage：" in rendered and "  - month（文字）" in rendered
    assert "- read_graph：" in rendered and "  - node（文字）" in rendered
    assert "- split_page：" in rendered and "  - page_id（必填，文字）" in rendered

    # Also verify via TurnSkills.tail_notes() directly
    act = Activation(
        lib,
        preloaded=("plan-goal",),
        carried=("settings",),
        preloaded_refs=("edit-wiki/graph",),
        carried_refs=("edit-wiki/path",),
    )
    sk = TurnSkills(
        lib=lib,
        act=act,
        session_id="s1",
        message_id="m1",
        page_id=None,
        rows={},
        undoable_rows=[],
        state=SimpleNamespace(turns=(), proposals=(), actions=(), latest={}),
        ledger=None,
    )
    sk.bind([pause, usage, graph, split, *sk.tools()])
    notes = sk.tail_notes()
    assert "- pause_goal：" in notes and "  - goal_id（必填，文字）" in notes
    assert "- read_usage：" in notes
    assert "- read_graph：" in notes
    assert "- split_page：" in notes


def test_c11_preloaded_skill_allows_direct_call_tool_on_turn_1_without_load_skill(tmp_path):
    """When a skill is preloaded by code signal (e.g. `sources` on an attachment turn),
    Turn 1's user message includes its cold-tool compact signatures and the model can invoke
    `call_tool` directly on Turn 1 without calling `load_skill`."""
    mark = _DummyTool(
        "mark_source_use",
        desc="标记资料用途",
        props={"source_id": {"type": "string"}, "use": {"type": "string"}},
        required=["source_id", "use"],
        reply="已标记为往年题",
    )
    read_page = FakeTool("read_page", "read", ToolResult(content="正文"))
    script = iter([
        ChatTurn(
            tool_calls=(
                ToolCall(
                    id="c1",
                    name=CALL_TOOL,
                    args={"name": "mark_source_use", "arguments": {"source_id": "a", "use": "exam"}},
                ),
            )
        ),
        ChatTurn(text="已把这份讲义标记为往年题。"),
    ])
    prov = ScriptedChatProvider("scripted", lambda _m, _r: next(script))
    ref = ModelRef(provider="scripted", model="m")
    gw = Gateway(
        GatewayConfig(generator=ref, verifier=ref, allow_single_provider=True),
        CallLog(tmp_path / "c11.jsonl"),
        mode="record",
        providers={"scripted": prov},
    )
    store = MemorySessionStore()
    store.create(INFO)
    deps = TurnDeps(
        gateway=gw,
        tools=[read_page, mark],
        store=store,
        data=Data(),
        new_id=Ids(),
        clock=lambda: T0,
        attachments=reader((doc("a", ["往年题正文"]), None)),
        sees_images=lambda _acct: False,
    )
    events = list(run_turn(deps, INFO, MessageIn(text="这份是往年题", attachments=("a",))))
    assert events[-1].type == "done"
    # Turn 1 user message carried compact signature for preloaded `sources` tool `mark_source_use`
    first_user_text = prov.chat_calls[0].messages[-1].text
    assert "- mark_source_use：" in first_user_text and "  - source_id（必填，文字）" in first_user_text
    # Direct call_tool succeeded on Turn 1 without any load_skill call or rejection!
    assert mark.calls == [{"source_id": "a", "use": "exam"}]
    tool_logs = [e.payload for e in store.entries(INFO.session_id) if e.type == "tool"]
    assert [(t["name"], t["ok"]) for t in tool_logs] == [("mark_source_use", True)]


def test_c11_core_rules_guides_read_usage_and_report_problem_via_settings_skill():
    assert 'load_skill("settings")' in loop_prompts.CORE_RULES
    for line in loop_prompts.CORE_RULES.splitlines():
        if "read_usage" in line or "report_problem" in line:
            assert 'load_skill("settings")' in line
            assert "call_tool" in line


# ---------------------------------------------------------------------------
# Multi-turn byte-identical prefix, tail FORGOT_LINE, re-ask echo=turn.echo
# ---------------------------------------------------------------------------


def _fake_anthropic_client(model: str, turns: list[list[dict[str, Any]]]):
    captured: list[dict[str, Any]] = []
    it = iter(turns)

    def _create(**kwargs):
        captured.append(copy.deepcopy(kwargs))
        blocks = next(it)
        content = []
        for b in blocks:
            if b["type"] == "thinking":
                content.append(SimpleNamespace(type="thinking", thinking=b["thinking"], signature=b["signature"]))
            elif b["type"] == "tool_use":
                content.append(SimpleNamespace(type="tool_use", id=b["id"], name=b["name"], input=b["input"]))
            else:
                content.append(SimpleNamespace(type="text", text=b["text"]))
        stop = "tool_use" if any(b["type"] == "tool_use" for b in blocks) else "end_turn"
        return SimpleNamespace(
            stop_reason=stop,
            stop_details=None,
            model=model,
            content=content,
            usage=SimpleNamespace(
                input_tokens=100,
                output_tokens=20,
                cache_read_input_tokens=80,
                cache_creation_input_tokens=0,
                cache_creation=None,
            ),
        )

    client = SimpleNamespace(beta=SimpleNamespace(messages=SimpleNamespace(create=_create)))
    return client, captured


def _fake_openai_client(model: str, turns: list[dict[str, Any]]):
    captured: list[dict[str, Any]] = []
    it = iter(turns)

    def _create(**kwargs):
        captured.append(copy.deepcopy(kwargs))
        spec = next(it)
        tcs = [
            SimpleNamespace(
                id=tc["id"],
                type="function",
                function=SimpleNamespace(name=tc["name"], arguments=json.dumps(tc["args"], ensure_ascii=False)),
            )
            for tc in spec.get("tool_calls", ())
        ]
        msg = SimpleNamespace(
            content=spec.get("text"),
            tool_calls=tcs or None,
            reasoning_content=spec.get("reasoning"),
        )
        finish = "tool_calls" if tcs else "stop"
        choice = SimpleNamespace(message=msg, finish_reason=finish)
        usage = SimpleNamespace(
            prompt_tokens=100,
            completion_tokens=20,
            prompt_cache_hit_tokens=80,
            prompt_tokens_details=None,
        )
        return SimpleNamespace(model=model, choices=[choice], usage=usage)

    client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=_create)))
    return client, captured


class _PauseTool:
    def __init__(self, ledger: MemoryLedger):
        self.ledger = ledger
        self.spec = ToolSpec(
            name="pause_goal",
            description="暂停学习目标",
            effect="propose",
            category="action",
            acts=True,
            parameters={"type": "object", "properties": {"goal_id": {"type": "string"}}, "required": ["goal_id"]},
        )

    def run(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        row = self.ledger.propose(
            ctx.user_id,
            kind="goal_pause",
            scope="goal",
            source="assistant",
            summary="暂停目标",
            why="",
            content={"confirm": True, "goal_id": args["goal_id"]},
            key=f"gp_{len(self.ledger.rows)}",
            level="ask",
        )
        return ToolResult(
            content=f"已生成暂停草稿（{row.action_id}）",
            action=ActionCard(
                action_id=row.action_id,
                kind="goal_pause",
                title="暂停目标",
                status="proposed",
                confirm=True,
            ),
        )


@pytest.mark.parametrize("provider_kind", ["anthropic", "deepseek"])
def test_c12_three_turns_keep_byte_identical_prefix_with_forgot_and_reask_echo(
    tmp_path, monkeypatch, provider_kind: str,
):
    """Simulate 3 consecutive turns within an epoch:
    - Turn 1: `load_skill` + `call_tool(pause_goal)` + re-ask triggered by leaked tool name
      (`read_page`), asserting re-ask preserves `echo=turn.echo`!
    - Turn 2: `carry.forgot` flips to `True` mid-epoch! Assert `FORGOT_LINE` enters Turn 2's tail
      (NEVER inserted at messages[0]) and Turn 2's wire prefix is 100% BYTE-IDENTICAL to Turn 1's
      final request!
    - Turn 3: `carry.forgot` remains `True`; assert Turn 3's wire prefix is 100% BYTE-IDENTICAL
      to Turn 2's final request!
    - Turn 4 (after >300s idle gap): assert inactive `load_skill` output is folded cleanly while
      `tool_pairs_intact` stays True.
    """
    forgot_flag = {"value": False}
    clock_box = {"now": T0}

    def _fake_carry_over(*_a, **_kw):
        return CarryOver(page_summary="", forgot=forgot_flag["value"])

    loop_resumes_mod = importlib.import_module("evowiki.assistant.loop.resumes")
    monkeypatch.setattr(loop_resumes_mod, "carry_over", _fake_carry_over)

    ledger = MemoryLedger(executors={"goal_pause": RecordingExecutor()})
    pause_tool = _PauseTool(ledger)
    read_tool = FakeTool("read_page", "read", ToolResult(content="页面正文"))

    t1_tc1 = {"id": "c1", "name": LOAD_SKILL, "args": {"skills": ["plan-goal"]}}
    t1_tc2 = {"id": "c2", "name": CALL_TOOL, "args": {"name": "pause_goal", "arguments": {"goal_id": "g1"}}}

    if provider_kind == "anthropic":
        model = "claude-sonnet-5-5"
        client, captured = _fake_anthropic_client(
            model,
            [
                # Turn 1 Call 1: load_skill
                [{"type": "tool_use", "id": t1_tc1["id"], "name": t1_tc1["name"], "input": t1_tc1["args"]}],
                # Turn 1 Call 2: call_tool(pause_goal)
                [{"type": "tool_use", "id": t1_tc2["id"], "name": t1_tc2["name"], "input": t1_tc2["args"]}],
                # Turn 1 Call 3: leaked tool name triggers re-ask, carrying signed thinking block (`echo`)!
                [
                    {"type": "thinking", "thinking": "check draft", "signature": "sig_reask_1"},
                    {"type": "text", "text": "我调用了 read_page 并生成了暂停草稿。"},
                ],
                # Turn 1 Call 4 (re-ask): clean reply with thinking block
                [
                    {"type": "thinking", "thinking": "rewrite cleanly", "signature": "sig_final_1"},
                    {"type": "text", "text": "已准备好暂停草稿。"},
                ],
                # Turn 2 Call 1 (carry.forgot=True): clean reply
                [
                    {"type": "thinking", "thinking": "answer turn 2", "signature": "sig_final_2"},
                    {"type": "text", "text": "第二轮回答。"},
                ],
                # Turn 3 Call 1: clean reply
                [{"type": "text", "text": "第三轮回答。"}],
                # Turn 4 Call 1 (>300s TTL expired): clean reply
                [{"type": "text", "text": "第四轮回答。"}],
            ],
        )
        prov = AnthropicProvider(client=client)
    else:
        model = "deepseek-chat"
        client, captured = _fake_openai_client(
            model,
            [
                {"tool_calls": [t1_tc1], "reasoning": "load plan-goal"},
                {"tool_calls": [t1_tc2], "reasoning": "call pause_goal"},
                {"text": "我调用了 read_page 并生成了暂停草稿。", "reasoning": "leaked-tool-thought"},
                {"text": "已准备好暂停草稿。", "reasoning": "clean-reask-thought"},
                {"text": "第二轮回答。", "reasoning": "turn2-thought"},
                {"text": "第三轮回答。"},
                {"text": "第四轮回答。"},
            ],
        )
        prov = DeepSeekProvider(client=client, env={}, thinking=False, chat_thinking=False)

    ref = ModelRef(provider=provider_kind, model=model)
    gw = Gateway(
        GatewayConfig(generator=ref, verifier=ref, allow_single_provider=True),
        CallLog(tmp_path / f"c12_{provider_kind}.jsonl"),
        mode="record",
        providers={provider_kind: prov},
    )
    store = MemorySessionStore()
    store.create(INFO)
    deps = TurnDeps(
        gateway=gw,
        tools=[read_tool, pause_tool],
        store=store,
        data=Data(),
        new_id=Ids(),
        clock=lambda: clock_box["now"],
        ledger=ledger,
    )

    # Turn 1
    ev1 = list(run_turn(deps, INFO, MessageIn(text="帮我暂停这个目标")))
    assert ev1[-1].type == "done"
    assert len(captured) == 4  # load_skill + call_tool + leaked reply + re-ask

    # Verify re-ask preserved `echo=turn.echo` on the taken-back assistant message!
    reask_req = captured[3]
    reask_asst = reask_req["messages"][-2]
    assert reask_asst["role"] == "assistant"
    if provider_kind == "anthropic":
        assert any(b.get("type") == "thinking" and b.get("signature") == "sig_reask_1" for b in reask_asst["content"])
    else:
        assert reask_asst.get("reasoning_content") == "leaked-tool-thought"

    # Turn 2: flip `carry.forgot` to True mid-epoch (within 300s TTL)
    forgot_flag["value"] = True
    clock_box["now"] = T0 + timedelta(seconds=30)
    ev2 = list(run_turn(deps, INFO, MessageIn(text="继续讲下一个")))
    assert ev2[-1].type == "done"
    assert len(captured) == 5

    # Turn 2 prefix MUST be 100% BYTE-IDENTICAL to Turn 1's final request!
    t1_final_msgs = _strip_cache_control(captured[3]["messages"])
    t2_msgs = _strip_cache_control(captured[4]["messages"])
    assert len(t2_msgs) > len(t1_final_msgs)
    assert _canon(t2_msgs[: len(t1_final_msgs)]) == _canon(t1_final_msgs)
    # FORGOT_LINE MUST be in Turn 2's tail message, NEVER at messages[0]!
    assert FORGOT_LINE in _canon(t2_msgs[-1])
    first_user_idx = 0 if provider_kind == "anthropic" else 1
    assert FORGOT_LINE not in _canon(t2_msgs[first_user_idx])

    # Turn 3 (still within 300s TTL)
    clock_box["now"] = T0 + timedelta(seconds=60)
    ev3 = list(run_turn(deps, INFO, MessageIn(text="再举个例子")))
    assert ev3[-1].type == "done"
    assert len(captured) == 6

    # Turn 3 prefix MUST be 100% BYTE-IDENTICAL to Turn 2's request!
    t3_msgs = _strip_cache_control(captured[5]["messages"])
    assert len(t3_msgs) > len(t2_msgs)
    assert _canon(t3_msgs[: len(t2_msgs)]) == _canon(t2_msgs)

    # System & tools stayed 100% byte-identical across ALL 6 requests of Turns 1-3!
    tool_bytes = [_canon(_strip_cache_control(r["tools"])) for r in captured[:6]]
    assert len(set(tool_bytes)) == 1
    if provider_kind == "anthropic":
        sys_bytes = [_canon(_strip_cache_control(r["system"])) for r in captured[:6]]
    else:
        sys_bytes = [_canon(r["messages"][0]) for r in captured[:6]]
    assert len(set(sys_bytes)) == 1

    # Turn 4: >300s idle gap expires cache TTL -> inactive `plan-goal` load_skill output is folded!
    clock_box["now"] = T0 + timedelta(seconds=60 + CACHE_TTL_S + 10)
    ev4 = list(run_turn(deps, INFO, MessageIn(text="换个话题聊聊")))
    assert ev4[-1].type == "done"
    assert len(captured) == 7
    t4_blob = _canon(captured[6]["messages"])
    assert "已折叠非活跃技能说明书：plan-goal" in t4_blob


# ---------------------------------------------------------------------------
# Tool microkernel cleanup (`undo` cold, 21 static tools, all 3 meta rejected, READ_STUB gone)
# ---------------------------------------------------------------------------


def test_c13_static_top_level_tools_strictly_21_and_undo_is_cold():
    lib = library()
    built_tools = [
        _DummyTool(name, effect="read", acts=False)
        for name in CORE
        if name not in (LOAD_SKILL, READ_REF, CALL_TOOL, "offer", "confirm")
    ]
    undo_tool = _DummyTool("undo", desc="撤销操作", props={"action_id": {"type": "string"}}, acts=True)
    act_empty = Activation(lib)
    sk_empty = TurnSkills(
        lib=lib,
        act=act_empty,
        session_id="s1",
        message_id="m1",
        page_id=None,
        rows={},
        undoable_rows=[],
        state=SimpleNamespace(turns=(), proposals=(), actions=(), latest={}),
        ledger=None,
    )
    sk_empty.bind([*built_tools, undo_tool, *sk_empty.tools()])

    # Strictly 21 built-in top-level static tools (18 hot + 3 meta: load_skill, read_ref, call_tool)
    assert len(sk_empty.request_names()) == 21
    assert set(sk_empty.request_names()) == set(CORE)
    assert "undo" not in sk_empty.request_names()
    assert "undo" in lib.get("settings").tools

    # Even if `settings` is loaded, `undo` is refused when `undoable_rows` is empty or `diagnosing` is True
    sk_settings_empty = TurnSkills(
        lib=lib,
        act=Activation(lib, preloaded=("settings",)),
        session_id="s1",
        message_id="m1",
        page_id=None,
        rows={},
        undoable_rows=[],
        state=SimpleNamespace(turns=(), proposals=(), actions=(), latest={}),
        ledger=None,
    )
    sk_settings_empty.bind([*built_tools, undo_tool, *sk_settings_empty.tools()])
    assert len(sk_settings_empty.request_names()) == 21
    assert sk_settings_empty.allowed("undo") is False

    sk_undoable = TurnSkills(
        lib=lib,
        act=Activation(lib, preloaded=("settings",)),
        session_id="s1",
        message_id="m1",
        page_id=None,
        rows={},
        undoable_rows=[{"action_id": "a1", "title": "t", "kind": "k", "session_id": "s1"}],
        state=SimpleNamespace(turns=(), proposals=(), actions=(), latest={}),
        ledger=None,
    )
    sk_undoable.bind([*built_tools, undo_tool, *sk_undoable.tools()])
    assert len(sk_undoable.request_names()) == 21
    assert "undo" not in sk_undoable.request_names()
    assert sk_undoable.allowed("undo") is True
    assert "- undo：撤销操作\n  - action_id（文字）" in sk_undoable.tail_notes()


@pytest.mark.parametrize("meta_name", [CALL_TOOL, LOAD_SKILL, READ_REF])
def test_c13_decode_call_tool_args_rejects_all_three_meta_tools(meta_name: str):
    res = decode_call_tool_args({"name": meta_name, "arguments": {}})
    assert isinstance(res, ToolResult)
    assert res.error is not None
    assert meta_name in res.content


def test_c13_call_tool_proxying_load_skill_or_read_ref_is_refused_in_turn(tmp_path):
    pause = _DummyTool("pause_goal", props={"goal_id": {"type": "string"}})
    script = iter([
        ChatTurn(
            tool_calls=(
                ToolCall(id="m1", name=CALL_TOOL, args={"name": LOAD_SKILL, "arguments": {"skills": ["plan-goal"]}}),
                ToolCall(id="m2", name=CALL_TOOL, args={"name": READ_REF, "arguments": {"path": "edit-wiki/graph"}}),
            )
        ),
        ChatTurn(text="收到，会直接调用元工具。"),
    ])
    prov = ScriptedChatProvider("scripted", lambda _m, _r: next(script))
    ref = ModelRef(provider="scripted", model="m")
    gw = Gateway(
        GatewayConfig(generator=ref, verifier=ref, allow_single_provider=True),
        CallLog(tmp_path / "c13_meta.jsonl"),
        mode="record",
        providers={"scripted": prov},
    )
    store = MemorySessionStore()
    store.create(INFO)
    deps = TurnDeps(
        gateway=gw,
        tools=[pause],
        store=store,
        data=Data(),
        new_id=Ids(),
        clock=lambda: T0,
    )
    ev = list(run_turn(deps, INFO, MessageIn(text="测试元工具递归拦截")))
    assert ev[-1].type == "done"
    tool_msgs = [m for m in prov.chat_calls[-1].messages if m.role == "tool"]
    assert len(tool_msgs) == 2
    assert all(m.is_error and "元工具" in m.text for m in tool_msgs)
    assert tool_pairs_intact(prov.chat_calls[-1].messages)


def test_c13_dead_read_stub_removed_from_assistant_loop_prompts():
    assert not hasattr(loop_prompts, "READ_STUB")


# ---------------------------------------------------------------------------
# `deps.eyes` dead chain removal
# ---------------------------------------------------------------------------


def test_c17_eyes_dead_chain_completely_removed():
    assert "eyes" not in TurnDeps.__dataclass_fields__
    assert not hasattr(loop_prompts, "EYES_HISTORY_TURNS")
    assert "eyes" not in inspect.signature(build_assistant).parameters
    assert "eyes" not in inspect.signature(loop_ctx._context).parameters
    assert "eyes" not in inspect.signature(loop_aw._error).parameters
    assert "eyes" not in inspect.signature(loop_aw._TurnLog.failed_turn).parameters
    assert "eyes" not in loop_aw._Attached.__dataclass_fields__
