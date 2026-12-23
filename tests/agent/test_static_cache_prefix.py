"""G4.2 Static Epoch Cache & Unified Execution Loop tests.

Verifies BOTH:
1. Static removal of `_anthropic_history`, `_fold_loads`, `elide`/`ElidePolicy`/`WRITER_ELIDE`/
   `turn_elide`, `Restart`/`two_phase`/`mid_turn_swap` from production execution modules.
2. Runtime fake-SDK byte-prefix invariance across Anthropic, DeepSeek, OpenAI, and Gemini:
   within an epoch (including `load_skill`, `call_tool`, long reads, and multi-round tool calls),
   serialized `system`, `tools`, and `messages[:prev_len]` stay strictly byte-identical.
3. Pre-request context-window check rolls over ONLY at complete tool-interaction boundaries.
"""

from __future__ import annotations

import copy
import json
from itertools import pairwise
from types import SimpleNamespace
from typing import Any

import pytest

from evowiki.agent import loop as agent_loop
from evowiki.agent import spec as agent_spec
from evowiki.agent.catalog import CALL_TOOL, LOAD_SKILL
from evowiki.agent.compact import tool_pairs_intact
from evowiki.agent.loop import run_loop
from evowiki.agent.spec import AgentSpec, LoopLimits, RequestState
from evowiki.agent.tools import ActionCard, ToolContext, ToolResult, ToolSpec
from evowiki.assistant import turn_skills
from evowiki.assistant.contracts import MessageIn
from evowiki.assistant.loop import postcheck as loop_postcheck
from evowiki.assistant.loop.context import TurnDeps
from evowiki.assistant.loop.runner import run_turn
from evowiki.conversation.session import MemorySessionStore
from evowiki.deep import agent as deep_agent
from evowiki.llm import exposure
from evowiki.llm.chat import ChatMessage, ChatRequest, ChatTurn, ToolCall
from evowiki.llm.gateway import Gateway
from evowiki.llm.log import CallLog
from evowiki.llm.models import GatewayConfig, ModelRef
from evowiki.llm.providers.anthropic import AnthropicProvider
from evowiki.llm.providers.deepseek import DeepSeekProvider
from evowiki.llm.providers.openai_compatible import OpenAICompatibleProvider
from tests.assistant.fakes import INFO, Data, FakeTool, Ids
from tests.assistant.memory_ledger import MemoryLedger, RecordingExecutor


def test_legacy_elide_and_two_phase_symbols_are_absent_from_production_modules():
    for name in ("_anthropic_history", "_fold_loads", "elide", "_stub_args", "_stub_writes", "Stubbed"):
        assert not hasattr(agent_loop, name), f"agent.loop still exposes {name}"
    for name in ("ElidePolicy", "ELIDE_OVER_CHARS", "Restart"):
        assert not hasattr(agent_spec, name), f"agent.spec still exposes {name}"
    assert "elide" not in agent_spec.AgentSpec.__dataclass_fields__
    assert "restart" not in agent_spec.AgentSpec.__dataclass_fields__
    assert not hasattr(turn_skills.TurnSkills, "restart")
    assert not hasattr(loop_postcheck, "turn_elide")
    assert not hasattr(loop_postcheck, "_exposure")
    assert not hasattr(deep_agent, "WRITER_ELIDE")
    assert not hasattr(deep_agent, "_elide")
    assert list(exposure.ToolExposure) == [exposure.ToolExposure.static_epoch]


