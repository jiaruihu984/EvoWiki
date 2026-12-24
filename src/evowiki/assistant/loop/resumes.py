
from collections.abc import Callable, Collection, Sequence
from dataclasses import dataclass, replace
from typing import Any

from evowiki.agent import durable
from evowiki.agent.compact import CompactPolicy
from evowiki.agent.errors import FirstToolRefused
from evowiki.agent.loop import (
    LoopResult,
)
from evowiki.agent.spec import LoopLimits
from evowiki.agent.tools import Reply, Tool, ToolContext, ToolResult
from evowiki.assistant.carryover import CarryOver, carry_over
from evowiki.assistant.compact import effective_policy, history_tokens, maintain
from evowiki.assistant.contracts import (
    RETEACH_INTENT,
    ActionEvent,
    MessageIn,
    ProposalEvent,
    TextDelta,
    VisualEvent,
)
from evowiki.assistant.edit_executor import assistant_key
from evowiki.assistant.pending import last_ops
from evowiki.assistant.ports import (
    page_version_of,
    section_version_of,
)
from evowiki.assistant.skills import library, skill_of_tools
from evowiki.assistant.tools.propose import OK as PROPOSAL_OK
from evowiki.assistant.turn_skills import (
    CACHE_TTL_S,
    DIAGNOSIS_TOOLS,
    cache_ttl_expired,
    collapse_stale_skill_outputs,
)
from evowiki.behavior import apply
from evowiki.behavior.apply import AssistantContext, pack_for_run
from evowiki.bot.diffs import proposal_change
from evowiki.contracts.harness_pack import HarnessPack
from evowiki.contracts.harness_steps import HookStep
from evowiki.conversation.contracts import ProposalChange
from evowiki.conversation.forgotten import NOTHING, forgotten_of
from evowiki.conversation.session import (
    EntryType,
    PendingAsk,
    SessionInfo,
    SessionState,
    fold,
    log_decision,
)
from evowiki.conversation.tool_rows import QUIET_ROWS
from evowiki.llm.chat import (
    ChatMessage,
    ChatRequest,
    ChatTurn,
    TextPart,
    ToolCall,
)
from evowiki.llm.models import LLMCall, ModelRef
from evowiki.llm.usage import Account

from .attachments_wire import _Attached, tool_summary
from .context import TurnDeps, _Asked, visible_history
from .postcheck import turn_limits
from .prompts import (
    CONTEXT_DEFAULTS,
    DIAGNOSE_CALL,
    DIAGNOSE_HEAD,
    LEARN_GOAL_CALL,
    LEARN_GOAL_HEAD,
    NO_DIAGNOSE_TOOL,
    NO_GOAL_TOOL,
    REPLACED_DRAFT,
    RETEACH_HEAD,
    TOOL_LOG_MAX,
    USER_WORDS_TURNS,
    log,
)


def _replace_proposal(deps: "TurnDeps", info: SessionInfo, old: str) -> None:
    """A later draft of the same section in one turn (the tool told it what the first one lost and it
    tried again) takes the first one's place: with both open, confirming the first damages the page.
    The ledger's `propose_replacing` for page edits, whose row the session store writes."""
    def run() -> None:
        row = deps.ledger.get_by_key(assistant_key(old)) if deps.ledger is not None else None
        if row is not None and row.status == "proposed":
            deps.ledger.reject(info.user_id, row.action_id, detail=REPLACED_DRAFT)
        else:
            log_decision(deps.store, info.session_id, deps.new_id("ent"),
                         {"proposal_id": old, "status": "rejected", "applied": [], "detail": REPLACED_DRAFT},
                         deps.clock(), once=True)
    durable.step("assistant.replace_proposal", run)


def resumes(state: SessionState, msg: MessageIn, data=None) -> PendingAsk | None:
    """The question this message resumes: the session's pending one, for a plain chat message
    (no attachments, no quote). A learn_goal or a message with files or a quote is a new request:
    the question is dropped (his message clears it either way)."""
    if msg.intent != "chat" or msg.attachments or msg.selection is not None:
        return None
    pend = state.pending
    opened = getattr(data, "open_diagnoses", None)
    if pend and pend.call.name in ("ask_rough", "ask_check") and opened is not None:
        draft = pend.pause.payload.get("draft_id") or pend.call.args.get("draft_id")
        if not draft and pend.call.name == "ask_check":
            draft = str(pend.pause.payload.get("pick_id") or pend.call.args.get("pick_id") or "").rsplit(":", 1)[0]
        if draft and draft not in opened(state.info.user_id, [draft]):
            return None
    return pend


