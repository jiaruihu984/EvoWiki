
from collections.abc import Callable, Iterator, Sequence
from datetime import datetime
from typing import Any

from evowiki.agent import durable
from evowiki.agent.spec import LoopLimits, RequestState
from evowiki.agent.tool_helpers import fail
from evowiki.agent.tools import Tool, ToolContext, ToolResult
from evowiki.assistant.compact import (
    context_overflow,
    retry_drop,
)
from evowiki.assistant.contracts import (
    TextDelta,
)
from evowiki.assistant.plain_ids import any_id_word, id_tokens, leaked_ids, plain_ids, unquoted_ids
from evowiki.assistant.tools.ask_user import NAME as ASK_USER
from evowiki.assistant.tools.ask_user import AskUserTool
from evowiki.assistant.turn_skills import TurnSkills as _TurnSkills
from evowiki.behavior import apply
from evowiki.contracts.harness_pack import HarnessPack
from evowiki.conversation.session import (
    SessionInfo,
)
from evowiki.goals.context import (
    estimate_tokens,
)
from evowiki.llm.chat import (
    ChatRequest,
)
from evowiki.llm.providers.base import ProviderBadRequestError

from .context import ToolFactory
from .prompts import (
    MAX_TOOL_CALLS,
    PROMPT_VERSION,
    PURPOSE,
    REFUSED,
    SEGMENT_SEP,
)


def turn_tools_of(tools: Sequence[Tool] | ToolFactory, info: SessionInfo, started: datetime,
                  pack: HarnessPack,
                  charge: Callable[[float | None], None] | None = None) -> tuple[Tool, ...]:
    """The turn's tools: a fixed list as is; a factory called once with the session and the
    turn's start; a factory with `with_pack(info, started, pack, charge)` (the forge's) gets the
    turn's harness pack too, so the turn reads the pack once (one recorded "harness.pack" step),
    and `charge`, told what each forged-tool build cost (added to the turn's spend)."""
    if not callable(tools):
        return tuple(tools)
    with_pack = getattr(tools, "with_pack", None)
    if with_pack is not None:
        return tuple(with_pack(info, started, pack, charge))
    return tuple(tools(info, started))


def turn_limits(pack: HarnessPack) -> LoopLimits:
    """A turn's loop limits: the defaults with the pack's H4 (also what a harness replay of a
    turn runs under, harness/replay_assistant.py)."""
    return apply.limits(pack, "assistant", LoopLimits(
        max_tool_calls=MAX_TOOL_CALLS, on_cap="force_answer", text_is_answer=True,
        tool_error_max=12000, refused_text=REFUSED))


# the arguments a card or a question shows him as they are
CARD_WORDS = frozenset({"why", "heading", "text", "cue", "answer", "title", "question", "options", "covers", "summary"})
DRAFT_TRIES = 3     # refusals of one tool on one section in one turn; then that draft is shut and the answer says nothing was made
DRAFT_STOP = "这一轮退回太多次了，不要再试。告诉他这次没有生成草稿、原因是什么，什么都没有改。"

SAME_ERROR_STOP = "（同一个错误已经连着 {n} 次，这一轮不要再调这个工具。告诉他这件事没做成、原因是什么。）"


def card_words(args: Any, shown: bool = False) -> Iterator[str]:
    """The words of a tool's arguments he would read on its card; ids and names to call back are not."""
    if isinstance(args, str):
        if shown:
            yield args
    elif isinstance(args, dict):
        for k, v in args.items():
            yield from card_words(v, k in CARD_WORDS)
    elif isinstance(args, list):
        for v in args:
            yield from card_words(v, shown)


