"""The model <-> tools loop both agents run on (the page writer's `write_round`, the reading
assistant's `run_turn`): one request per model call, tool results back to the model, until the
model answers, a tool says it is finished, or the tool cap is reached. What differs between the
agents is in the `AgentSpec`; the loop streams `ToolStarted` / `ToolFinished` (and whatever the
spec's `after_tool` adds) and returns a `LoopResult`. Nothing here persists by itself: inside a
durable workflow (the page writer in the service) the read / action tools run as recorded steps
(`agent.durable`), outside one they are plain calls. With a `spec.run_id` the spec's trace sink gets
every model call (a failed one too) and every tool result, numbered in the order they happened.

`first`: tool calls the caller makes itself before the first model call (no routing decision by the
model: the reading assistant's learn_goal turn runs new_goal). They run exactly like the model's
calls (events, durable step, `after_tool`, trace, the tool count); a result with an error stops the
run (`FirstToolRefused`). Their results reach the model as text appended to the last (user)
message, `first_note(call, result)` each, not as a tool-call history: no model made those calls,
and a provider that signs its own tool calls (Anthropic thinking, DeepSeek reasoning) would refuse
an unsigned one. A `first` call may pause (the diagnosis's 摸底 grid): the run ends on its card with
no model call; when his next message resumes it the tool's `resume` result reaches the model the
same way (`first_note`), since no placeholder exists for a call no model made.

Hardening copied from DeepTutor (HKUDS/DeepTutor, Apache-2.0, agents/loop/agent_loop.py):
- a model call cut by a cancellation (`RequestCancelled`: the spec's `cancelled`, or the gateway's
  DBOS workflow check) is `Cancelled`, never retried;
- a model call that already streamed text the learner saw is never retried (the gateway's
  `converse`; here: a truncated reply with `partial_text` is not re-asked, it fails visibly);
- a pausing tool (`ToolSpec.pauses`, e.g. ask_user) ends the run on its question (DeepTutor's
  `pause_for_user`, without its wait): the loop yields `Paused`, runs the rest of that batch, and
  returns stop "paused" with `LoopResult.paused` and the messages so far, the paused call's result
  an empty placeholder (`PLACEHOLDER`). Nothing waits: the caller stores them, and the learner's
  next message resumes the run (`run_loop(resume=Resume(...))` over those messages): the tool's
  `resume(args, ctx, pause, reply)` runs first, as a recorded step, its result fills the
  placeholder (the call's result, in protocol) and the run goes on. One question per batch: a
  second pausing call in it is refused (`ONE_QUESTION`); a pause from a tool that does not
  declare `pauses` / has no `resume` fails closed (`PauseUnavailable`)."""

import logging
from collections.abc import Callable, Generator, Sequence
from dataclasses import dataclass
from typing import Any, Literal

from evowiki.agent import durable
from evowiki.agent.errors import Cancelled, FirstToolRefused, PauseUnavailable, ToolLimitExceeded
from evowiki.agent.spec import AgentSpec, RequestState, ResolvedCall
from evowiki.agent.tool_helpers import clip
from evowiki.agent.tools import Pause, PausingTool, Reply, Tool, ToolContext, ToolResult
from evowiki.contracts.fence import fence
from evowiki.llm import run_context
from evowiki.llm.chat import ChatMessage, ChatRequest, ChatTurn, ToolCall
from evowiki.llm.deadline import RequestCancelled, cancel_scope
from evowiki.llm.gateway import ProviderOutputError
from evowiki.llm.models import LLMCall
from evowiki.llm.usage import BudgetExceededError

log = logging.getLogger(__name__)

StopReason = Literal[
    "answered", "finished", "tool_cap", "no_tool_calls", "paused", "repeated_error",
    "context_overflow",
]
# the paused call's result until the learner's next message resumes the run (never sent)
PLACEHOLDER = ""
# model-facing: a second pausing call in the batch that already asked
ONE_QUESTION = "一次只问一个问题：先等他回答上一个。"
UNPARSED_ARGS = "这次工具调用的参数不是合法 JSON（字符串要加引号），没有执行，改好后重新调用。你写的是：{raw}"
UNPARSED_SHOWN = 300
CONTEXT_OVERFLOW_TEXT = (
    "当前输入或单轮上下文超过了模型窗口上限，未发送请求。"
    "请缩短本条消息、拆分内容或减少附带材料后重试。"
)