def _reply(msg: MessageIn, pend: PendingAsk) -> Reply:
    """His message as the paused call's reply: the text, and `reply_data` only when it resumes the
    card it belongs to (an ask_rough grid; anywhere else it is ignored, never made up)."""
    data = (msg.reply_data.model_dump(mode="json")
            if msg.reply_data is not None and pend.call.name == "ask_rough" else {})
    return Reply(text=msg.text, data=data)


def _asked_at(messages: Sequence[ChatMessage]) -> int:
    """Where a paused run's own messages hold his message (after a recall message, if any)."""
    return next(i for i, m in enumerate(messages) if m.role == "user" and m.origin == "user")


def _own(messages: Sequence[ChatMessage], history: int) -> tuple[ChatMessage, ...]:
    """A paused run's own messages (its recall message, his message and what followed), his
    message's attachment parts left out (they are placed again when it resumes: never stored in
    the log)."""
    own = list(messages[history:])
    i = _asked_at(own)
    own[i] = own[i].model_copy(update={"parts": tuple(p for p in own[i].parts
                                                       if isinstance(p, TextPart))})
    return tuple(own)


def _restored(
    pend: PendingAsk,
    attached: "_Attached | None",
    *,
    idle_expired: bool = False,
    active_skills: Collection[str] = (),
    active_refs: Collection[str] = (),
) -> list[ChatMessage]:
    """The paused run's messages, his message with its attachment parts again. When `idle_expired`
    is True (elapsed > cache TTL), inactive `load_skill`/`read_ref` outputs are collapsed."""
    files = attached.plan.parts.get(pend.message_id, ()) if attached is not None else ()
    own = list(pend.messages)
    i = _asked_at(own)
    own[i] = own[i].model_copy(update={"parts": (*files, *own[i].parts)})
    if idle_expired:
        own = collapse_stale_skill_outputs(
            own, active_skills=active_skills, active_refs=active_refs,
        )
    return own


def learn_goal_call(msg: MessageIn, tools: Sequence[Tool]) -> tuple[ToolCall, ...]:
    """The new_goal call a learn_goal turn makes itself: the form's goal, and his words as the chat
    shows them (the goal and its 背景 line: `msg.text`, his own message). A turn without the
    new_goal tool cannot do it (fails closed, `refused`)."""
    if not any(t.spec.name == "new_goal" for t in tools):
        raise FirstToolRefused("new_goal", NO_GOAL_TOOL)
    return (ToolCall(id=LEARN_GOAL_CALL, name="new_goal",
                     args={"goal": msg.goal.strip(), "words": [msg.text.strip()]}),)


def learn_goal_note(tc: ToolCall, result: ToolResult) -> str:
    """new_goal's result as the tail call reads it (after the turn's context pack)."""
    head = (DIAGNOSE_HEAD if tc.id.startswith(DIAGNOSE_CALL)
            else RETEACH_HEAD if tc.id == RETEACH_CALL else LEARN_GOAL_HEAD)
    return f"{head}\n{result.content}"


RETEACH_CALL = "reteach-read-ref"


def diagnose_call(tools: Sequence[Tool], mid: str, draft_id: str) -> tuple[ToolCall, ...]:
    """The ask_rough call a diagnose turn makes itself, on the diagnosis of the card he clicked (the turn's Skills are preloaded:
    `skills.preload`): the 摸底 grid, and the turn ends on it with no model call; no grid to mark:
    its result is the next question, which the one model call writes. No open diagnosis, or a turn
    without the tool: fails closed (`refused`), the learner reads why. The id is per turn:
    `record_rough` is idempotent per call id."""
    if not any(t.spec.name == "ask_rough" for t in tools):
        raise FirstToolRefused("ask_rough", NO_DIAGNOSE_TOOL)
    return (ToolCall(id=f"{DIAGNOSE_CALL}_{mid}", name="ask_rough",
                      args={"draft_id": draft_id}),)


@dataclass(frozen=True)
class _Prepared:
    """A turn's harness settings and session state, read before its question is logged."""
    pack: HarnessPack
    turn_account: Account | None
    hooks: tuple[HookStep, ...]
    policy: CompactPolicy
    sizes: AssistantContext
    limits: LoopLimits
    state: SessionState
    pend: PendingAsk | None
    carry: CarryOver
    ctx: ToolContext
    auto_memory: Any = None
    forgotten: Any = NOTHING


