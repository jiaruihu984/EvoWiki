
from collections.abc import Callable, Iterator, Sequence
from dataclasses import replace
from typing import Any

from evowiki.agent import durable
from evowiki.agent.catalog import CALL_TOOL, decode_call_tool_args
from evowiki.agent.compact import CompactPolicy
from evowiki.agent.durable import CANCEL_POLL_S
from evowiki.agent.errors import Cancelled
from evowiki.agent.loop import (
    Resume,
    run_loop,
)
from evowiki.agent.spec import AgentSpec, ResolvedCall
from evowiki.agent.text_visuals import has_character_diagram
from evowiki.agent.tool_helpers import fail
from evowiki.agent.tools import Source, Tool, ToolContext, ToolResult
from evowiki.agent.trace import finish_failed
from evowiki.assistant.citations import HeldSink, TurnCitations
from evowiki.assistant.claims import ClaimCheck
from evowiki.assistant.compact import effective_policy, history_tokens
from evowiki.assistant.contracts import (
    AssistantEvent,
    Done,
    MessageIn,
    StatusLine,
    TextDelta,
)
from evowiki.assistant.plain_ids import id_tokens
from evowiki.assistant.tools.memory import MEMORY_TOOLS
from evowiki.assistant.turn_skills import CACHE_TTL_S, cache_ttl_expired
from evowiki.behavior import apply
from evowiki.behavior.apply import pack_for_run
from evowiki.contracts.memory import visible_memory_generation
from evowiki.conversation.forgotten import MASKED, forgotten_of
from evowiki.conversation.session import (
    Entry,
    PendingAsk,
    SessionInfo,
    SessionState,
    fold,
    session_version,
)
from evowiki.conversation.status_line import (
    attachments_line,
)
from evowiki.llm import run_context
from evowiki.llm.chat import (
    ChatMessage,
    ChatRequest,
    ChatTurn,
    TextPart,
    ToolCall,
    ToolDef,
)
from evowiki.llm.deadline import BackgroundPoll, RequestCancelled, cancel_scope
from evowiki.llm.gateway import UsageCollector, use_collector
from evowiki.llm.models import LLMCall, ModelRef
from evowiki.llm.usage import Account
from evowiki.memory.recall import NO_RECALL, RETRIEVAL_VERSION
from evowiki.sources.chat_cite import plain_marks

from .attachments_wire import (
    _attach,
    _Attached,
    _attachment_cards,
    _drive,
    _error,
    _freeze_route,
    _FrozenRoute,
    _reads,
    _TurnLog,
)
from .context import (
    LiveSource,
    TurnDeps,
    _context,
    _live_from,
    _Pos,
    _turn_language,
    _turn_rule,
    current_page_id,
    visible_history,
)
from .postcheck import (
    UNFENCED_SKILLS,
    CheckedTool,
    _answer_checks,
    _build_tools,
    _request_builder,
    _sender,
)
from .prompts import ATTACHMENT_PLAIN, PURPOSE, SEGMENT_SEP, log
from .resumes import (
    _before_answer,
    _first_calls,
    _own,
    _prepare,
    _reply,
    _restored,
    _tool_handler,
    learn_goal_note,
    resumes,
)


def _strip_non_text_parts(messages: Sequence[ChatMessage]) -> tuple[ChatMessage, ...]:
    """Strip binary/document attachment parts before persisting canonical turn messages in the
    session log; `_attach` re-attaches them on replay."""
    out: list[ChatMessage] = []
    for m in messages:
        if m.parts and any(not isinstance(p, TextPart) for p in m.parts):
            out.append(m.model_copy(update={"parts": tuple(p for p in m.parts if isinstance(p, TextPart))}))
        else:
            out.append(m)
    return tuple(out)


def _effective_tool_name(tc: ToolCall) -> str:
    """Unwrap a valid `call_tool` proxy call to its decoded target tool name while leaving the
    outer `tc.id` untouched; falls back to `tc.name` when not a valid proxy call."""
    if tc.name != CALL_TOOL or tc.unparsed is not None:
        return tc.name
    decoded = decode_call_tool_args(tc.args)
    if isinstance(decoded, ToolResult):
        return tc.name
    target_name, _ = decoded
    return target_name


def _memory_send_guard(deps: TurnDeps, info: SessionInfo):
    """Bind the whole turn, including overflow retries, to the pre-snapshot generation."""
    files = deps.memory.files if deps.memory is not None else None
    generation = visible_memory_generation(files, info.user_id)

    def check() -> None:
        if files is not None and visible_memory_generation(files, info.user_id) != generation:
            raise RequestCancelled()

    return check


