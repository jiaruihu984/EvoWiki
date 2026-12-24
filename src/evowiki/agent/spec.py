"""What differs between agents that share one model/tool loop (`agent.loop.run_loop`): the limits,
how a request is built from the state, and a few hooks. Everything else is the loop's."""

from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from typing import Literal

from evowiki.agent.tools import Tool, ToolResult
from evowiki.agent.trace import NO_TRACE, TraceSink
from evowiki.llm.chat import ChatMessage, ChatRequest, ToolCall

CapPolicy = Literal["force_answer", "stop", "force_submit"]


@dataclass(frozen=True)
class LoopLimits:
    max_tool_calls: int
    on_cap: CapPolicy                 # assistant: force_answer; deep: stop; planner: force_submit
    text_is_answer: bool              # assistant: a reply without tool calls is the answer; deep: nudge
    max_nudges: int = 0               # deep 2: replies without tool calls re-prompted with nudge_text
    nudge_text: str = ""
    max_truncated: int = 0            # deep 1: replies cut at max_tokens retried (state.truncated += 1)
    truncated_text: str = ""          # appended as a user message before such a retry (never an edit
                                      # of the system prompt or earlier messages: the cached prefix stays)
    tool_error_max: int = 12000       # chars of a tool exception shown to the model (deep 2000)
    refused_text: str = "本轮工具次数用完了。"
    max_tool_result_chars: int = 0    # >0: bound oversized tool results BEFORE first insertion (never rewrite later)
    submit_tool: str = ""             # on_cap == "force_submit": tool name reserved for the final slot
    submit_only_text: str = "调研次数已用完，请立即调用 {tool} 提交最终结果。"


@dataclass(frozen=True)
class RequestState:
    messages: tuple[ChatMessage, ...]          # strictly append-only within an epoch
    tool_choice: Literal["auto", "none"]
    turn: int                                  # 1-based model-call count of this loop
    truncated: int                             # truncated replies retried so far


AfterTool = Callable[[ToolCall, Tool | None, ToolResult], tuple[ToolResult, Sequence[object]]]


@dataclass(frozen=True)
class ResolvedCall:
    """Pre-execution resolution of a proxy call (such as `call_tool`) to its concrete target.

    `effective_call` keeps the outer wire `id` for provider message pairing while replacing `name`
    and `args` with the real target tool name and decoded arguments so events, permission checks,
    `durable.step(f"tool:{effective_name}")`, `after_tool`, pause/resume, trace and tool counts
    behave identically to a direct call."""
    effective_call: ToolCall
    tool: Tool | None
    durable_step: str | None = None
    check_allowed: bool = True
    allowed_override: Callable[[str], bool] | None = None


@dataclass
class AgentSpec:
    name: str
    tools: Sequence[Tool]
    limits: LoopLimits
    request: Callable[[RequestState], ChatRequest]
    finished: Callable[[], bool] = field(default=lambda: False)   # checked after each tool batch
    cancelled: Callable[[], bool] = field(default=lambda: False)  # checked before model calls and tools
    after_tool: AfterTool | None = None        # may replace the result and add events to yield
    # the request as the gateway sends it (`Gateway.as_sent`: the user's guidance applied); the
    # loop sends and traces this one
    sent: Callable[[ChatRequest], ChatRequest] = field(default=lambda r: r)
    trace: TraceSink = NO_TRACE                # gets every model and tool step of a run ...
    run_id: str = ""                           # ... with this id ("" = not traced); the caller
                                               # starts and finishes the run (agent/trace.py)
    # what a read / network tool brings back (pages, materials, web text) is fenced as material,
    # never the user's words: the agents that read the learner's material
    fence_reads: bool = False
    # read tools whose results are the system's own rules, never material (load_skill / read_ref)
    unfenced: frozenset[str] = frozenset()
    # the execution gate (stage 3, B2.3 (c)): a tool not currently authorized is refused
    # (`not_loaded`) and never runs. None = every tool in `tools` may run (the writer, the hooks)
    allowed: Callable[[str], bool] | None = None
    # what a refused (not loaded) call says, by tool name: what to load first
    not_loaded: Callable[[str], str] = field(
        default=lambda name: f"{name} 还没载入：先用 load_skill 载入它所在的技能")
    # Stop after this many successive attempts at the named tool return the same error; "*" = any
    # tool: that many tool calls in a row, of one tool, returning the same error. Each rule counts
    # by itself: under ("finish", 3) the calls between two finishes do not start its count again.
    stop_on_repeated_error: tuple[tuple[str, int], ...] = ()
    # Pre-execution proxy resolver (`call_tool`): resolves target name/args/tool BEFORE
    # ToolStarted, permission checks, or `durable.step`. Return None to execute `tc` as-is.
    resolve_call: Callable[[ToolCall], ResolvedCall | ToolResult | None] | None = None
    # Pre-request context-window ceiling: checked BEFORE sending; only triggers explicit
    # epoch rollover at a complete tool-interaction boundary when exceeded.
    max_context_tokens: int | None = None
    on_epoch_rollover: Callable[[Sequence[ChatMessage]], Sequence[ChatMessage] | None] | None = None