def _prepare(deps: TurnDeps, info: SessionInfo, msg: MessageIn, account: Account | None,
             ctx: ToolContext, calls: list[LLMCall],
             put: Callable[[EntryType, dict[str, Any]], None],
             *, defer_sync: bool = False,
             pack: HarnessPack | None = None,
             policy: CompactPolicy | None = None,
             model_ref: ModelRef | None = None,
             context_window: int | None = None) -> _Prepared:
    """1. state, compacted first if the history has outgrown its budget (before the question is
    logged, so an omitted-turns notice precedes it)."""
    sid = info.session_id
    # the user's harness pack, read once per turn: limits, context sizes, compaction, tool texts
    if pack is None:
        pack = pack_for_run(deps.gateway, info.user_id)
    # R4-04: H10 step tiers are retired; the user's 6-role assistant setting always wins.
    turn_account = account
    hooks = apply.hook_steps(pack, "assistant.before_answer")
    apply.check_hook_tools(pack, "assistant", hooks)    # fail closed before any model call
    base_policy = policy if policy is not None else apply.compact_policy(pack, deps.compaction)
    policy = effective_policy(
        base_policy,
        deps.gateway,
        account,
        user_id=info.user_id,
        context_window=context_window,
        model_ref=model_ref,
    )
    sizes = apply.assistant_context(pack, CONTEXT_DEFAULTS)
    limits = turn_limits(pack)
    # what he confirmed forgetting reaches no prompt of this turn (conversation/forgotten.py)
    forgotten = forgotten_of(deps.memory.store, info.user_id) if deps.memory is not None else NOTHING
    entries = deps.store.entries(sid)
    state = forgotten.view(fold(info, entries))
    # the question the last turn ended on, which this message resumes (None: a new request)
    pend = resumes(state, msg, deps.data)
    if pend is not None and cache_ttl_expired(entries, deps.clock(), ttl_seconds=CACHE_TTL_S):
        owners = skill_of_tools(library())
        active_skills: set[str] = set(owners.get(pend.call.name, ()))
        if pend.call.name in DIAGNOSIS_TOOLS:
            active_skills.update(("plan-goal", "assess"))
        for op in last_ops(state, ""):
            if op.kind == "call" and op.tool:
                active_skills.update(owners.get(op.tool, ()))
        folded_msgs = tuple(collapse_stale_skill_outputs(pend.messages, active_skills=active_skills))
        if folded_msgs != pend.messages:
            pend = pend.model_copy(update={"messages": folded_msgs})
    asked_in = tuple(t.user_text for t in state.turns
                     if pend is not None and t.message_id == pend.message_id)
    # what a quote of his words is checked against: this message (and, resuming, the one
    # the question was asked in), then his earlier ones
    ctx = ctx.model_copy(update={"user_words": (
        msg.text, *(t.user_text for t in reversed(state.turns[-USER_WORDS_TURNS:]))),
        "past_messages": tuple((t.message_id, t.user_text)
                                for t in reversed(state.turns[-USER_WORDS_TURNS:])),
        "current_words": (msg.text, *asked_in)})
    lang = deps.data.language(info.user_id)
    visible = visible_history(state, pend.message_id if pend is not None else None)
    skip_rough = (
        pend is not None
        and pend.call.name == "ask_rough"
        and msg.reply_data is not None
        and bool(msg.reply_data.marks)
        and history_tokens(visible) <= policy.hard_cap
    )
    over_cap = history_tokens(visible) >= policy.hard_cap
    if (not defer_sync or over_cap) and not skip_rough:

        compact_account = account.model_copy(update={"group": "curator"}) if account is not None else None
        keep = (
            pend.message_id
            if pend is not None
            else (
                state.turns[-1].message_id
                if state.turns and state.turns[-1].answer is not None and state.turns[-1].pending_ops
                else None
            )
        )
        state, cs = maintain(state, deps.gateway, compact_account, policy=policy, language=lang,
                             append=lambda p: put("compaction", p),
                             refold=lambda: forgotten.view(fold(info, deps.store.entries(sid))),
                             keep=keep,
                             context_window=context_window, model_ref=model_ref)
        calls.extend(cs)
    if not state.turns and deps.wrapups is not None:
        deps.wrapups.opened(info)      # the last sessions wrap up in the background, never here
    carry = carry_over(deps.store, info.model_copy(update={"page_id": ctx.page_id}), forgotten,
                       hidden=deps.memory.store.hidden(info.user_id) if deps.memory else None,
                       question=msg.text)
    return _Prepared(pack=pack, turn_account=turn_account, hooks=hooks, policy=policy,
                     sizes=sizes, limits=limits, state=state, pend=pend, carry=carry, ctx=ctx,
                     forgotten=forgotten)