def _resolve_epoch_memory(
    deps: TurnDeps, info: SessionInfo,
) -> tuple[str | None, tuple[str, ...]]:
    """Return `(memory_snapshot, memory_deltas)` for the current turn.

    - When `MemoryPorts.files` is wired, `memory_snapshot` is frozen per
      `(session_id, epoch, forget_generation)` so mid-epoch `remember` writes NEVER mutate the
      cached system prompt prefix, while same-epoch `memory_delta` entries flow into the tail of
      the current turn's user context.
    - When compaction advances the epoch, the process restarts, or `forget_generation` bumps, a
      fresh snapshot is read from `MemoryPorts.files` and older deltas are retired.
    """
    mem = deps.memory
    if mem is None or mem.files is None:
        return None, ()

    raw_store = getattr(deps.store, "_inner", deps.store)

    def _read() -> dict[str, Any]:
        entries: list[Entry] = raw_store.entries(info.session_id)
        epoch = sum(1 for e in entries if e.type == "compaction")
        last_compact_seq = max((e.seq for e in entries if e.type == "compaction"), default=0)
        cur_seq = max((e.seq for e in entries), default=0)
        files = mem.files
        assert files is not None
        fgen = visible_memory_generation(files, info.user_id)
        if fgen is None:
            return {"snapshot": "", "deltas": [], "generation": None}
        frozen = deps.memory_cache.get_or_freeze(
            info.session_id,
            epoch=epoch,
            forget_generation=fgen,
            as_of_seq=cur_seq,
            load=lambda: mem.memory_snapshot(info.user_id),
        )
        floor_seq = max(last_compact_seq, frozen.as_of_seq)
        masked_mids = {
            e.payload.get("message_id")
            for e in entries
            if e.type == "user" and e.payload.get("text") == MASKED
        }
        get_words = getattr(mem.store, "forgotten_words", None)
        words = tuple(w.casefold() for w in (get_words(info.user_id) if callable(get_words) else ()) if w)
        deltas: list[str] = []
        seen: set[str] = set()
        for e in sorted(entries, key=lambda x: x.seq):
            if e.seq <= floor_seq or e.type != "tool":
                continue
            if not e.payload.get("ok", True):
                continue
            if e.payload.get("message_id") in masked_mids:
                continue
            delta = e.payload.get("memory_delta")
            if not isinstance(delta, str) or not delta.strip():
                continue
            if words and any(w in delta.casefold() for w in words):
                continue
            if delta not in seen:
                seen.add(delta)
                deltas.append(delta)
        return {"snapshot": frozen.snapshot, "deltas": deltas, "generation": fgen}

    data = durable.step("assistant.memory.snapshot", _read)
    if data.get("generation") is None or visible_memory_generation(mem.files, info.user_id) != data["generation"]:
        return "", ()
    return str(data["snapshot"]), tuple(data["deltas"])


_ASYNC_COMPACT_WAIT_S = 2.0


def _pre_turn_async_compact(
    deps: TurnDeps, info: SessionInfo, msg: MessageIn, *,
    policy: CompactPolicy,
) -> bool:
    """Apply a ready `PreparedCompact` before `_prepare`, or defer synchronous compaction while
    `policy.hard_cap` (scaled to the turn's model). Returns whether to defer."""
    compactor = deps.async_compactor
    mem = deps.memory
    if compactor is None or mem is None or mem.files is None:
        return False
    if msg.reply_data is not None and getattr(msg.reply_data, "marks", None):
        return False

    raw_store = getattr(deps.store, "_inner", deps.store)
    files = mem.files

    def _visible_tokens(st: SessionState) -> int:
        pend = resumes(st, msg, deps.data)
        until = pend.message_id if pend is not None else None
        return history_tokens(visible_history(st, until))

    def _run() -> bool:
        entries = raw_store.entries(info.session_id)
        forgotten = forgotten_of(mem.store, info.user_id)
        pre_state = forgotten.view(fold(info, entries))
        cur_epoch = sum(1 for e in entries if e.type == "compaction")
        cur_ver = session_version(entries)
        applied = compactor.try_apply_prepared(
            state=pre_state,
            store=raw_store,
            files_store=files,
            user_id=info.user_id,
            session_id=info.session_id,
            current_epoch=cur_epoch,
            current_version=cur_ver,
            new_id=deps.new_id,
            now=deps.clock(),
        )
        if applied:
            entries_after = raw_store.entries(info.session_id)
            post_state = forgotten.view(fold(info, entries_after))
            return _visible_tokens(post_state) < policy.hard_cap
        if _visible_tokens(pre_state) < policy.hard_cap:
            return True
        # Hit effective hard_cap: bounded wait for in-flight pre-compaction, then apply or fall back to sync
        compactor.wait_if_running(info.user_id, info.session_id, timeout_s=_ASYNC_COMPACT_WAIT_S)
        entries2 = raw_store.entries(info.session_id)
        pre_state2 = forgotten.view(fold(info, entries2))
        applied2 = compactor.try_apply_prepared(
            state=pre_state2,
            store=raw_store,
            files_store=files,
            user_id=info.user_id,
            session_id=info.session_id,
            current_epoch=sum(1 for e in entries2 if e.type == "compaction"),
            current_version=session_version(entries2),
            new_id=deps.new_id,
            now=deps.clock(),
        )
        if applied2:
            entries3 = raw_store.entries(info.session_id)
            post_state3 = forgotten.view(fold(info, entries3))
            return _visible_tokens(post_state3) < policy.hard_cap
        return False

    try:
        return bool(durable.step("assistant.async_compact.pre", _run))
    except Exception:  # noqa: BLE001 - soft-fail so foreground turn falls back cleanly
        log.warning("pre-turn async compaction check failed for %s", info.session_id, exc_info=True)
        return False