class CheckedTool:
    """A tool that makes a card or asks a question: what the card would show is checked before it runs
    (an action writes its ledger row inside `run`, too late to take back), and the attempts have a cap.
    A refusal goes back to the model; a turn that runs out of tries has no card, and `ClaimCheck` holds
    the answer to that."""

    def __init__(self, tool: Tool, leaks: Callable[[str, dict[str, Any]], list[str]]) -> None:
        self._tool, self._leaks = tool, leaks
        self._refused: dict[tuple[Any, Any], int] = {}
        self._same: tuple[str, int] = ("", 0)      # the last error and how many times in a row
        self.spec = tool.spec

    def __getattr__(self, name: str) -> Any:
        return getattr(self._tool, name)

    def run(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        if self._same[1] >= DRAFT_TRIES and self.spec.name != "propose_page_edit":     # that one counts by section
            return fail(self._same[0] + SAME_ERROR_STOP.format(n=self._same[1]))
        what = (args.get("page_id"), args.get("section_id"))    # a whole page's sections are drafts of their own
        if self._refused.get(what, 0) >= DRAFT_TRIES:
            return fail(DRAFT_STOP)
        if ids := self._leaks("\n".join(card_words(args)), args):
            self._refused[what] = self._refused.get(what, 0) + 1
            where = [k for k, v in args.items() if any(i in w for w in card_words({k: v}) for i in ids)]
            return fail(f"{'、'.join(where) or '卡片'} 里有内部编号或工具名 {'、'.join(ids)}，他看不懂。"
                        f"只改这里，换成他看得懂的话，其余参数不变，再调用一次。")
        result = self._tool.run(args, ctx)
        error = result.error or ""
        self._same = (error, self._same[1] + 1 if error == self._same[0] else 1) if error else ("", 0)
        if result.error is not None and self.spec.name == "propose_page_edit":
            self._refused[what] = self._refused.get(what, 0) + 1
        return result


# load_skill / read_ref results are rules the model follows, never fenced as user material
UNFENCED_SKILLS = frozenset({"load_skill", "read_ref"})


def _answer_checks(
    deps, info, about_page, tool_names, his_words, names, ids_left, claims, pos, tlog,
    pending,
):
    def ids_here() -> dict[str, Any]:
        """What the page and the graph know of ids (a recorded step, read only when a word
                of the text could be one). `literal`: the words of the page's text."""
        def read() -> dict[str, Any]:
            find_page = getattr(deps.data, "page_named", deps.data.page)     # a call may name it by title
            view = find_page(info.user_id, about_page[0]) if about_page[0] else None
            of_nodes = getattr(deps.data, "node_names", None)
            return {"nodes": of_nodes(info.user_id) if of_nodes else {},
                    "sections": [(s.section_id, s.heading) for s in view.sections] if view else [],
                    "literal": sorted(id_tokens("\n".join(s.body for s in view.sections))) if view else []}
        return durable.step("assistant.plain_ids", read)

    def leaks(text: str, here: dict[str, Any] | None = None) -> list[str]:
        if not any_id_word(text):
            return []
        here = here or ids_here()
        return leaked_ids(text, known={*here["nodes"], *(sid for sid, _ in here["sections"])},
                          tools=tool_names, literal=his_words | set(here["literal"]))

    def plain(text: str) -> str:
        """The text with its ids as names; those with no name go out marked (claims.py)."""
        if not any_id_word(text):
            return text
        here = ids_here()
        left = leaks(text, here)
        if not left:
            return text
        literal = his_words | set(here["literal"])
        fixed = plain_ids(unquoted_ids(text, left),
                          nodes={k: v for k, v in here["nodes"].items() if k not in literal},
                          sections=[(k, v) for k, v in here["sections"] if k not in literal],
                          pages={k: v for k, v in names.pages.items() if k not in literal})
        if still := leaks(fixed, here):
            ids_left.extend(i for i in still if i not in ids_left)
            return f"{fixed}\n\n{claims.IDS_LEFT}"
        return fixed

    def commit(text: str) -> None:
        """One segment of the answer: a model call's text, or a tool result's lead
                (handed out with the next event, before it)."""
        seg = (SEGMENT_SEP if pos.at else "") + plain(tlog.checked(text))
        pending.append(TextDelta(at=pos.at, text=seg))
        pos.parts.append(seg)
        pos.at += len(seg)

    return leaks, commit


def _request_builder(
    pack, mid, sk, by_def, sid, system,
):
    def request(state: RequestState) -> ChatRequest:
        params: dict[str, Any] = {"message_id": mid}
        names = tuple(by_def) if sk is None else sk.request_names()
        if sk is not None:    # the trace records what this request carried (N7)
            params = {**params, **sk.trace_params()}
        return ChatRequest(
            purpose=PURPOSE,
            prompt_version=(sk.prompt_version() if sk is not None
                            else PROMPT_VERSION),
            subject=sid, system=system,
            messages=state.messages, tools=tuple(by_def[n] for n in names),
            stable_tools=0 if sk is None else sk.core_prefix_size(names),
            deferred=(() if sk is None
                      else tuple(by_def[n] for n in sk.deferred_names())),
            tool_choice=state.tool_choice, params=params,
            cache=True)

    return request


def _turn_spans(history: Sequence[Any], start: int) -> list[tuple[int, int]]:
    """Segment `history[start:]` into complete past-turn `(begin, end)` slices without splitting
    `(assistant tool_calls, tool)` exchanges or absorbing trailing current-turn memory messages."""
    spans: list[tuple[int, int]] = []
    i = start
    n = len(history)
    while i < n:
        begin = i
        while i < n and history[i].role == "user" and history[i].origin == "memory":
            i += 1
        if i >= n or history[i].role != "user":
            break
        i += 1
        pending: set[str] = set()
        saw_assistant = False
        while i < n:
            m = history[i]
            if m.role == "assistant":
                saw_assistant = True
                if m.tool_calls:
                    pending.update(tc.id for tc in m.tool_calls)
                i += 1
                if not pending:
                    break
            elif m.role == "tool":
                if m.tool_call_id:
                    pending.discard(m.tool_call_id)
                i += 1
                if not pending and (i >= n or history[i].role == "user"):
                    break
            else:
                break
        if not saw_assistant or pending:
            break
        spans.append((begin, i))
    return spans


def _sender(
    gateway, turn_account, history, state, policy, *, before_send=None,
):
    # Preserve leading compaction handoff in messages[0] (`origin="memory"`) so overflow
    # trimming always starts at the earliest real conversation turn.
    lead = 1 if (getattr(state, "summary", "") and history and history[0].origin == "memory") else 0
    trimmed = 0

    def send(req: ChatRequest, **kw):
        nonlocal trimmed
        while True:
            if trimmed:
                kept = (*req.messages[:lead], *req.messages[lead + trimmed:])
                messages = tuple(m.model_copy(update={"echo": None}) if m.echo else m
                                 for m in kept)
            else:
                messages = req.messages
            try:
                if before_send is not None:
                    before_send()
                return gateway.converse("generator", req.model_copy(update={"messages": messages}),
                                        account=turn_account, **kw)
            except ProviderBadRequestError as exc:
                if not context_overflow(exc) or getattr(exc, "partial_text", None):
                    raise
                spans = _turn_spans(history, lead + trimmed)
                if not spans:
                    raise
                sizes = [
                    estimate_tokens("".join(m.text for m in history[b:e]))
                    for b, e in spans
                ]
                drop_count = retry_drop(sizes, estimate_tokens(state.summary), policy)
                trimmed = spans[drop_count - 1][1] - lead

    return send


def _build_tools(
    deps, info, started, pack, forged, msg, state, mid, attached, pend, gateway,
    turn_account,
):
    built = turn_tools_of(deps.tools, info, started, pack, forged.append)
    if not any(t.spec.name == ASK_USER for t in built):
        built = (*built, AskUserTool())
    # a turn with action tools offers them through Skills + unified `call_tool`
    sk = _TurnSkills.of(deps, info, msg, state, mid, attached is not None, built,
                        pend.call.name if pend is not None else None,
                        now=started,
                        ) if any(t.spec.acts for t in built) else None
    if sk is not None:
        # Unify Forge's CallToolTool (if Forge is active) into the single public `call_tool`
        # entry so there are never duplicate `call_tool` definitions in the tool list.
        forge_call = next(
            (t for t in built if t.spec.name == "call_tool" and hasattr(t, "run_") and hasattr(t, "port")),
            None,
        )
        if forge_call is not None:
            sk.forge_call = forge_call
            built = tuple(t for t in built if t is not forge_call)
        built = (*built, *sk.tools())
    turn_tools = apply.describe(pack, "assistant", apply.toolset(
        pack, "assistant", built))
    pausing = frozenset(t.spec.name for t in turn_tools if t.spec.pauses)
    effects = {t.spec.name: t.spec.effect for t in turn_tools}
    if sk is not None:
        sk.bind(turn_tools)

    return sk, turn_tools, pausing, effects