class _PauseGoalTool:
    def __init__(self, ledger: MemoryLedger):
        self.ledger = ledger
        self.calls: list[dict[str, Any]] = []
        self.spec = ToolSpec(
            name="pause_goal", description="暂停学习目标", effect="propose",
            category="action", acts=True,
            parameters={"type": "object", "properties": {"goal_id": {"type": "string"}},
                        "required": ["goal_id"]},
        )

    def run(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        self.calls.append(dict(args))
        row = self.ledger.propose(
            ctx.user_id, kind="goal_pause", scope="goal", source="assistant",
            summary="暂停目标", why="", content={"confirm": True, "goal_id": args["goal_id"]},
            key=f"gp_{len(self.ledger.rows)}", level="ask",
        )
        return ToolResult(
            content=f"已生成暂停草稿（{row.action_id}）",
            action=ActionCard(action_id=row.action_id, kind="goal_pause", title="暂停目标",
                              status="proposed", confirm=True),
        )


def _strip_cache_control(obj: Any) -> Any:
    """Strip Anthropic's moving tail cache_control marker when comparing historical prefixes."""
    if isinstance(obj, list):
        return [_strip_cache_control(x) for x in obj]
    if isinstance(obj, dict):
        return {k: _strip_cache_control(v) for k, v in obj.items() if k != "cache_control"}
    return obj


def _canon(obj: Any) -> str:
    return json.dumps(obj, sort_keys=True, ensure_ascii=False)


def _fake_anthropic_client(model: str, turns: list[list[dict[str, Any]]]):
    captured: list[dict[str, Any]] = []
    it = iter(turns)

    def _create(**kwargs):
        captured.append(copy.deepcopy(kwargs))
        blocks = next(it)
        content = []
        for b in blocks:
            if b["type"] == "tool_use":
                content.append(SimpleNamespace(type="tool_use", id=b["id"], name=b["name"], input=b["input"]))
            else:
                content.append(SimpleNamespace(type="text", text=b["text"]))
        stop = "tool_use" if any(b["type"] == "tool_use" for b in blocks) else "end_turn"
        return SimpleNamespace(
            stop_reason=stop, stop_details=None, model=model, content=content,
            usage=SimpleNamespace(input_tokens=100, output_tokens=20,
                                  cache_read_input_tokens=80, cache_creation_input_tokens=0,
                                  cache_creation=None),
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
                id=tc["id"], type="function",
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
        usage = SimpleNamespace(prompt_tokens=100, completion_tokens=20,
                                prompt_cache_hit_tokens=80, prompt_tokens_details=None)
        return SimpleNamespace(model=model, choices=[choice], usage=usage)

    client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=_create)))
    return client, captured


@pytest.mark.parametrize("provider_kind", ["anthropic", "deepseek", "openai", "gemini"])
def test_fake_sdk_byte_prefix_invariance_across_all_providers(tmp_path, provider_kind: str):
    """Run a 4-round assistant turn (load_skill -> call_tool(pause_goal) -> long read_page ->
    final answer) through each real provider adapter and assert byte-identical `system`, `tools`,
    and serialized `messages[:prev_len]` across every call in the epoch."""
    long_page = "微积分核心公式与推导正文。" * 450  # >5000 chars, would have been stubbed pre-G4.2!
    ledger = MemoryLedger(executors={"goal_pause": RecordingExecutor()})
    pause_tool = _PauseGoalTool(ledger)
    read_tool = FakeTool("read_page", "read", ToolResult(content=long_page))

    tool_sequence = [
        {"id": "c1", "name": LOAD_SKILL, "args": {"skills": ["plan-goal"]}},
        {"id": "c2", "name": CALL_TOOL, "args": {"name": "pause_goal", "arguments": {"goal_id": "g1"}}},
        {"id": "c3", "name": "read_page", "args": {"page_id": "p1"}},
    ]

    if provider_kind == "anthropic":
        model = "claude-sonnet-5-5"
        client, captured = _fake_anthropic_client(model, [
            [{"type": "tool_use", "id": t["id"], "name": t["name"], "input": t["args"]}]
            for t in tool_sequence
        ] + [[{"type": "text", "text": "已准备好暂停草稿。"}]])
        prov = AnthropicProvider(client=client)
    elif provider_kind == "deepseek":
        model = "deepseek-chat"
        client, captured = _fake_openai_client(model, [
            {"tool_calls": [t], "reasoning": f"step-{i}"} for i, t in enumerate(tool_sequence)
        ] + [{"text": "已准备好暂停草稿。"}])
        prov = DeepSeekProvider(client=client, env={}, thinking=False, chat_thinking=False)
    else:
        model = "gpt-5.4" if provider_kind == "openai" else "gemini-2.5-flash"
        client, captured = _fake_openai_client(model, [
            {"tool_calls": [t]} for t in tool_sequence
        ] + [{"text": "已准备好暂停草稿。"}])
        prov = OpenAICompatibleProvider(name=provider_kind, client=client)

    ref = ModelRef(provider=provider_kind, model=model)
    gw = Gateway(
        GatewayConfig(generator=ref, verifier=ref, allow_single_provider=True),
        CallLog(tmp_path / f"{provider_kind}.jsonl"),
        mode="record",
        providers={provider_kind: prov},
    )
    store = MemorySessionStore()
    store.create(INFO)
    deps = TurnDeps(
        gateway=gw, tools=[read_tool, pause_tool], store=store, data=Data(),
        new_id=Ids(), clock=lambda: INFO.created_at, ledger=ledger,
    )

    events = list(run_turn(deps, INFO, MessageIn(text="请先暂停目标再读一下这页")))
    assert events[-1].type == "done"
    assert len(pause_tool.calls) == 1  # side effect executed exactly once
    assert len(captured) == 4

    # 1. `tools` MUST be 100% byte-identical across ALL 4 requests (even after load_skill!)
    tool_bytes = [_canon(_strip_cache_control(req["tools"])) for req in captured]
    assert len(set(tool_bytes)) == 1

    # 2. `system` MUST be 100% byte-identical across ALL 4 requests
    if provider_kind == "anthropic":
        sys_bytes = [_canon(_strip_cache_control(req["system"])) for req in captured]
        assert len(set(sys_bytes)) == 1
    else:
        sys_bytes = [_canon(req["messages"][0]) for req in captured]
        assert len(set(sys_bytes)) == 1

    # 3. Serialized historical message prefix MUST be 100% byte-identical (strictly append-only)
    for prev, nxt in pairwise(captured):
        prev_msgs = _strip_cache_control(prev["messages"])
        nxt_msgs = _strip_cache_control(nxt["messages"])
        assert len(nxt_msgs) > len(prev_msgs)
        assert _canon(nxt_msgs[: len(prev_msgs)]) == _canon(prev_msgs)

    # 4. Long read_page content stayed verbatim (never stubbed) in the final call!
    final_serialized = _canon(captured[-1]["messages"])
    assert long_page in final_serialized