def _post_turn_async_compact(
    deps: TurnDeps, info: SessionInfo, policy: CompactPolicy, language: str,
) -> None:
    """Schedule background single-flight pre-compaction after a turn completes when above soft
    threshold, respecting `background_allowed` and `hidden/forget` state."""
    compactor = deps.async_compactor
    mem = deps.memory
    if compactor is None or mem is None or mem.files is None:
        return
    raw_store = getattr(deps.store, "_inner", deps.store)
    files = mem.files

    def _schedule() -> bool:
        if not mem.background_allowed(info.user_id):
            return False
        snapshot_gen = files.forget_generation(info.user_id)
        hidden = mem.store.hidden(info.user_id)
        if hidden.paused or hidden.unbounded or hidden.session(info.session_id):
            return False
        entries = raw_store.entries(info.session_id)
        post_state = forgotten_of(mem.store, info.user_id).view(fold(info, entries))
        post_epoch = sum(1 for e in entries if e.type == "compaction")
        post_ver = session_version(entries)
        return bool(
            compactor.maybe_schedule(
                post_state,
                gateway=deps.gateway,
                files_store=files,
                user_id=info.user_id,
                session_id=info.session_id,
                session_version=post_ver,
                snapshot_gen=snapshot_gen,
                old_epoch=post_epoch,
                policy=policy,
                language=language,
                clock=deps.clock,
            )
        )

    try:
        durable.step("assistant.async_compact.schedule", _schedule)
    except Exception:  # noqa: BLE001 - background scheduling must never fail the foreground turn
        log.warning("post-turn async compaction schedule failed for %s", info.session_id, exc_info=True)


@_turn_language
def run_turn(deps: TurnDeps, info: SessionInfo, msg: MessageIn, *,
             message_id: str | None = None,
             live: LiveSource | None = None,
             progress: Callable[[str], None] | None = None,
             stop: Callable[[], bool] | None = None) -> Iterator[AssistantEvent]:
    """`message_id`: a pre-assigned id for the user entry (a durable turn's workflow id carries
    it); None → `deps.new_id("msg")`. `live`: see the module doc (None: no live text).
    `progress`: where a long tool's step lines go while it runs (`ToolContext.progress`; the
    durable runner's live bus: a StatusLine to the follower; None: not shown). `stop`: a fast check
    of the stop request for a model call in flight (the store is polled besides)."""
    from .runner import _turn

    pos = _Pos()
    gen = _turn(deps, info, msg, message_id, live, pos, progress, stop)
    with deps.turn_scope(info.user_id):
        try:
            for ev in gen:
                pos.index += 1
                yield ev
        finally:
            gen.close()               # a closed consumer closes the turn (GeneratorExit there)