@dataclass(frozen=True)
class ToolStarted:
    call_id: str
    name: str
    effect: str | None
    args: dict[str, Any]


@dataclass(frozen=True)
class ToolFinished:
    call_id: str
    name: str
    effect: str | None
    result: ToolResult


@dataclass(frozen=True)
class Paused:
    """A pausing tool asked the learner: the run ends after this batch (stop "paused")."""
    call: ToolCall
    pause: Pause


@dataclass(frozen=True)
class Resume:
    """Go on with a paused run: its call, its pause and the learner's next message. The messages
    given to `run_loop` are the paused run's, with the call's `PLACEHOLDER` result."""
    call: ToolCall
    pause: Pause
    reply: Reply


@dataclass(frozen=True)
class LoopResult:
    stop: StopReason
    text: str                                  # repeated_error: the tool's error, else the last reply text
    calls: tuple[LLMCall, ...]
    tool_calls: int                            # tools executed (refused ones not counted)
    messages: tuple[ChatMessage, ...]          # append-only epoch history
    paused: Paused | None = None               # stop == "paused": the question that ended the run


Converse = Callable[[ChatRequest], tuple[ChatTurn, LLMCall]]


def run_tool(tool: Tool, args: dict[str, Any], ctx: ToolContext, error_max: int) -> ToolResult:
    try:
        return tool.run(args, ctx)
    except RequestCancelled as exc:
        raise Cancelled("cancelled") from exc
    except (BudgetExceededError, Cancelled):
        raise
    except Exception as exc:  # noqa: BLE001 - a tool failure goes back to the model
        return ToolResult(content=f"工具出错：{exc}"[:error_max], error=str(exc))


def _framed(tool: Tool | None, result: ToolResult) -> str:
    """A tool result as the model reads it, in an agent with `fence_reads`: what a read-tier
    tool brings back (pages, materials, web text) is fenced as material, and so is what a tool that
    writes the in-memory draft says (it quotes the draft and drawn or found material); an action's own report
    (add_source's too, though it fetches: tier direct) and an error are the system's and stay
    plain."""
    # a pausing tool's result carries the learner's reply
    if tool is None or result.error is not None or tool.spec.pauses:
        return result.content
    if tool.spec.tier != "read" and not tool.spec.tier == tool.spec.category == "draft":
        return result.content
    return fence(result.content)


def _signed(value: object) -> bool:
    if isinstance(value, dict):
        return ("thought_signature" in value or "thoughtSignature" in value
                or value.get("type") in ("thinking", "redacted_thinking")
                or any(_signed(v) for v in value.values()))
    return isinstance(value, (tuple, list)) and any(_signed(v) for v in value)