def test_pre_request_window_rollover_never_splits_tool_call_pairs():
    """When history exceeds `max_context_tokens`, rollover cuts strictly on complete user-turn
    boundaries and leaves every remaining assistant tool_call paired with its tool result."""
    seen: list[tuple[ChatMessage, ...]] = []

    def req_fn(state: RequestState) -> ChatRequest:
        seen.append(state.messages)
        return ChatRequest(purpose="p", prompt_version="v1", subject="s", system="SYS",
                           messages=state.messages)

    tc1 = ToolCall(id="t1", name="echo", args={"x": 1})
    tc2 = ToolCall(id="t2", name="echo", args={"x": 2})
    history = [
        ChatMessage(role="user", text="第一轮非常长的历史问题 " * 50),
        ChatMessage(role="assistant", text="", tool_calls=(tc1,), echo={"reasoning_content": "old"}),
        ChatMessage(role="tool", tool_call_id="t1", text="第一轮工具结果 " * 50),
        ChatMessage(role="assistant", text="第一轮回答 " * 30),
        ChatMessage(role="user", text="第二轮当前问题"),
        ChatMessage(role="assistant", text="", tool_calls=(tc2,)),
        ChatMessage(role="tool", tool_call_id="t2", text="第二轮工具结果"),
    ]
    spec = AgentSpec(
        name="t", tools=[], limits=LoopLimits(max_tool_calls=5, on_cap="force_answer", text_is_answer=True),
        request=req_fn, max_context_tokens=200,
    )
    gen = run_loop(
        spec,
        lambda _r: (ChatTurn(text="收到"), SimpleNamespace(id="c1")),
        ToolContext(user_id="u1", session_id="s1"),
        history,
    )
    try:
        while True:
            next(gen)
    except StopIteration as stop:
        res = stop.value

    assert res.stop == "answered"
    sent = seen[0]
    assert sent[0].role == "user" and sent[0].text == "第二轮当前问题"
    assert tool_pairs_intact(sent)
    assert len(sent) == 3  # turn 2 user + assistant(tc2) + tool(t2) intact; turn 1 dropped cleanly!