def _turn(deps: TurnDeps, info: SessionInfo, msg: MessageIn, message_id: str | None,
          live: LiveSource | None, pos: _Pos,
          progress: Callable[[str], None] | None = None,
          stop_now: Callable[[], bool] | None = None) -> Iterator[AssistantEvent]:
    # metered only when the gateway has usage control; an account without one is refused
    account = (Account(user_id=info.user_id, group="assistant")
               if deps.gateway.metered else None)
    sid = info.session_id
    started = deps.clock()            # the turn's "now" for building its tools
    sel = msg.selection
    calls: list[LLMCall] = []
    # request_tool builds (the forge's own gateway, not `calls`) and an action tool's own calls
    # (`ToolContext.charge`: new_goal's blocks calls)
    forged: list[float | None] = []
    turn_usage = UsageCollector(scope_id=f"turn:{sid}:{message_id or 'pending'}")

    def spent() -> float | None:
        if deps.gateway.metered:
            base = turn_usage.total_cost_usd()
            if base is None or any(x is None for x in forged):
                return None
            return base + sum(forged)
        costs = [c.cost for c in calls] + forged
        return None if any(x is None for x in costs) else sum(costs)

    ctx = ToolContext(user_id=info.user_id, session_id=sid, page_id=current_page_id(info, msg),
                      note_concept_id=info.note_concept_id,
                      selection_text=sel.text if sel else None,
                      selection_heading=sel.heading if sel else None, spent_usd=spent,
                      charge=forged.append, progress=progress)
    tlog = _TurnLog(deps=deps, sid=sid, pos=pos, live=live,
                    cite=TurnCitations(deps.citations, info.user_id))
    put = tlog.put
    pending = tlog.pending

    frozen_route: _FrozenRoute | None = None
    try:
        if (getattr(deps.gateway, "route_ref", None) is not None
                or getattr(deps.gateway, "route_provider", None) is not None):
            try:
                frozen_route = _freeze_route(deps.gateway, account)
            except Exception:  # noqa: BLE001 - best-effort route freeze
                frozen_route = None
        frozen_ref = (
            ModelRef(provider=frozen_route.provider, model=frozen_route.model)
            if frozen_route is not None and frozen_route.model
            else None
        )
        frozen_window = frozen_route.window_tokens if frozen_route is not None else None
        pack = pack_for_run(deps.gateway, info.user_id)
        policy = apply.compact_policy(pack, deps.compaction)
        defer_sync = _pre_turn_async_compact(deps, info, msg, policy=effective_policy(
            policy, deps.gateway, account, user_id=info.user_id, context_window=frozen_window,
            model_ref=frozen_ref))
        with use_collector(turn_usage):
            p = _prepare(deps, info, msg, account, ctx, calls, put,
                         defer_sync=defer_sync, pack=pack, policy=policy,
                         model_ref=frozen_ref, context_window=frozen_window)
    except Exception as exc:  # noqa: BLE001 - nothing of this turn is logged; no observation
        yield _error(exc)
        return
    pack, turn_account, hooks = p.pack, p.turn_account, p.hooks
    policy = p.policy
    sizes, limits, state, pend, carry, ctx = p.sizes, p.limits, p.state, p.pend, p.carry, p.ctx

    learn = msg.intent == "learn_goal"  # 学点新的 → 开始: the turn runs new_goal itself
    drafted: dict[tuple[str, str, str | None], str] = {}   # this turn's page-edit drafts by what they change
    asked = False                     # a model call of the turn was started
    attached: _Attached | None = None
    gateway = deps.gateway
    stopped = False                   # he stopped the turn (module doc)
    try:
        try:
            # 2. the question
            mid = message_id if message_id is not None else deps.new_id("msg")
            tlog.mid = mid
            ctx = ctx.model_copy(update={"message_id": mid})
            put("user", {"message_id": mid, "text": msg.text,
                         "page_id": ctx.page_id,
                         "selection": sel.model_dump(mode="json") if sel else None,
                         **({"attachments": list(msg.attachments)} if msg.attachments else {}),
                         **({"intent": msg.intent} if msg.intent != "chat" else {}),
                         **({"draft_id": msg.draft_id} if msg.draft_id else {}),
                         **({"resumes": pend.call.id} if pend is not None else {})})
            tlog.logged = True
            ctx = ctx.model_copy(update={"message_id": mid})

            # 3–4. attachments and context, once per turn
            with use_collector(turn_usage):
                attached = _attach(deps, info, msg, state, mid, turn_account,
                                   frozen_route=frozen_route)
            if attached is not None:
                tlog.cite = TurnCitations(deps.citations, info.user_id, list(attached.atts))
            sk, turn_tools, pausing, effects = _build_tools(
                deps, info, started, pack, forged, msg, state, mid,
                attached, pend, gateway, turn_account,
            )
            check_memory = _memory_send_guard(deps, info)
            memory_snapshot, memory_deltas = _resolve_epoch_memory(deps, info)
            if sk is not None:
                idle_expired = sk.idle_expired
                active_skills = sk.act.skills()
                active_refs = sk.act.refs()
            else:
                idle_expired = (
                    cache_ttl_expired(
                        deps.store.entries(sid), started,
                        before_message_id=mid, ttl_seconds=CACHE_TTL_S,
                    )
                    if hasattr(deps.store, "entries")
                    else False
                )
                active_skills = ()
                active_refs = ()
            # NB `asked` is rebound here to the turn's _Asked (always truthy), not the flag
            system, history, asked, names = _context(
                deps, info, msg, state, carry, sizes, policy,
                attached.plan if attached else None,
                rules=(sk.system_rules() if sk is not None
                       else ATTACHMENT_PLAIN if attached is not None else ""),
                turn_rule=_turn_rule(msg), ops_line=sk.ops_line() if sk is not None else "",
                until=pend.message_id if pend is not None else None,
                memory_snapshot=memory_snapshot, memory_deltas=memory_deltas,
                tail_notes=sk.tail_notes() if sk is not None else "",
                idle_expired=idle_expired,
                active_skills=active_skills,
                active_refs=active_refs,
                forgotten_words=p.forgotten.words)
            concepts = asked.concepts
            has_carry = asked.has_carry
            # cross-session recall: its own origin="memory" message before the question, never
            # part of his words (ctx.user_words, the user entry); a failure answers without it.
            # A resumed run already has the recall of the turn that asked (in its messages)
            recall = (deps.memory.recall(info=info.model_copy(update={"page_id": ctx.page_id}),
                                         query=msg.text, concept_ids=concepts,
                                         state=state, now=started, page_titles=names.pages,
                                         live_from=_live_from(state),
                                         auto_memory=p.auto_memory,
                                         excluded_sources=frozenset(n for r in carry.recalled
                                                                    for n in r.get("covered_sources", r.get("source_nodes", ()))))
                      if deps.memory is not None and msg.text.strip() and pend is None
                      else NO_RECALL)
            if attached is not None:
                names = replace(names, sources={i: a.source.title for i, a in attached.atts.items()
                                                if not a.deleted})
                if msg.attachments:   # the model is given this message's files first
                    yield StatusLine(text=attachments_line(
                        [names.sources.get(i, "") for i in dict.fromkeys(msg.attachments)]))
            asked_parts = (*(attached.plan.parts.get(mid, ()) if attached else ()), *asked.quote)
            by_def = {t.spec.name: ToolDef(name=t.spec.name, description=t.spec.description,
                                           parameters=t.spec.parameters) for t in turn_tools}
            # the H9 before-answer steps (read-only) get every read tool the turn built, whatever
            # Skills are loaded: HOOKS names which of them a step may use
            hook_tools = tuple(t for t in turn_tools if t.spec.tier == "read")

            # 4b. H9 before-answer steps (a resume: ran already)
            with use_collector(turn_usage):
                notes = _before_answer(deps, info, pack, () if pend is not None else hooks, account,
                                       asked, hook_tools, ctx, calls, mid)
            asked_text = asked.text(notes)

            # 5. model ↔ tools
            sources: dict[tuple[str | None, ...], Source] = {}
            proposals: list[str] = []
            actions: list[str] = []
            claims = ClaimCheck(lang=names.language)
            reasked: list[dict[str, str]] = []    # the one re-ask of the turn, for its log
            ids_left: list[str] = []
            card_at: list[int] = []   # the answer's length when the first action event went out

            def answer_entry(answer_id: str, text: str, tools: int,
                             extra: dict[str, Any]) -> dict[str, Any]:
                return {"message_id": answer_id, "text": text,
                        "sources": [s.model_dump(mode="json") for s in sources.values()],
                        "proposals": proposals, "actions": actions,
                        "tool_calls": tools,
                        "llm_calls": len(calls),
                        **({"intermediate": intermediate} if intermediate else {}),
                        **(sk.logged(answer_id) if sk is not None else {}),
                        **({"card_at": card_at[0]} if card_at and card_at[0] else {}),
                        **({"claim_flagged": claims.flagged} if claims.flagged else {}),
                        **({"reasked": reasked} if reasked else {}),
                        **({"ids_left": ids_left} if ids_left else {}),
                        **({"reads": _reads(attached, msg)} if attached else {}),
                        **({"recalled": [*carry.recalled, *recall.recalled],
                            "retrieval_version": RETRIEVAL_VERSION}
                           if deps.memory is not None else {}),
                        **extra}

            about_page: list[str | None] = [ctx.page_id]    # the page section ids in the answer are of
            vis_turns = visible_history(state, pend.message_id if pend is not None else None)
            his_text = "\n".join((
                msg.text,
                sel.text if sel else "",
                *(t.user_text for t in vis_turns.turns[vis_turns.first_kept:]
                  if (t.answer is not None or t.stopped) and t.user_text != MASKED),
            ))
            his_words = id_tokens(his_text)
            # what the turn was handed already counts as read: recalled memory, the before-answer notes, attachments
            claims.looked = bool(notes or attached is not None or recall.message)
            tool_names = frozenset(t.spec.name for t in turn_tools)

            leaks, commit = _answer_checks(
                deps, info, about_page, tool_names, his_words, names, ids_left, claims, pos, tlog,
                pending,
            )

            request = _request_builder(
                pack, mid, sk, by_def, sid, system,
            )

            intermediate: list[dict[str, Any]] = []
            observation_text: list[str] = []
            observation_pending: set[str] = set()
            observation_failed: list[str] = []
            observation_live: list[bool] = []
            after_tool, finished = _tool_handler(
                claims, tlog, about_page, deps, info, drafted, put, mid, proposals, sk, names,
                observation_pending, observation_failed, observation_text, leaks, his_text,
                commit, pend, actions, card_at, pos, sid, sources, observation_live,
            )

            polled = BackgroundPoll(lambda: deps.store.stop_requested(sid, mid), CANCEL_POLL_S)
            cut = polled if stop_now is None else (lambda: stop_now() or polled())

            send = _sender(
                gateway, turn_account, history, state, policy, before_send=check_memory,
            )

            last_sent: list[tuple[ChatMessage, ...]] = []
            last_turn: list[ChatTurn] = []

            def converse(req: ChatRequest) -> tuple[ChatTurn, LLMCall]:
                nonlocal asked
                if deps.store.stop_requested(sid, mid):
                    raise RequestCancelled()
                if observation_live:
                    # A prior evidence-only round did not commit (e.g. a call was capped);
                    # take back its uncommitted live text before streaming a new round.
                    pending.append(TextDelta(at=pos.at, text=""))
                    observation_live.clear()
                asked = True
                tlog.cite.saw(req)
                sep = SEGMENT_SEP if pos.at else ""
                sink = (HeldSink(live(pos.index + len(pending), pos.at, sep), tlog.cite)
                        if live is not None else None)
                kw = {"stream": sink} if sink is not None else {}   # only when streaming
                sent_req = req
                with cancel_scope(cut), use_collector(turn_usage):
                    turn, c = send(req, **kw)
                calls.append(c)       # at once, so a turn that fails later keeps its calls
                final = bool(turn.text.strip()) and not turn.tool_calls
                claim = claims.claim(turn.text) if final else None
                owed = claims.owes and not turn.tool_calls       # ended with no card while the diagnosis has its next question
                ids = leaks(turn.text) if final else []
                said = claims.unbacked(turn.text, his_text) if final and claim is None else None
                diagram = final and has_character_diagram(turn.text)
                if (claim is not None or owed or ids or said is not None or diagram) and not reasked:   # one re-ask; the first reply is taken back
                    reasked.extend([*([{"why": "claim", "said": claim}] if claim is not None else []),
                                    *([{"why": "ask_owed", "said": ""}] if owed else []),
                                    *([{"why": "ids", "said": "、".join(ids)}] if ids else []),
                                    *([{"why": "unbacked", "said": said}] if said is not None else []),
                                    *([{"why": "character_diagram", "said": ""}] if diagram else [])])
                    if (run := run_context.current()) is not None:   # the reply taken back is a step too
                        deps.trace.model(run.run_id, run.next_seq(), req, turn, c.id, None)
                    if sink is not None:
                        pending.append(TextDelta(at=pos.at, text=""))
                    again = req.model_copy(update={"messages": (
                        *req.messages, ChatMessage(role="assistant", text=turn.text, echo=turn.echo),
                        ChatMessage(role="user", text="\n".join((
                            *([claims.nudge(claim)] if claim is not None else [claims.ASK_OWED] if owed else []),
                            *([claims.ids_nudge(ids)] if ids else []),
                            *([claims.unbacked_nudge(said)] if said is not None else []),
                            *(["（系统校验，他看不到这句，也没看到你上一版回复）上一版用了字符方框或竖线拼示意图。重写整段回复：需要配图时先用 read_ref 读 edit-wiki/pages，再调用 illustrate_section；否则用普通文字讲清楚（代码、公式和 Markdown 表格可以保留）。不要提这次校验，不要道歉。"] if diagram else [])))))})
                    sink = (HeldSink(live(pos.index + len(pending), pos.at, sep), tlog.cite)
                            if live is not None else None)
                    kw = {"stream": sink} if sink is not None else {}
                    sent_req = again
                    with cancel_scope(cut), use_collector(turn_usage):
                        turn, c = send(again, **kw)
                    calls.append(c)
                if has_character_diagram(turn.text):
                    if sink is not None:
                        pending.append(TextDelta(at=pos.at, text=""))
                    turn = turn.model_copy(update={"text":
                        "The illustration could not be generated. Please try again."
                        if claims.lang == "en" else "这张示意图没有生成成功，请重试配图。"})
                last_sent[:] = [sent_req.messages]
                last_turn[:] = [turn]
                effective_names = tuple(_effective_tool_name(tc) for tc in turn.tool_calls)
                asks = any(name in pausing for name in effective_names)
                if turn.tool_calls:
                    intermediate.append({"call_id": c.id, "text": turn.text,
                                         "tools": [tc.id for tc in turn.tool_calls]})
                observation_text.clear()
                observation_pending.clear()
                observation_failed.clear()
                observation_live.clear()
                evidence_only = (
                    bool(turn.text.strip())
                    and bool(turn.tool_calls)
                    and all(name == "record_evidence" for name in effective_names)
                )
                if evidence_only:
                    observation_text.append(turn.text)
                    observation_pending.update(tc.id for tc in turn.tool_calls)
                if turn.text.strip() and turn.tool_calls and not asks:
                    if evidence_only:
                        # Suppress immediate empty-string take-back while record_evidence runs;
                        # after_tool commits on success or emits the take-back on failure/rejection.
                        if sink is not None:
                            observation_live.append(True)
                    elif sink is not None:                 # take back what streamed live
                        pending.append(TextDelta(at=pos.at, text=""))
                elif turn.text.strip():
                    # the answer, or the words a question comes with (what it is about: the
                    # turn ends on that question, so they are the turn's text)
                    commit(claims.answer(turn.text, his_text) if not turn.tool_calls else turn.text)
                return turn, c

            first, limits = _first_calls(
                msg, turn_tools, learn, limits, mid,
            )
            def card_leaks(words: str, args: dict[str, Any]) -> list[str]:
                if isinstance(on_page := args.get("page_id") or args.get("page"), str):
                    about_page[0] = on_page
                return leaks(words)

            spec_tools = tuple(
                CheckedTool(t, card_leaks) if t.spec.effect == "propose" or t.spec.pauses else t
                for t in turn_tools
            )
            spec_by_name = {t.spec.name: t for t in spec_tools}
            forge_call = (
                sk.forge_call
                if sk is not None
                else next(
                    (t for t in turn_tools if t.spec.name == CALL_TOOL and hasattr(t, "run_") and hasattr(t, "port")),
                    None,
                )
            )

            def resolve_call(tc: Any) -> ResolvedCall | ToolResult | None:
                if tc.name != CALL_TOOL:
                    return None
                decoded = decode_call_tool_args(tc.args)
                if isinstance(decoded, ToolResult):
                    return decoded
                target_name, target_args = decoded
                builtin_target: Tool | None = (
                    spec_by_name.get(target_name) if target_name != CALL_TOOL else None
                )
                forge_run = getattr(forge_call, "run_", None)
                forge_port = getattr(forge_call, "port", None)
                forge_has = forge_run is not None and target_name in forge_run.reachable
                if builtin_target is not None and forge_has:
                    return fail(f"工具名冲突：{target_name} 同时存在于内置工具与自定义工具中，拒绝执行")
                if builtin_target is not None:
                    eff = tc.model_copy(update={"name": target_name, "args": target_args})
                    return ResolvedCall(
                        effective_call=eff,
                        tool=builtin_target,
                        durable_step=f"tool:{target_name}",
                        check_allowed=True,
                        allowed_override=sk.allowed_now if sk is not None else None,
                    )
                if forge_has:
                    from evowiki.forge.run import (
                        ForgeTargetTool,  # the lab's code loads only with a forge run
                    )

                    eff = tc.model_copy(update={"name": target_name, "args": target_args})
                    return ResolvedCall(
                        effective_call=eff,
                        tool=ForgeTargetTool(forge_run, forge_port, target_name),
                        durable_step=f"tool:{target_name}",
                        check_allowed=False,
                    )
                if sk is not None:
                    known_skill_tools = set(sk.lib.all_tools())
                    if target_name in known_skill_tools:
                        return fail(f"{target_name} 当前不可用或未启用")
                avail = sorted(forge_run.reachable)[:10] if forge_run is not None else []
                suffix = f"。可用的自定义工具有：{'、'.join(avail)}" if avail else ""
                return fail(f"没有这个工具：{target_name}{suffix}")

            def _window_cap() -> int | None:
                if attached is not None and attached.route is not None:
                    return int(attached.route.window_tokens * 0.85)
                if frozen_route is not None:
                    return int(frozen_route.window_tokens * 0.85)
                if (getattr(gateway, "route_ref", None) is None
                        and getattr(gateway, "route_provider", None) is None):
                    return None
                try:
                    return int(_freeze_route(gateway, turn_account).window_tokens * 0.85)
                except Exception:  # noqa: BLE001 - best-effort window lookup
                    return None

            spec = AgentSpec(
                name=PURPOSE,
                tools=spec_tools,
                fence_reads=True, unfenced=UNFENCED_SKILLS | MEMORY_TOOLS,
                limits=limits, request=request, after_tool=after_tool,
                finished=finished,
                cancelled=cut,
                sent=lambda r: deps.gateway.as_sent(r, turn_account, pack.guidance()),
                trace=deps.trace, run_id=f"assistant:{sid}:{mid}",
                allowed=sk.allowed if sk is not None else None,
                **({"not_loaded": sk.not_loaded} if sk is not None else {}),
                resolve_call=resolve_call if (sk is not None or forge_call is not None) else None,
                max_context_tokens=_window_cap())
            deps.trace.start(spec.run_id, user_id=info.user_id, agent=PURPOSE, subject=sid,
                             pack_version=pack.version,
                             input={"session_id": sid, "page_id": ctx.page_id,
                                    "message_id": mid})
            try:
                if sk is not None:   # while an op waits for his yes, 「好」 grounds only confirm
                    ctx = ctx.model_copy(update={"has_pending": lambda: bool(sk.valid_ops())})
                if pend is not None:      # the paused run goes on, his message its call's result
                    gen = run_loop(spec, converse, ctx, [*history, *_restored(pend, attached)],
                                   resume=Resume(pend.call, pend.pause, _reply(msg, pend)),
                                   first_note=learn_goal_note)
                else:
                    gen = run_loop(spec, converse, ctx,
                                   [*history, *([recall.message] if recall.message else []),
                                    ChatMessage(role="user", text=asked_text, parts=asked_parts)],
                                   first=first, first_note=learn_goal_note)
                result = yield from _drive(gen, tlog, mid, effects, pausing, names)
            except BaseException as exc:  # a disconnect (GeneratorExit) included
                finish_failed(deps.trace, spec.run_id, exc)
                raise
            deps.trace.finish(
                spec.run_id,
                stop=result.stop,
                error=result.text if result.stop == "context_overflow" else None,
            )
            if result.stop in ("finished", "context_overflow") and result.text and not pos.parts:
                commit(result.text)
            answer = "".join(pos.parts) or result.text
            executed = result.tool_calls

            # 6. the answer - logged before its last text is handed out, so a disconnect cannot
            # lose it
            answer_id = deps.new_id("msg")
            past_len = len(history) - (1 if has_carry else 0)
            history_size = len(history)
            if (history and result.messages and history[-1].origin == "memory"
                    and result.messages[history_size - 1].origin != "memory"):
                history_size -= 1  # folded into the current question
            paused = (PendingAsk(message_id=pend.message_id if pend is not None else mid,
                                 call=result.paused.call, pause=result.paused.pause,
                                 messages=_own(result.messages, history_size))
                      if result.paused is not None else None)
            extra_payload: dict[str, Any] = {}
            if paused:
                extra_payload["paused"] = paused.model_dump(mode="json")
            elif pend is None and last_sent and last_turn:
                sent_msgs = last_sent[0]
                final_turn = last_turn[0]
                own_prefix: tuple[ChatMessage, ...] = ()
                if result.stop == "finished" and final_turn.tool_calls:
                    if (len(result.messages) >= past_len
                            and tuple(result.messages[:past_len]) == tuple(history[:past_len])):
                        own_prefix = _strip_non_text_parts(result.messages[past_len:])
                elif (not final_turn.tool_calls
                      and len(sent_msgs) >= past_len
                      and tuple(sent_msgs[:past_len]) == tuple(history[:past_len])):
                    own_prefix = (
                        *_strip_non_text_parts(sent_msgs[past_len:]),
                        ChatMessage(role="assistant", text=answer, echo=final_turn.echo),
                    )
                if own_prefix:
                    extra_payload["prefix_messages"] = [m.model_dump(mode="json") for m in own_prefix]
            put("assistant", answer_entry(answer_id, answer, executed, extra_payload))
            if deps.memory is not None:
                deps.memory.index_turn(info=info.model_copy(update={"page_id": ctx.page_id}), turn_index=len(state.turns),
                                       user_message_id=mid, answer_message_id=answer_id,
                                       user_text=msg.text,
                                       # a 「好」 this turn may have confirmed a forget; 「已忘掉…」 is no memory of it
                                       answer_text=forgotten_of(deps.memory.store, info.user_id).answer(
                                           msg.text, plain_marks(answer)),
                                       concept_ids=concepts, at=deps.clock())
            if deps.wrapups is not None:
                deps.wrapups.opened(info)
            _post_turn_async_compact(deps, info, policy, names.language)
            tlog.answered = True
            yield from tlog.flush()
        except Cancelled as exc:      # he stopped it (module doc)
            yield from tlog.flush()
            yield from tlog.cut_text(getattr(exc.__cause__, "partial_text", None), bool(asked))
            answer_id, executed, stopped = deps.new_id("msg"), tlog.tools_done, True
            put("assistant", answer_entry(answer_id, "".join(pos.parts), executed, {"stopped": True}))
            tlog.answered = True
        except Exception as exc:  # noqa: BLE001 - mapped to an ErrorEv code
            yield from tlog.failed_turn(exc, asked=bool(asked))
            return

        # 7. question as evidence, once
        yield from tlog.observe(mid)
        # 8.
        cards, earlier = _attachment_cards(deps, info.user_id, msg, attached, bool(actions))
        yield Done(message_id=answer_id, tool_calls=executed, llm_calls=len(calls), confirmed=tlog.confirmed,
                   cost_usd=spent(), attachments=cards, session_attachments=earlier,
                   stopped=stopped)
    except GeneratorExit:
        tlog.closed()
        raise