def _estimate_tokens(messages: Sequence[ChatMessage]) -> int:
    """Fast conservative token estimate for pre-request context-window checks."""
    total = 0
    for m in messages:
        chars = len(m.text) + sum(len(str(c.args)) + len(c.name) for c in m.tool_calls)
        for p in m.parts:
            if p.kind in ("doc", "text"):
                chars += len(p.text)
            elif p.kind == "image":
                total += 1600
        total += max(1, (chars * 2) // 3)
    return total


def _complete_boundary_indices(messages: Sequence[ChatMessage]) -> list[int]:
    """Return message indices where a new complete interaction starts (a `user` message that is
    not splitting an assistant `tool_calls` message from its `tool` responses)."""
    starts: list[int] = []
    pending_tool_ids: set[str] = set()
    for i, m in enumerate(messages):
        if m.role == "user" and not pending_tool_ids:
            starts.append(i)
        elif m.role == "assistant" and m.tool_calls:
            pending_tool_ids.update(c.id for c in m.tool_calls)
        elif m.role == "tool" and m.tool_call_id:
            pending_tool_ids.discard(m.tool_call_id)
    return starts


def _rollover_epoch(msgs: list[ChatMessage], spec: AgentSpec) -> bool:
    """Explicit epoch rollover when estimated tokens exceed `spec.max_context_tokens`.

    Never mutates messages within an epoch below the ceiling; when over ceiling, rolls over ONLY
    at a complete interaction boundary so tool_use/tool_result pairs are never split.
    Returns True if `msgs` fits within the ceiling, or False when no safe boundary can bring it
    within budget (caller must stop cleanly instead of sending an oversized request)."""
    cap = spec.max_context_tokens
    if cap is None or cap <= 0 or _estimate_tokens(msgs) <= cap:
        return True
    if spec.on_epoch_rollover is not None:
        rolled = spec.on_epoch_rollover(tuple(msgs))
        if rolled is not None:
            candidate = list(rolled)
            if _estimate_tokens(candidate) <= cap:
                msgs[:] = candidate
                return True
    starts = _complete_boundary_indices(msgs)
    # Try dropping oldest complete user-turn prefixes while keeping the latest turn intact.
    for cut in starts[1:]:
        candidate = msgs[cut:]
        if _estimate_tokens(candidate) <= cap:
            # New epoch: clear stale provider echo blocks that referenced dropped prefix.
            msgs[:] = [
                m.model_copy(update={"echo": None}) if m.echo else m
                for m in candidate
            ]
            return True
    return False


FirstNote = Callable[[ToolCall, ToolResult], str]


def run_loop(spec: AgentSpec, converse: Converse, ctx: ToolContext,
             messages: Sequence[ChatMessage], *, first: Sequence[ToolCall] = (),
             first_note: FirstNote | None = None,
             resume: Resume | None = None) -> Generator[object, None, LoopResult]:
    limits = spec.limits
    by_name = {t.spec.name: t for t in spec.tools}
    msgs = list(messages)
    calls: list[LLMCall] = []
    executed = nudges = turns = truncated = 0
    submit_refusal_turns = 0         # consecutive turns ignoring force_submit's reserved final slot
    # by rule of `stop_on_repeated_error`: (tool, error) of the last counted attempt, how many in a row
    repeats: dict[str, tuple[tuple[str, str] | None, int]] = {}
    traced = spec.run_id != ""
    seq = 0                          # the run's step number: model and tool steps in one order

    # the run as the current one (llm/run_context.py) while a model call or a tool runs, never
    # across a yield: JSON calls made inside are appended to it, numbered with the loop's steps
    bound = run_context.loop_run(spec.run_id, ctx.user_id, spec.name, spec.trace)

    def step() -> int:
        nonlocal seq
        if bound is not None:
            return bound.next_seq()
        seq += 1
        return seq

    paused: list[Paused] = []        # the question that ends the run (one per run)

    def check_cancelled() -> None:
        # Read live, not recorded: a replay can only stop earlier than the run it recovers (the
        # stop came after the crash), never go on past a stop that ended the original.
        if spec.cancelled():
            raise Cancelled("cancelled")

    def result_of(stop: StopReason, text: str) -> LoopResult:
        return LoopResult(stop, text, tuple(calls), executed, tuple(msgs),
                          paused[0] if paused else None)

    def recorded(tool: Tool, name: str, run: Callable[[], ToolResult]) -> ToolResult:
        if tool.spec.category in ("read", "action") and durable.in_workflow():
            # recorded: a replay returns what the tool read / did, never runs it again
            def once() -> dict:
                with cancel_scope(spec.cancelled), run_context.binding(bound):
                    return run().model_dump(mode="json")
            return ToolResult.model_validate(durable.step(name, once))
        # the spec's cancel also reaches what the tool waits for (a model call of its own, a
        # workflow it started: `durable.result_of`), not only the loop's next model call
        with cancel_scope(spec.cancelled), run_context.binding(bound):
            return run()

    def pausing(tool: Tool | None, name: str) -> PausingTool:
        if tool is None or not tool.spec.pauses or not hasattr(tool, "resume"):
            raise PauseUnavailable(name)
        return tool  # type: ignore[return-value]

    def finish(tc: ToolCall, tool: Tool | None, result: ToolResult
               ) -> Generator[object, None, ToolResult]:
        """A call's result: its event, `after_tool`, the trace, the count."""
        nonlocal executed
        yield ToolFinished(tc.id, tc.name, tool.spec.effect if tool is not None else None, result)
        if spec.after_tool is not None:
            result, extra = spec.after_tool(tc, tool, result)
            yield from extra
        if traced:
            spec.trace.tool(spec.run_id, step(), tc.id, tc.name, tc.args, result)
        executed += 1
        return result

    def execute(tc: ToolCall) -> Generator[object, None, tuple[ToolCall, Tool | None, ToolResult]]:
        """One tool call: pre-resolves proxy calls (e.g. `call_tool`) before ToolStarted,
        permission checks, or `durable.step`, then runs the tool, `after_tool`, trace and count. A
        question to the learner (a pausing tool's `pause`) is `Paused` instead of finished: traced
        and counted, no `after_tool` (the caller shows and keeps it)."""
        nonlocal executed
        check_cancelled()
        eff_tc = tc
        tool = by_name.get(tc.name)
        step_name = f"tool:{tc.name}"
        allowed_fn = spec.allowed
        check_allowed = True
        resolved_error: ToolResult | None = None
        if tc.unparsed is None and spec.resolve_call is not None:
            resolved = spec.resolve_call(tc)
            if isinstance(resolved, ToolResult):
                resolved_error = resolved
            elif isinstance(resolved, ResolvedCall):
                eff_tc = resolved.effective_call
                tool = resolved.tool
                step_name = resolved.durable_step or f"tool:{eff_tc.name}"
                check_allowed = resolved.check_allowed
                if resolved.allowed_override is not None:
                    allowed_fn = resolved.allowed_override
        effect = tool.spec.effect if tool is not None else None
        # not offered / not loaded: nothing runs (B2.3 (c) + G4.1). The call keeps the name the model
        # sent (`call_tool`, a hidden row): it loads the tool and calls again, nothing failed for him
        not_loaded = (tc.unparsed is None and resolved_error is None and tool is not None and check_allowed
                      and allowed_fn is not None and not allowed_fn(eff_tc.name))
        wanted = eff_tc.name
        if not_loaded:
            eff_tc = tc
        yield ToolStarted(eff_tc.id, eff_tc.name, effect, eff_tc.args)
        if tc.unparsed is not None:
            result = ToolResult(content=UNPARSED_ARGS.format(raw=tc.unparsed[:UNPARSED_SHOWN]),
                                error="arguments are not JSON")
        elif resolved_error is not None:
            result = resolved_error
        elif tool is None:
            result = ToolResult(content=f"没有这个工具：{eff_tc.name}",
                                error=f"unknown tool {eff_tc.name}")
        elif not_loaded:
            result = ToolResult(content=spec.not_loaded(wanted), error=f"tool not loaded {wanted}")
        else:
            result = recorded(tool, step_name,
                              lambda t=tool, a=eff_tc.args: run_tool(t, a, ctx,
                                                                     limits.tool_error_max))
            if result.pause is not None and result.error is None:
                pausing(tool, eff_tc.name)
                if paused:            # the batch already asked: one question at a time
                    result = ToolResult(content=ONE_QUESTION, error="a second question")
                else:
                    paused.append(Paused(eff_tc, result.pause))
                    yield paused[0]
                    if traced:
                        spec.trace.tool(spec.run_id, step(), eff_tc.id, eff_tc.name, eff_tc.args,
                                        result)
                    executed += 1
                    return eff_tc, tool, result
        result = yield from finish(eff_tc, tool, result)
        return eff_tc, tool, result

    def resumed(r: Resume) -> Generator[object]:
        """The paused call, answered by his next message: the tool's `resume` (a recorded step)
        makes its result, which fills the call's placeholder."""
        check_cancelled()
        t = pausing(by_name.get(r.call.name), r.call.name)
        at = next((i for i in reversed(range(len(msgs)))
                   if msgs[i].role == "tool" and msgs[i].tool_call_id == r.call.id), None)
        if at is not None and msgs[at].text != PLACEHOLDER:
            at = None
        if at is None and (first_note is None or not msgs or msgs[-1].role != "user"):
            raise ValueError(f"no placeholder result for the paused call {r.call.id}")
        yield ToolStarted(r.call.id, r.call.name, t.spec.effect, r.call.args)

        def run() -> ToolResult:
            try:
                return t.resume(r.call.args, ctx.model_copy(update={"call_id": r.call.id}),
                                r.pause, r.reply)
            except RequestCancelled as exc:
                raise Cancelled("cancelled") from exc
            except (BudgetExceededError, Cancelled):
                raise
            except Exception as exc:  # noqa: BLE001 - like run_tool: back to the model
                return ToolResult(content=f"工具出错：{exc}"[:limits.tool_error_max],
                                  error=str(exc))
        result = recorded(t, f"tool:{r.call.name}.resume", run)
        result = yield from finish(r.call, t, result)
        if at is None:                # a `first` call: no call in the history to answer
            last = msgs[-1]
            msgs[-1] = last.model_copy(update={"text": "\n\n".join(
                [last.text, first_note(r.call, result)])})
            return
        text = (_framed(t, result) if spec.fence_reads and r.call.name not in spec.unfenced
                else result.content)
        msgs[at] = msgs[at].model_copy(update={"text": text, "is_error": result.error is not None})

    if first:
        if first_note is None or not msgs or msgs[-1].role != "user":
            raise ValueError("first tool calls need first_note and a last user message")
        notes = []
        for tc in first:
            eff_tc, _eff_tool, result = yield from execute(tc)
            if paused:                # the run ends on this card, no model call: his message resumes
                break
            if result.error is not None:
                check_cancelled()
                raise FirstToolRefused(eff_tc.name, result.error)
            notes.append(first_note(eff_tc, result))
        last = msgs[-1]
        msgs[-1] = last.model_copy(update={"text": "\n\n".join([last.text, *notes])})
        if paused:
            return result_of("paused", "")
    if resume is not None:
        yield from resumed(resume)

    while True:
        check_cancelled()
        turns += 1
        choice: Literal["auto", "none"] = (
            "none" if limits.on_cap == "force_answer" and executed >= limits.max_tool_calls
            else "auto")
        if not _rollover_epoch(msgs, spec):
            return result_of("context_overflow", CONTEXT_OVERFLOW_TEXT)
        # Strictly append-only within an epoch across all providers
        req = spec.sent(spec.request(RequestState(tuple(msgs), choice, turns, truncated)))
        try:
            # the spec's cancel also aborts the call in flight (llm.deadline), not only the next one
            with cancel_scope(spec.cancelled), run_context.binding(bound), run_context.own_turn():
                turn, c = converse(req)
        except Exception as exc:
            if traced:          # a failed call is a step too (no turn), then it raises or retries
                try:
                    spec.trace.model(spec.run_id, step(), req, None, None, str(exc))
                except Exception as err:      # the provider's error stays the one raised
                    log.exception("trace model step failed for run %s", spec.run_id)
                    exc.add_note(f"trace model step failed: {err}")
            if isinstance(exc, RequestCancelled):   # stopped mid-call: never retried
                raise Cancelled("cancelled") from exc
            # a reply that ran out of output tokens is retried; the note goes after the history as
            # a user message and stays there (append-only: the cached prefix and any signed
            # thinking before it are untouched). Not when it streamed text the learner saw
            # (`partial_text`): a second reply would repeat it, so it fails visibly instead
            if (not isinstance(exc, ProviderOutputError) or exc.status != "truncated"
                    or truncated >= limits.max_truncated
                    or getattr(exc, "partial_text", None)):
                raise
            truncated += 1
            if limits.truncated_text:
                msgs.append(ChatMessage(role="user", text=limits.truncated_text))
            continue
        if traced:
            spec.trace.model(spec.run_id, step(), req, turn, c.id, None)
        if bound is not None:
            bound.last_call = c          # what a tool's rejection refers to (run_context.reject)
        calls.append(c)
        if not turn.tool_calls:
            if limits.text_is_answer:
                return result_of("answered", turn.text)
            if nudges >= limits.max_nudges:
                return result_of("no_tool_calls", turn.text)
            nudges += 1
            msgs.append(ChatMessage(role="assistant", text=turn.text, echo=turn.echo))
            msgs.append(ChatMessage(role="user", text=limits.nudge_text))
            continue
        if choice == "none":
            raise ToolLimitExceeded(f"model called {len(turn.tool_calls)} tool(s) after the cap")
        if len({tc.id for tc in turn.tool_calls}) != len(turn.tool_calls):
            raise ProviderOutputError("model returned duplicate tool call IDs")
        msgs.append(ChatMessage(role="assistant", text=turn.text, tool_calls=turn.tool_calls,
                                echo=turn.echo))
        refused_non_submit_this_turn = False
        ran_any_this_turn = False
        for index, tc in enumerate(turn.tool_calls):
            if executed >= limits.max_tool_calls:
                msgs.append(ChatMessage(role="tool", tool_call_id=tc.id, is_error=True,
                                        text=limits.refused_text))
                if traced:
                    spec.trace.tool(spec.run_id, step(), tc.id, tc.name, tc.args,
                                    ToolResult(content=limits.refused_text,
                                               error="tool cap reached"))
                continue
            # G6.1 `force_submit`: reserve the final tool slot strictly for `limits.submit_tool`.
            if (limits.on_cap == "force_submit" and limits.submit_tool
                    and limits.max_tool_calls > 0
                    and executed == limits.max_tool_calls - 1
                    and not spec.finished()
                    and tc.name != limits.submit_tool):
                refused_msg = limits.submit_only_text.format(tool=limits.submit_tool)
                msgs.append(ChatMessage(role="tool", tool_call_id=tc.id, is_error=True,
                                        text=refused_msg))
                if traced:
                    spec.trace.tool(spec.run_id, step(), tc.id, tc.name, tc.args,
                                    ToolResult(content=refused_msg,
                                               error="submit tool required"))
                refused_non_submit_this_turn = True
                continue
            ran_any_this_turn = True
            eff_tc, eff_tool, result = yield from execute(tc)
            if paused and paused[0].call.id == tc.id:     # its result comes with his next message
                msgs.append(ChatMessage(role="tool", tool_call_id=tc.id, text=PLACEHOLDER))
                continue
            # Bound oversized tool results BEFORE first insertion into history (never mutate later)
            if limits.max_tool_result_chars > 0 and len(result.content) > limits.max_tool_result_chars:
                result = result.model_copy(
                    update={"content": clip(result.content, limits.max_tool_result_chars)},
                )
            text = (_framed(eff_tool, result)
                    if spec.fence_reads and eff_tc.name not in spec.unfenced else result.content)
            msgs.append(ChatMessage(role="tool", tool_call_id=tc.id, text=text, parts=result.images,
                                    is_error=result.error is not None))
            error = (eff_tc.name, result.content) if result.error is not None else None
            stuck = False
            for rule, most in spec.stop_on_repeated_error:
                if rule in ("*", eff_tc.name):
                    last, n = repeats.get(rule, (None, 0))
                    repeats[rule] = (error, n + 1 if error == last else 1)
                    stuck = stuck or (error is not None and repeats[rule][1] >= most)
            if stuck:
                msgs.extend(ChatMessage(role="tool", tool_call_id=rest.id, is_error=True,
                                        text="Skipped after repeated tool errors.")
                            for rest in turn.tool_calls[index + 1:])
                return result_of("repeated_error", result.content)
        if paused:                    # the run ends on its question; his next message resumes it
            return result_of("paused", turn.text)
        if spec.finished():
            return result_of("finished", turn.text)
        if refused_non_submit_this_turn and not ran_any_this_turn:
            submit_refusal_turns += 1
            if submit_refusal_turns > max(1, limits.max_nudges + 1):
                return result_of("tool_cap", turn.text)
        else:
            submit_refusal_turns = 0
        capped = executed >= limits.max_tool_calls and limits.on_cap in ("stop", "force_submit")
        if capped:
            return result_of("tool_cap", turn.text)