def _before_answer(deps: TurnDeps, info: SessionInfo, pack: HarnessPack,
                   hooks: Sequence[HookStep], account: Account | None, asked: _Asked,
                   tools: tuple[Tool, ...], ctx: ToolContext, calls: list[LLMCall],
                   mid: str) -> list[str]:
    """4b. H9 before-answer steps: internal (not streamed, not logged as tool entries; each
    is its own traced run). A failure fails the turn like a turn call (R7)."""
    notes: list[str] = []
    for i, step in enumerate(hooks):
        hook_account = apply.account_for_area(account, step.area)

        def hook_converse(req: ChatRequest, _acc: Account | None = hook_account
                          ) -> tuple[ChatTurn, LLMCall]:
            turn, c = deps.gateway.converse("generator", req, account=_acc)
            calls.append(c)
            return turn, c

        out = apply.run_hook(
            step, brief=asked.brief(), tools=tools, converse=hook_converse, ctx=ctx,
            sent=lambda r, _acc=hook_account: deps.gateway.as_sent(
                r, _acc, pack.guidance()),
            trace=deps.trace, run_id=f"assistant:{info.session_id}:{mid}:hook:{i}",
            user_id=info.user_id, pack_version=pack.version)
        notes.extend(out.notes)
    return notes


def _tool_handler(
    claims, tlog, about_page, deps, info, drafted, put, mid, proposals, sk, names,
    observation_pending, observation_failed, observation_text, leaks, his_text,
    commit, pend, actions, card_at, pos, sid, sources, observation_live=None,
):
    reply_complete = False

    def after_tool(tc: ToolCall, tool: Tool | None,
                   result: ToolResult) -> tuple[ToolResult, list[object]]:
        nonlocal reply_complete
        extra: list[object] = []
        claims.saw(tool, result)
        tlog.confirmed = tlog.confirmed or tc.name == "confirm"
        if isinstance(on_page := tc.args.get("page_id") or tc.args.get("page"), str):
            about_page[0] = on_page
        effect = tool.spec.effect if tool is not None else None
        if (tool is not None and effect == "propose" and not tool.spec.acts
                and result.error is None):
            if result.proposal is None:
                result = ToolResult(content="提议工具没有生成修改建议。",
                                    error="propose tool returned no proposal")
            else:
                pid = deps.new_id("prop")
                change = proposal_change(deps.data, info.user_id, result.proposal)
                # the same section again, or a new section of the same title: the later draft takes the
                # place of the first (he could confirm both, and the section would be there twice)
                draft_at = (result.proposal.kind, result.proposal.page_id,
                            result.proposal.section_id if result.proposal.kind == "rewrite_section"
                            else result.proposal.heading.strip())
                replaced = drafted.get(draft_at)
                drafted[draft_at] = pid
                put("proposal", {
                    "proposal_id": pid, "message_id": mid,
                    "draft": result.proposal.model_dump(mode="json"),
                    "page_version": page_version_of(
                        deps.data, info.user_id, result.proposal.page_id),
                    # the section it changes (or inserts after): it can still apply after
                    # other sections changed (WikiApplier.apply re-anchors)
                    "section_version": section_version_of(
                        deps.data, info.user_id, result.proposal.page_id,
                        result.proposal.section_id),
                    "change": change})
                proposals.append(pid)
                extra.append(ProposalEvent(proposal_id=pid, draft=result.proposal,
                                           change=ProposalChange.model_validate(change)))
                if replaced:
                    _replace_proposal(deps, info, replaced)
                    if sk is not None:
                        sk.unbind_proposal(replaced)
                result = result.model_copy(update={
                    "content": (f"已向用户提出修改建议（{pid}），用户确认前不会改动任何内容。"
                                + (f"它替换了刚才那张（{replaced}），那张已作废，他只看到这一张。"
                                   if replaced else "")
                                + result.content.removeprefix(PROPOSAL_OK))})
                if sk is not None:
                    draft = result.proposal
                    result = sk.bind_proposal(info.user_id, {
                        "proposal_id": pid, "draft": draft.model_dump(mode="json"),
                        "page_version": page_version_of(deps.data, info.user_id,
                                                        draft.page_id),
                        "section_version": section_version_of(
                            deps.data, info.user_id, draft.page_id, draft.section_id)},
                        names.pages.get(draft.page_id), result)
        if sk is not None:    # Skills loaded, ops proposed / confirmed, tools used
            result = sk.after_tool(tc, tool, result)
        if tool is not None and result.error is None and result.observed is not None:
            tlog.evidence.append(result.observed)
        if tc.id in observation_pending:
            observation_pending.remove(tc.id)
            if result.error is not None:
                observation_failed.append(tc.id)
            if not observation_pending:
                committed = False
                if not observation_failed:
                    text = observation_text[0]
                    # The explanatory text was already produced. Deliver it only
                    # after its evidence writes succeed and completion claims agree
                    # with the actual tool results; a refused write goes back to the model.
                    if (not claims.claim(text) and not claims.owes and not leaks(text)
                            and claims.unbacked(text, his_text) is None):
                        commit(claims.answer(text, his_text))
                        reply_complete = True
                        committed = True
                if observation_live:
                    observation_live.clear()
                    if not committed:
                        tlog.pending.append(TextDelta(at=pos.at, text=""))
        logged_extra: dict[str, Any] = {}
        if pend is not None and tc.id == pend.call.id:
            logged_extra["resumed"] = True    # the question's result: no row of its own
        if (tool is not None and result.error is None and result.action is not None
                and tc.name in QUIET_ROWS and result.action.status != "proposed"):
            # a quiet row's ledger row (report_problem): logged, no card event
            logged_extra["quiet_action"] = result.action.model_dump(mode="json")
        elif tool is not None and result.error is None and result.action is not None:
            card = result.action              # only a tool result makes a card
            logged_extra["action"] = card.model_dump(mode="json")
            if card.action_id not in actions:
                actions.append(card.action_id)
            if result.lead.strip():   # the tool's words before its card (a blocks
                commit(result.lead)   # draft's framing + caveat): the turn's text
            if not card_at:   # the text so far streams before this card (pos.at)
                card_at.append(pos.at)
            extra.append(ActionEvent(**card.model_dump(exclude={"detail"})))
        if tool is not None and result.error is None and result.visual is not None:
            vcard = result.visual.model_copy(update={"message_id": mid})
            logged_extra["visual"] = vcard.model_dump(mode="json")
            extra.append(VisualEvent(**vcard.model_dump(exclude={"message_id"})))
        if result.error is not None:
            log.warning("assistant tool %s refused (session %s, call %s): %s",
                        tc.name, sid, tc.id, result.error)
        put("tool", {"message_id": mid, "call_id": tc.id, "name": tc.name,
                     "effect": effect, "args": tc.args, "ok": result.error is None,
                     **({"error": result.error} if result.error is not None else {}),
                     "summary": tool_summary(tc.args, result),
                     "content": result.content[:TOOL_LOG_MAX],
                     "sources": [s.model_dump(mode="json") for s in result.sources],
                     **({"sources_sessions": list(result.data["sources_sessions"])}
                        if result.data.get("sources_sessions") else {}),
                     # the memory ids a memory tool showed (a forget's taint closure)
                     **({"memory_ids": [h["id"] for h in result.data["hits"]]}
                        if tc.name == "search_memory" and result.data.get("hits")
                        else {}),
                     **({"memory_delta": result.data["memory_delta"]}
                        if result.data.get("memory_delta") else {}),
                     **logged_extra})
        for s in result.sources:
            sources.setdefault((s.url, s.page_id, s.segment_id), s)
        if (pend and tc.id == pend.call.id and tc.name == "ask_rough" and result.error is None
                and (direct := result.data.get("direct_reply"))):
            # The generic loop proceeds to a model call immediately after resume.
            # Finish here, after logging the tool and before building any request.
            extra.append(LoopResult("finished", direct, (), tlog.tools_done, ()))
        return result, extra

    return after_tool, lambda: reply_complete


def _first_calls(
    msg, turn_tools, learn, limits, mid,
):
    # learn_goal: new_goal with the form's words, run before any model call; the one model
    # call after it is the tail (tool_choice="none": the cap is that one call)
    first = learn_goal_call(msg, turn_tools) if learn else ()
    if first:
        limits = replace(limits, max_tool_calls=len(first), on_cap="force_answer")
    elif msg.intent == RETEACH_INTENT:     # the rule and propose_page_edit come with it
        first = (ToolCall(id=RETEACH_CALL, name="read_ref",
                          args={"path": "edit-wiki/pages"}),)
    elif msg.intent == "diagnose":         # the grid, or the next question to write
        first = diagnose_call(turn_tools, mid, msg.draft_id)

    return first, limits