class _RecordingUndoTool:
    def __init__(self):
        self.calls: list[dict[str, Any]] = []
        self.spec = ToolSpec(
            name="undo", description="撤销上一步操作", effect="propose",
            category="action", acts=True,
            parameters={"type": "object", "properties": {"action_id": {"type": "string"}}},
        )

    def run(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        self.calls.append(dict(args))
        return ToolResult(content="已撤销")


@pytest.mark.parametrize("provider_kind", ["anthropic", "deepseek", "openai", "gemini"])
def test_cross_turn_system_and_tools_prefix_invariance_with_skill_undo_and_diagnosis(
    tmp_path, provider_kind: str,
):
    """across turns in the same epoch, serialized `system` and `tools` stay byte-identical
    across all 4 providers even when skills are loaded/carried, undoable rows transition from
    empty to non-empty, and diagnosing toggles — while live runtime permission checks still refuse
    unauthorized `undo`, `confirm`, `offer`, and unloaded skill tools."""
    ledger = MemoryLedger(executors={"goal_pause": RecordingExecutor()})
    pause_tool = _PauseGoalTool(ledger)
    undo_tool = _RecordingUndoTool()
    read_tool = FakeTool("read_page", "read", ToolResult(content="页面正文"))

    # Turn 1 (no undoable rows, no skills):
    # - Call undo (present in static tools, but MUST be refused because undoable_rows is empty!)
    # - Load plan-goal skill, then pause_goal via call_tool -> proposes act_1 (pending_op)
    # Turn 2 (plan-goal carried in tail delta, pending op confirmed -> undoable row created!):
    # - Confirm act_1 -> now ledger has an executed undoable row!
    # Turn 3 (undoable_rows is NOW non-empty, plan-goal still carried in tail delta):
    # - Plain answer
    t1_calls = [
        {"id": "u0", "name": "undo", "args": {"action_id": "last"}},
        {"id": "c1", "name": LOAD_SKILL, "args": {"skills": ["plan-goal"]}},
        {"id": "c2", "name": CALL_TOOL, "args": {"name": "pause_goal", "arguments": {"goal_id": "g1"}}},
    ]
    t2_calls = [
        {"id": "c3", "name": "confirm", "args": {"pending_id": "po_act_1", "asked": "好"}},
    ]

    if provider_kind == "anthropic":
        model = "claude-sonnet-5-5"
        client, captured = _fake_anthropic_client(
            model,
            [[{"type": "tool_use", "id": t["id"], "name": t["name"], "input": t["args"]}] for t in t1_calls]
            + [[{"type": "text", "text": "已生成暂停草稿。"}]]
            + [[{"type": "tool_use", "id": t["id"], "name": t["name"], "input": t["args"]}] for t in t2_calls]
            + [[{"type": "text", "text": "已确认暂停。"}]]
            + [[{"type": "text", "text": "可以继续下一步。"}]],
        )
        prov = AnthropicProvider(client=client)
    elif provider_kind == "deepseek":
        model = "deepseek-chat"
        client, captured = _fake_openai_client(
            model,
            [{"tool_calls": [t]} for t in t1_calls]
            + [{"text": "已生成暂停草稿。"}]
            + [{"tool_calls": [t]} for t in t2_calls]
            + [{"text": "已确认暂停。"}]
            + [{"text": "可以继续下一步。"}],
        )
        prov = DeepSeekProvider(client=client, env={}, thinking=False, chat_thinking=False)
    else:
        model = "gpt-5.4" if provider_kind == "openai" else "gemini-2.5-flash"
        client, captured = _fake_openai_client(
            model,
            [{"tool_calls": [t]} for t in t1_calls]
            + [{"text": "已生成暂停草稿。"}]
            + [{"tool_calls": [t]} for t in t2_calls]
            + [{"text": "已确认暂停。"}]
            + [{"text": "可以继续下一步。"}],
        )
        prov = OpenAICompatibleProvider(name=provider_kind, client=client)

    ref = ModelRef(provider=provider_kind, model=model)
    gw = Gateway(
        GatewayConfig(generator=ref, verifier=ref, allow_single_provider=True),
        CallLog(tmp_path / f"cross_{provider_kind}.jsonl"),
        mode="record",
        providers={provider_kind: prov},
    )
    store = MemorySessionStore()
    store.create(INFO)
    deps = TurnDeps(
        gateway=gw, tools=[read_tool, pause_tool, undo_tool], store=store, data=Data(),
        new_id=Ids(), clock=lambda: INFO.created_at, ledger=ledger,
    )

    for text in ("暂停目标", "好", "继续"):
        ev = list(run_turn(deps, INFO, MessageIn(text=text)))
        assert ev[-1].type == "done"

    assert len(captured) == 7
    # Live permission enforcement: undo was refused on turn 1 when undoable_rows was empty!
    assert undo_tool.calls == []
    undo_logs = [e.payload for e in store.entries(INFO.session_id)
                 if e.type == "tool" and e.payload["name"] == "undo"]
    assert len(undo_logs) == 1 and undo_logs[0]["ok"] is False

    # Serialized `tools` MUST be 100% byte-identical across ALL 7 requests across all 3 turns
    tool_bytes = [_canon(_strip_cache_control(req["tools"])) for req in captured]
    assert len(set(tool_bytes)) == 1

    # Serialized `system` MUST be 100% byte-identical across ALL 7 requests across all 3 turns
    if provider_kind == "anthropic":
        sys_bytes = [_canon(_strip_cache_control(req["system"])) for req in captured]
    else:
        sys_bytes = [_canon(req["messages"][0]) for req in captured]
    assert len(set(sys_bytes)) == 1

    # Carried skill instructions MUST appear in Turn 2's user-message tail delta (not system!)
    turn2_req = captured[4]
    turn2_user_blob = _canon(turn2_req["messages"][-1])
    assert "【技能·目标规划】" in turn2_user_blob
    assert "【技能·目标规划】" not in sys_bytes[0]


def test_turn_skills_diagnosing_keeps_static_system_and_tools_while_refusing_runtime_calls():
    """toggling `diagnosing` keeps `system_rules()` and `request_names()` identical while
    runtime `allowed()` refuses `confirm`, `offer`, and `undo`, and `tail_notes()` states diagnosis."""
    from evowiki.agent.catalog import Activation
    from evowiki.assistant.skills import library

    lib = library()
    read_tool = FakeTool("read_page", "read", ToolResult(content="p"))
    undo_tool = _RecordingUndoTool()

    def make_sk(*, diagnosing: bool, undoable_rows: list[dict[str, Any]], carried: tuple[str, ...] = ()):
        act = Activation(lib, carried=carried)
        sk = turn_skills.TurnSkills(
            lib=lib, act=act, session_id="s1", message_id="m1", page_id=None,
            rows={}, undoable_rows=undoable_rows,
            state=SimpleNamespace(turns=(), proposals=(), actions=(), latest={}),
            ledger=None, diagnosing=diagnosing,
        )
        sk.bind([read_tool, undo_tool, *sk.tools()])
        return sk

    normal_empty = make_sk(diagnosing=False, undoable_rows=[])
    normal_undo_carried = make_sk(
        diagnosing=False,
        undoable_rows=[{"action_id": "a1", "title": "t", "kind": "k", "session_id": "s1"}],
        carried=("plan-goal",),
    )
    diag = make_sk(
        diagnosing=True,
        undoable_rows=[{"action_id": "a1", "title": "t", "kind": "k", "session_id": "s1"}],
        carried=("plan-goal",),
    )

    # Epoch-static invariants: system_rules and request_names never vary;
    # C13: `undo` is demoted to a cold tool under `settings` (not in top-level static tools).
    assert normal_empty.system_rules() == normal_undo_carried.system_rules() == diag.system_rules()
    assert normal_empty.request_names() == normal_undo_carried.request_names() == diag.request_names()
    assert "undo" not in diag.request_names()
    assert {"offer", "confirm"} <= set(diag.request_names())

    # Live runtime permissions still enforce exact gates
    assert normal_empty.allowed("undo") is False
    assert normal_undo_carried.allowed("undo") is True
    assert diag.allowed("undo") is False
    assert diag.allowed("confirm") is False
    assert diag.allowed("offer") is False
    assert "摸底" in diag.tail_notes()
    assert "【技能·目标规划】" in normal_undo_carried.tail_notes()
    assert "【技能·目标规划】" not in normal_undo_carried.system_rules()
