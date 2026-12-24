"""G4.1 Unified `call_tool` microkernel, cold-tool migration, pre-execution target resolution,
and JSON Schema metadata `title` stripping tests."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field

from evowiki.agent import durable
from evowiki.agent.catalog import (
    CALL_TOOL,
    LOAD_SKILL,
    READ_REF,
    Activation,
    LoadSkillTool,
    ReadRefTool,
    UnifiedCallTool,
    decode_call_tool_args,
)
from evowiki.agent.tool_helpers import spec, strip_schema_titles
from evowiki.agent.tools import ActionCard, Pause, ToolContext, ToolResult, ToolSpec
from evowiki.assistant.contracts import MessageIn
from evowiki.assistant.loop.context import TurnDeps
from evowiki.assistant.loop.runner import run_turn
from evowiki.assistant.skills import CORE, library
from evowiki.contracts.harness_pack import HarnessPack
from evowiki.conversation.session import MemorySessionStore
from evowiki.forge.run import RequestArgs
from evowiki.llm.chat import ChatTurn, ToolCall
from evowiki.llm.gateway import Gateway
from evowiki.llm.log import CallLog
from evowiki.llm.models import GatewayConfig, ModelRef
from evowiki.llm.scripted import ScriptedChatProvider
from tests.assistant.fakes import INFO, Data, FakeTool, Ids
from tests.assistant.memory_ledger import MemoryLedger, RecordingExecutor

REF = ModelRef(provider="scripted", model="m")
CFG = GatewayConfig(generator=REF, verifier=REF, allow_single_provider=True)


class _SpecTool:
    def __init__(self, spec_obj: ToolSpec, reply: str = "ok"):
        self.spec = spec_obj
        self._reply = reply
        self.calls: list[dict[str, Any]] = []

    def run(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        self.calls.append(dict(args))
        return ToolResult(content=self._reply)


class _NestedItem(BaseModel):
    title: str = Field(description="条目标题")
    kind: Literal["a", "b"] = "a"


class _TitleModel(BaseModel):
    title: str = Field(description="主标题")
    items: list[_NestedItem] = Field(default_factory=list)
    mode: Literal["fast", "full"] = "fast"


def test_strip_schema_titles_removes_metadata_but_preserves_property_named_title():
    raw = _TitleModel.model_json_schema()
    assert "title" in raw  # Pydantic emits top-level metadata title
    stripped = strip_schema_titles(raw)
    assert "title" not in stripped
    # Property literally named "title" MUST survive!
    assert "title" in stripped["properties"]
    assert stripped["properties"]["title"]["type"] == "string"
    assert "title" not in stripped["properties"]["title"]
    # Nested $defs preserves property named "title", enums, $ref, required
    assert "$defs" in stripped
    nested = stripped["$defs"]["_NestedItem"]
    assert "title" not in nested
    assert "title" in nested["properties"]
    assert nested["properties"]["kind"]["enum"] == ["a", "b"]
    assert nested["required"] == ["title"]
    assert stripped["required"] == ["title"]
    # RequestArgs (forge) also keeps its `title` property
    req_schema = strip_schema_titles(RequestArgs.model_json_schema())
    assert "title" not in req_schema
    assert "title" in req_schema["properties"]
    assert "title" in req_schema["required"]


def test_spec_strips_metadata_titles_automatically():
    ts = spec("sample_tool", "desc", _TitleModel, "read")
    assert "title" not in ts.parameters
    assert "title" in ts.parameters["properties"]
    assert "title" not in ts.parameters["properties"]["title"]


def test_cold_tools_moved_out_of_core_and_into_loadable_skills():
    cold_seven = {
        "pause_goal", "set_deadline", "set_goal_limits",
        "postpone_reviews", "mark_known",
        "report_problem", "read_usage",
    }
    assert cold_seven.isdisjoint(CORE)
    assert {LOAD_SKILL, READ_REF, CALL_TOOL} <= set(CORE)
    lib = library()
    assert {"pause_goal", "set_deadline", "set_goal_limits"} <= set(lib.get("plan-goal").tools)
    assert {"postpone_reviews", "mark_known"} <= set(lib.get("assess").tools)
    assert {"report_problem", "read_usage"} <= set(lib.get("settings").tools)
    assert "read_memory" in CORE  # G5.C wired read_memory into CORE (18 hot + 3 meta = 21)
    assert len(CORE) == 21


def test_decode_call_tool_args_handles_arguments_legacy_args_conflict_and_recursion():
    assert decode_call_tool_args({"name": "pause_goal", "arguments": {"goal_id": "g1"}}) == (
        "pause_goal", {"goal_id": "g1"},
    )
    assert decode_call_tool_args({"name": "pause_goal", "arguments": '{"goal_id": "g1"}'}) == (
        "pause_goal", {"goal_id": "g1"},
    )
    assert decode_call_tool_args({"name": "pause_goal", "args": {"goal_id": "g1"}}) == (
        "pause_goal", {"goal_id": "g1"},
    )
    # Identical arguments + args is accepted
    assert decode_call_tool_args({
        "name": "pause_goal", "arguments": {"goal_id": "g1"}, "args": {"goal_id": "g1"},
    }) == ("pause_goal", {"goal_id": "g1"})
    # Different arguments + args MUST be rejected
    conflict = decode_call_tool_args({
        "name": "pause_goal", "arguments": {"goal_id": "g1"}, "args": {"goal_id": "g2"},
    })
    assert isinstance(conflict, ToolResult) and conflict.error
    # Recursive call_tool MUST be rejected
    rec = decode_call_tool_args({"name": "call_tool", "arguments": {"name": "read_page"}})
    assert isinstance(rec, ToolResult) and rec.error and "递归" in rec.content
    # Bad JSON string rejected
    bad_json = decode_call_tool_args({"name": "pause_goal", "arguments": "{not-json"})
    assert isinstance(bad_json, ToolResult) and bad_json.error


def test_load_skill_and_read_ref_append_compact_cold_tool_signatures():
    lib = library()
    act = Activation(lib)
    pause_tool = _SpecTool(
        ToolSpec(
            name="pause_goal", description="暂停或恢复学习目标", effect="propose",
            category="action", acts=True,
            parameters={
                "type": "object",
                "properties": {"goal_id": {"type": "string"}, "paused": {"type": "boolean"}},
                "required": ["goal_id", "paused"],
            },
        ),
    )
    load_t = LoadSkillTool(lambda: act, tool_lookup=lambda n: pause_tool if n == "pause_goal" else None)
    res = load_t.run({"skills": ["plan-goal"]}, ToolContext(user_id="u1", session_id="s1"))
    assert res.error is None
    assert "call_tool(name, arguments)" in res.content
    assert "- pause_goal：暂停或恢复学习目标\n  - goal_id（必填，文字）\n  - paused（必填，true / false）" in res.content

    read_graph_tool = _SpecTool(
        ToolSpec(
            name="read_graph", description="查看概念图谱", effect="read", category="read",
            parameters={"type": "object", "properties": {"node": {"type": "string"}}},
        ),
    )
    ref_t = ReadRefTool(lambda: act, tool_lookup=lambda n: read_graph_tool if n == "read_graph" else None)
    rres = ref_t.run({"path": "edit-wiki/graph"}, ToolContext(user_id="u1", session_id="s1"))
    assert rres.error is None
    assert "- read_graph：查看概念图谱\n  - node（文字）" in rres.content


class _ColdActionTool:
    def __init__(self, ledger: MemoryLedger, name: str = "pause_goal", kind: str = "goal_pause"):
        self.ledger = ledger
        self.kind = kind
        self.calls: list[dict[str, Any]] = []
        self.spec = ToolSpec(
            name=name, description=f"{name} 工具", effect="propose", category="action", acts=True,
            parameters={
                "type": "object",
                "properties": {"goal_id": {"type": "string"}, "why": {"type": "string"}},
                "required": ["goal_id"],
            },
        )

    def run(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        self.calls.append(dict(args))
        row = self.ledger.propose(
            ctx.user_id, kind=self.kind, scope="goal", source="assistant",
            summary="暂停目标", why=str(args.get("why", "")),
            content={"confirm": True, "goal_id": args["goal_id"]},
            key=f"k_{len(self.ledger.rows)}", level="ask",
        )
        return ToolResult(
            content=f"已生成草稿（{row.action_id}）",
            action=ActionCard(action_id=row.action_id, kind=self.kind, title="暂停目标",
                              status="proposed", confirm=True),
        )


class _PausingAskTool:
    def __init__(self, name: str = "ask_rough"):
        self.spec = ToolSpec(
            name=name, description="发起摸底", effect="propose", category="action",
            acts=True, pauses=True,
            parameters={"type": "object", "properties": {"draft_id": {"type": "string"}},
                        "required": ["draft_id"]},
        )
        self.resumed_calls: list[dict[str, Any]] = []

    def run(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        return ToolResult(
            content="等待摸底回答",
            pause=Pause(kind="choice", payload={"question": "这些概念熟悉吗？", "options": ["会", "不会"]}),
        )

    def resume(self, args: dict[str, Any], ctx: ToolContext, pause: Pause, reply: Any) -> ToolResult:
        self.resumed_calls.append({"args": args, "reply": reply})
        return ToolResult(content="已记录摸底结果")


def _make_scripted_turn(tmp_path, script_turns, turn_tools, *, ledger=None, pack=None):
    it = iter(script_turns)
    prov = ScriptedChatProvider("scripted", lambda _m, _r: next(it))
    gw = Gateway(
        CFG, CallLog(tmp_path / "calls.jsonl"), mode="record", providers={"scripted": prov},
        harness=(lambda _u: pack) if pack is not None else None,
    )
    store = MemorySessionStore()
    store.create(INFO)
    deps = TurnDeps(
        gateway=gw, tools=turn_tools, store=store, data=Data(),
        new_id=Ids(), clock=lambda: INFO.created_at, ledger=ledger,
    )
    return deps, prov, store


def test_call_tool_pre_resolves_target_enforces_skill_gate_durable_step_and_checked_tool(
    tmp_path, monkeypatch,
):
    ledger = MemoryLedger(executors={"goal_pause": RecordingExecutor()})
    pause_tool = _ColdActionTool(ledger, "pause_goal", "goal_pause")
    read_tool = FakeTool("read_page", "read", ToolResult(content="正文内容"))

    recorded_steps: list[str] = []
    real_step = durable.step

    def spy_step(name, fn):
        recorded_steps.append(name)
        return real_step(name, fn)

    monkeypatch.setattr(durable, "step", spy_step)

    # 1. Calling unloaded cold tool via call_tool -> refused BEFORE execution
    # 2. Load plan-goal skill
    # 3. Call pause_goal via call_tool with leaked internal tool name -> CheckedTool rejects!
    # 4. Call pause_goal via call_tool with clean text -> executes ONCE, durable step = tool:pause_goal,
    #    binds PendingOp, and calls hot tool read_page via call_tool too.
    script = [
        ChatTurn(tool_calls=(ToolCall(id="c1", name=CALL_TOOL, args={
            "name": "pause_goal", "arguments": {"goal_id": "g1"},
        }),)),
        ChatTurn(tool_calls=(ToolCall(id="c2", name=LOAD_SKILL, args={"skills": ["plan-goal"]}),)),
        ChatTurn(tool_calls=(ToolCall(id="c3", name=CALL_TOOL, args={
            "name": "pause_goal", "arguments": {"goal_id": "g1", "why": "用了 read_page 工具"},
        }),)),
        ChatTurn(tool_calls=(ToolCall(id="c4", name=CALL_TOOL, args={
            "name": "pause_goal", "arguments": {"goal_id": "g1", "why": "先休息一周"},
        }),)),
        ChatTurn(tool_calls=(ToolCall(id="c5", name=CALL_TOOL, args={
            "name": "read_page", "arguments": {"page_id": "p1"},
        }),)),
        ChatTurn(text="已为你准备好暂停草稿，点击卡片或回「好」即可确认。"),
    ]
    deps, prov, store = _make_scripted_turn(tmp_path, script, [read_tool, pause_tool], ledger=ledger)
    with durable.virtual_workflow("wf-g41-resolve"):
        events = list(run_turn(deps, INFO, MessageIn(text="帮我暂停这个目标")))
    assert events[-1].type == "done"

    # Exactly 1 actual execution of pause_goal (c1 blocked by skill gate, c3 blocked by CheckedTool!)
    assert len(pause_tool.calls) == 1
    assert pause_tool.calls[0] == {"goal_id": "g1", "why": "先休息一周"}

    # Durable step names used effective_name ("tool:pause_goal", "tool:read_page"), NOT "tool:call_tool"
    tool_steps = [s for s in recorded_steps if s.startswith("tool:")]
    assert "tool:call_tool" not in tool_steps
    assert "tool:pause_goal" in tool_steps
    assert "tool:read_page" in tool_steps

    # Outer call_ids preserved in provider tool_result messages
    last_req = prov.chat_calls[-1]
    tool_msg_ids = [m.tool_call_id for m in last_req.messages if m.role == "tool"]
    assert tool_msg_ids == ["c1", "c2", "c3", "c4", "c5"]

    # Session log audited effective names and bound PendingOp!
    tool_logs = [e.payload for e in store.entries(INFO.session_id) if e.type == "tool"]
    assert [(t["name"], t["ok"]) for t in tool_logs] == [
        ("call_tool", False),
        ("load_skill", True),
        ("pause_goal", False),
        ("pause_goal", True),
        ("read_page", True),
    ]
    answer = [e.payload for e in store.entries(INFO.session_id) if e.type == "assistant"][-1]
    assert answer["tool_calls"] == 5  # counted once per call, never double-counted
    assert len(answer.get("pending_ops") or []) == 1


def test_call_tool_respects_h3_disable_and_pausing_resume(tmp_path):
    ledger = MemoryLedger()
    pause_tool = _ColdActionTool(ledger, "pause_goal", "goal_pause")
    ask_tool = _PausingAskTool("ask_rough")

    # H3 disables pause_goal: calling it through call_tool MUST be refused even after load_skill
    pack = HarnessPack(1, {"H3.assistant.pause_goal": False})
    script = [
        ChatTurn(tool_calls=(ToolCall(id="h1", name=LOAD_SKILL, args={"skills": ["plan-goal"]}),)),
        ChatTurn(tool_calls=(ToolCall(id="h2", name=CALL_TOOL, args={
            "name": "pause_goal", "arguments": {"goal_id": "g1"},
        }),)),
        ChatTurn(text="该操作当前未启用。"),
    ]
    deps, _prov, _store = _make_scripted_turn(
        tmp_path, script, [pause_tool, ask_tool], ledger=ledger, pack=pack,
    )
    events = list(run_turn(deps, INFO, MessageIn(text="暂停目标")))
    assert events[-1].type == "done"
    assert pause_tool.calls == []

    # Pausing tool via call_tool pauses cleanly with outer call_id + effective tool name, and resumes ONCE
    script2 = [
        ChatTurn(tool_calls=(ToolCall(id="p0", name=LOAD_SKILL, args={"skills": ["plan-goal"]}),)),
        ChatTurn(tool_calls=(ToolCall(id="p1", name=CALL_TOOL, args={
            "name": "ask_rough", "arguments": {"draft_id": "d1"},
        }),)),
        ChatTurn(text="好的，我们从第一节开始。"),
    ]
    deps2, _prov2, _store2 = _make_scripted_turn(tmp_path, script2, [pause_tool, ask_tool], ledger=ledger)
    ev_pause = list(run_turn(deps2, INFO, MessageIn(text="开始摸底")))
    asks = [e for e in ev_pause if e.type == "ask"]
    assert len(asks) == 1 and asks[0].call_id == "p1"
    # Resume with user reply
    ev_res = list(run_turn(deps2, INFO, MessageIn(text="会")))
    assert ev_res[-1].type == "done"
    assert len(ask_tool.resumed_calls) == 1
    assert ask_tool.resumed_calls[0]["args"] == {"draft_id": "d1"}


def test_call_tool_explicitly_reports_builtin_vs_forge_name_conflict(tmp_path):
    """If a target exists in BOTH built-in tools and forge.reachable, refuse with explicit conflict."""
    ledger = MemoryLedger()
    pause_tool = _ColdActionTool(ledger, "pause_goal", "goal_pause")

    class _FakeForgeCall:
        def __init__(self):
            self.spec = UnifiedCallTool().spec
            self.run_ = type("R", (), {"reachable": {"pause_goal": object()}, "title": lambda _s, n: n})()
            self.port = object()

        def run(self, args, ctx):
            raise AssertionError("must not run on conflict")

    script = [
        ChatTurn(tool_calls=(ToolCall(id="x1", name=CALL_TOOL, args={
            "name": "pause_goal", "arguments": {"goal_id": "g1"},
        }),)),
        ChatTurn(text="检测到冲突，未执行。"),
    ]
    deps, prov, _store = _make_scripted_turn(
        tmp_path, script, [pause_tool, _FakeForgeCall()], ledger=ledger,
    )
    events = list(run_turn(deps, INFO, MessageIn(text="暂停")))
    assert events[-1].type == "done"
    # Only ONE call_tool in offered tools (deduplicated)
    offered_names = [t.name for t in prov.chat_calls[0].tools]
    assert offered_names.count(CALL_TOOL) == 1
    # Conflict reported and neither side executed
    assert pause_tool.calls == []
    tool_msgs = [m for m in prov.chat_calls[-1].messages if m.role == "tool"]
    assert len(tool_msgs) == 1 and tool_msgs[0].is_error and "冲突" in tool_msgs[0].text
