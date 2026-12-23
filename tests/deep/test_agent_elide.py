"""G4.2 static-epoch cache tests for the deep page writer:
- No legacy WRITER_ELIDE / _elide exists on `deep.agent`.
- `_parallel_sections` preserves the full `request.tools` shared read-only prefix and rejects
  any tool call other than `write_section` for the worker's own `section_id`."""

from unittest.mock import MagicMock

from evowiki.agent.tools import ToolContext, ToolResult, ToolSpec
from evowiki.deep import agent
from evowiki.deep.agent import _parallel_sections
from evowiki.deep.tools import Workspace
from evowiki.llm.chat import ChatMessage, ChatRequest, ChatTurn, ToolCall, ToolDef
from evowiki.llm.models import LLMCall
from tests.deep.test_series_prompt import _page


def test_legacy_writer_elide_is_removed():
    assert not hasattr(agent, "WRITER_ELIDE")
    assert not hasattr(agent, "_elide")


def test_parallel_sections_shares_full_tool_prefix_and_rejects_out_of_scope_calls():
    ws = Workspace(_page("p1", "测试页", ("c1",), ("c1",)))
    ws.outline = [{"section_id": "s1", "heading": "一", "role": "teach"},
                  {"section_id": "s2", "heading": "二", "role": "teach"}]

    written: list[dict] = []

    class _WriteSec:
        spec = ToolSpec(name="write_section", description="写段", effect="propose",
                        parameters={"type": "object", "properties": {"section_id": {"type": "string"}}})

        def run(self, args, ctx):
            written.append(dict(args))
            return ToolResult(content=f"已写 {args['section_id']}")

    class _Finish:
        spec = ToolSpec(name="finish", description="完成", effect="propose",
                        parameters={"type": "object", "properties": {}})

        def run(self, args, ctx):
            raise AssertionError("finish must never execute inside _parallel_sections")

    seen_requests: list[ChatRequest] = []

    class _FakeGw:
        def converse(self, role, req, *, account=None):
            seen_requests.append(req)
            sid = "s1" if " s1" in req.messages[-1].text else "s2"
            if sid == "s1":
                # Model tries to call finish AND wrong section_id -> both rejected, only valid s1 kept
                turn = ChatTurn(tool_calls=(
                    ToolCall(id="bad1", name="finish", args={}),
                    ToolCall(id="bad2", name="write_section", args={"section_id": "s2", "body": "wrong"}),
                    ToolCall(id="ok1", name="write_section", args={"section_id": "s1", "body": "正文1"}),
                ))
            else:
                # Model only calls forbidden tool `finish` -> rejected, nothing published for s2
                turn = ChatTurn(tool_calls=(ToolCall(id="bad3", name="finish", args={}),))
            call = MagicMock(spec=LLMCall)
            return turn, call

    defs = (
        ToolDef(name="read_page", description="读页", parameters={"type": "object"}),
        ToolDef(name="write_section", description="写段", parameters={"type": "object"}),
        ToolDef(name="finish", description="完成", parameters={"type": "object"}),
    )
    base_req = ChatRequest(
        purpose="deep.write", prompt_version="v1", subject="p1", system="SYS",
        messages=(ChatMessage(role="user", text="写这页"),), tools=defs,
    )
    calls: list[LLMCall] = []
    out = _parallel_sections(
        ws, _FakeGw(), None, base_req, [_WriteSec(), _Finish()],
        ToolContext(user_id="u1", session_id="refine:p1", page_id="p1"),
        {"s1", "s2"}, calls, cancel=None,
    )
    assert len(seen_requests) == 2
    # Both parallel branches MUST keep the exact full tool list & shared prefix (no cache bust!)
    for req in seen_requests:
        assert req.tools == defs
        assert req.messages[:1] == base_req.messages
    assert written == [{"section_id": "s1", "body": "正文1"}]
    assert "已写 s1" in out
