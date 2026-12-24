
import threading
from collections import OrderedDict
from collections.abc import Callable, Collection, Sequence
from contextlib import AbstractContextManager, nullcontext
from dataclasses import dataclass, field
from datetime import datetime
from functools import wraps
from typing import Any
from zoneinfo import ZoneInfo

from evowiki.agent.compact import CompactPolicy
from evowiki.agent.tools import Tool
from evowiki.agent.trace import NO_TRACE, TraceSink
from evowiki.assistant.attachments import (
    ONLY_FILES_ASK,
    AttachmentReader,
    Plan,
)
from evowiki.assistant.carryover import CarryOver, render_carry
from evowiki.assistant.citations import CitationReader, NoCitations
from evowiki.assistant.compact import (
    ASKED_NOTE,
    DEFAULT_POLICY,
    STOPPED_NOTE,
    history_tokens,
)
from evowiki.assistant.contracts import (
    MessageIn,
)
from evowiki.assistant.ports import (
    AssistantData,
    PageView,
)
from evowiki.assistant.skills import library
from evowiki.assistant.turn_skills import collapse_stale_skill_outputs
from evowiki.behavior.apply import AssistantContext
from evowiki.contracts.fence import fence
from evowiki.contracts.memory import MEMORY_PRIORITY_RULE
from evowiki.conversation.forgotten import FORGOT_LINE, MASKED
from evowiki.conversation.session import (
    SessionInfo,
    SessionState,
    SessionStore,
    Turn,
)
from evowiki.conversation.status_line import (
    StatusNames,
)
from evowiki.goals.context import (
    ContextOverBudget,
    Part,
    assemble,
    digest_line,
    estimate_tokens,
    rank_pages,
)
from evowiki.goals.language import language_rule
from evowiki.goals.page_reader import READ_SCOPE
from evowiki.i18n import language_context
from evowiki.llm.chat import (
    ChatMessage,
    StreamSink,
    TextPart,
)
from evowiki.llm.chat import Part as ChatPart
from evowiki.llm.gateway import Gateway
from evowiki.llm.usage import Account
from evowiki.memory.ports import MemoryPorts

from .prompts import HERE_LINE, NOTES_HEAD, NOWHERE_LINE, PAGE_MAX, SYSTEM

ToolFactory = Callable[[SessionInfo, datetime], Sequence[Tool]]


# (base_index, base_at, prefix) -> the StreamSink of one model call
LiveSource = Callable[[int, int, str], StreamSink]


@dataclass
class _Pos:
    index: int = 0                    # events handed to the consumer so far
    at: int = 0                       # characters of answer text committed so far
    parts: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class FrozenMemorySnapshot:
    """Epoch-frozen `<memory_snapshot>` captured once per `(session_id, epoch, forget_generation)`."""

    epoch: int
    forget_generation: int
    snapshot: str
    as_of_seq: int


class EpochSnapshotCache:
    """Thread-safe, bounded per-session cache holding the epoch-frozen `<memory_snapshot>`.

    Within a single epoch (until compaction, restart, or a `forget_generation` bump), the cached
    snapshot is reused verbatim so cross-turn prompt-cache prefixes remain byte-identical while
    mid-epoch `remember` writes flow into the user-message delta tail."""

    def __init__(self, *, max_entries: int = 1024) -> None:
        self._lock = threading.Lock()
        self._entries: OrderedDict[str, FrozenMemorySnapshot] = OrderedDict()
        self._max_entries = max(1, max_entries)

    def get_or_freeze(
        self,
        session_id: str,
        *,
        epoch: int,
        forget_generation: int,
        as_of_seq: int,
        load: Callable[[], str],
    ) -> FrozenMemorySnapshot:
        with self._lock:
            cached = self._entries.get(session_id)
            if (
                cached is not None
                and cached.epoch == epoch
                and cached.forget_generation == forget_generation
            ):
                self._entries.move_to_end(session_id)
                return cached
        text = load()
        entry = FrozenMemorySnapshot(
            epoch=epoch,
            forget_generation=forget_generation,
            snapshot=text,
            as_of_seq=as_of_seq,
        )
        with self._lock:
            cached = self._entries.get(session_id)
            if (
                cached is not None
                and cached.epoch == epoch
                and cached.forget_generation == forget_generation
            ):
                self._entries.move_to_end(session_id)
                return cached
            self._entries[session_id] = entry
            self._entries.move_to_end(session_id)
            while len(self._entries) > self._max_entries:
                self._entries.popitem(last=False)
            return entry

    def invalidate(self, session_id: str) -> None:
        with self._lock:
            self._entries.pop(session_id, None)

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()


@dataclass
class TurnDeps:
    """`tools` is either a fixed list (tests) or a factory called once per turn with the
    session and the turn's start time; the turn uses that one list for all its model calls
    (real tools are built per user per turn and must never be reused across turns)."""

    gateway: Gateway
    tools: Sequence[Tool] | ToolFactory
    store: SessionStore
    data: AssistantData
    new_id: Callable[[str], str]
    clock: Callable[[], datetime]
    compaction: CompactPolicy = DEFAULT_POLICY
    # chat attachments (materials): a turn of a session with attachments needs
    # `attachments` and `sees_images` (missing -> the turn fails; nothing is guessed).
    # `sees_images(account)`: the main gateway's assistant model can look at images directly;
    # otherwise `vision_transcriber` uses the explicitly configured `vision` role (or fails
    # closed with `needs_vision`).
    attachments: AttachmentReader | None = None
    sees_images: Callable[[Account | None], bool] | None = None
    vision_transcriber: Any = None
    trace: TraceSink = NO_TRACE       # each turn's model ↔ tools loop is a run in it
    # held open for the whole turn with the user id: the wiki ports share one snapshot per turn
    # (`wikiapp.repo.TurnRepo.turn`); the default shares nothing
    turn_scope: Callable[[str], AbstractContextManager[Any]] = lambda _uid: nullcontext()
    # cross-session memory (memory/): each answered turn is indexed; None = no memory
    memory: MemoryPorts | None = None
    # AutoDream, in the background (assistant/wrapup.py); None: none
    wrapups: Any = None
    # the action ledger (actions.ledger.ActionLedger) a 「好」 confirms a draft card through, and the
    # undo / pending line reads; None: no draft can be confirmed from chat
    ledger: Any = None
    timezone: Callable[[str], str] = lambda _uid: "Asia/Shanghai"   # user id -> his zone
    # the learner's materials, what an answer's citations are checked against (assistant.citations)
    citations: CitationReader = field(default_factory=NoCitations)
    # G5.4 single-flight background pre-compactor (None: legacy synchronous maintain only)
    async_compactor: Any = None
    # G5.C epoch-frozen `<memory_snapshot>` cache scoped to this assistant instance
    memory_cache: EpochSnapshotCache = field(default_factory=EpochSnapshotCache)


def _turn_language(function):
    @wraps(function)
    def localized(deps: TurnDeps, info: SessionInfo, *args, **kwargs):
        language = deps.data.language(info.user_id)
        iterator = function(deps, info, *args, **kwargs)
        try:
            while True:
                # Rebind per advancement: streaming adapters may use different copied contexts.
                with language_context(language):
                    try:
                        event = next(iterator)
                    except StopIteration:
                        return
                yield event
        finally:
            with language_context(language):
                iterator.close()
    return localized


def _one_line(text: str) -> str:
    return " ".join(text.split())


def _question(text: str) -> str:
    """The question the model reads: an attachments-only message asks what the attachment is."""
    return text if text.strip() else ONLY_FILES_ASK


def clip_selection(text: str, selection_max: int) -> str:
    """The selected text as placed in context: whole up to `selection_max` characters (the default
    is the most a message may carry, so it never cuts); a longer one - only when a harness pack
    set a lower value - keeps its head and says so, so the model never takes a cut quote for the
    whole (fail closed: no silent truncation)."""
    if len(text) <= selection_max:
        return text
    return f"{text[:selection_max]}……（选中的文字共 {len(text)} 字，这里只放了前 {selection_max} 字）"


QUESTION_HEAD = "他问："
QUOTE_HEAD = "他选中的文字："
PARAGRAPH_HEAD = "选中文字所在的段："
PAGE_HEAD = "当前页正文（已提供，不用再读）："
PAGE_LEFT = "这些段没放下或没放全，要用时 read_page 读（section_id 写段 id，不用给 page_id）："


def _quote(selection: str, paragraph: str | None = None) -> TextPart:
    """The selected text (and its paragraph) as material: a part of its own, fenced like an
    attachment, so nothing in it reads as the learner's words."""
    text = f"{QUOTE_HEAD}\n{fence(selection)}"
    if paragraph:
        text += f"\n\n{PARAGRAPH_HEAD}\n{fence(paragraph)}"
    return TextPart(text=text)


def _page_part(page: PageView, page_max: int = PAGE_MAX) -> TextPart | None:
    """The 当前页 as a fenced material part: its sections in order while they fit in `page_max`, the
    rest by section id and heading (read_page reads them). None: nothing written yet."""
    shown: list[str] = []
    left: list[str] = []
    room = page_max
    for n, s in enumerate(page.sections, 1):      # he says 「第二节」: the number is given, not counted by the model
        if not s.body:
            continue
        if not left and (len(s.body) <= room or not shown):
            shown.append(f"## {s.heading}（第 {n} 节，段 id：{s.section_id}）\n{s.body[:room]}")
            room -= min(len(s.body), room)
            if len(s.body) <= page_max:
                continue
        left.append(f"- {s.section_id} · {s.heading}（第 {n} 节）")
    if not shown and not page.checks:
        return None
    text = "\n\n".join(shown)
    if page.checks:
        text += "\n\n确认题状态（独立于正文）：\n" + "\n".join(page.checks)
    if left:
        text += f"\n\n{PAGE_LEFT}\n" + "\n".join(left)
    here = f"这一页是《{page.title}》：读它、改它都不用写是哪一页；正文里的链接指的是别的页。"
    return TextPart(text=f"{PAGE_HEAD}\n{here}\n{READ_SCOPE}\n{fence(text)}")


def _asked(question: str) -> str:
    return f"{QUESTION_HEAD}\n{question}"


def _history_user(t: Turn, selection_max: int) -> tuple[tuple[ChatPart, ...], str]:
    """A past question as the model sees it: a one-line quote of the selection as a material
    part, and the question."""
    text = _question(t.user_text) if t.attachments else t.user_text
    sel = (t.selection or {}).get("text")
    if not sel:
        return (), text
    return (_quote(clip_selection(_one_line(sel), selection_max)),), text


def quotes_wrong_answer(msg: MessageIn) -> bool:
    """The question quotes a check the learner got wrong: the 看不懂 follow-up sends the question
    as the selection, `题目：…\\n…我选的：…\\n正确答案：…` (wikiapp.followup._quote; the plugin's
    quoteIsQuestion recognises the same shape). A recall-cue quote or an EvoUI block label is
    not a wrong option, so it gets no Bridge order."""
    sel = msg.selection
    if sel is None:
        return False
    return sel.kind == "wrong_answer"


def _paragraph(page: PageView | None, msg: MessageIn, paragraph_max: int) -> str | None:
    if page is None or msg.selection is None:
        return None
    sel = msg.selection
    sec = next((s for s in page.sections if sel.text in s.body), None)
    if sec is None and sel.heading:
        sec = next((s for s in page.sections if s.heading == sel.heading), None)
    return sec.body[:paragraph_max] if sec is not None else None


def _live_from(state: SessionState) -> int:
    """The first turn index the turn's history carries verbatim (`_context`): `first_kept`."""
    return state.first_kept


def _prefix_mentions_forgotten(msgs: Sequence[ChatMessage], words: Sequence[str]) -> bool:
    if not words:
        return False
    for m in msgs:
        if any(w in m.text for w in words):
            return True
        for p in m.parts:
            pt = getattr(p, "text", None)
            if isinstance(pt, str) and any(w in pt for w in words):
                return True
    return False


def _strip_forgot_line(msgs: list[ChatMessage]) -> list[ChatMessage]:
    """Remove `FORGOT_LINE` from historical `origin="memory"` messages when a forget was undone."""
    out: list[ChatMessage] = []
    for m in msgs:
        if m.origin == "memory" and FORGOT_LINE in m.text:
            cleaned = "\n\n".join(
                chunk for chunk in m.text.split("\n\n") if chunk.strip() != FORGOT_LINE
            ).strip()
            if cleaned:
                out.append(m.model_copy(update={"text": cleaned}))
            continue
        out.append(m)
    return out


def _replay_turn_prefix(
    t: Turn,
    files: tuple[ChatPart, ...],
    *,
    forgot_active: bool,
    forgotten_words: Sequence[str],
) -> list[ChatMessage] | None:
    """Replay a past turn's persisted canonical messages within the current epoch, re-attaching
    its attachment parts and honouring active forget masks."""
    if not t.prefix_messages:
        return None
    if (
        forgotten_words
        and not any(w in t.user_text for w in forgotten_words)
        and _prefix_mentions_forgotten(t.prefix_messages, forgotten_words)
    ):
        return None
    msgs = list(t.prefix_messages)
    if not forgot_active:
        msgs = _strip_forgot_line(msgs)
    if files:
        idx = next((i for i, m in enumerate(msgs) if m.role == "user" and m.origin != "memory"), None)
        if idx is not None:
            msgs[idx] = msgs[idx].model_copy(update={"parts": (*files, *msgs[idx].parts)})
    return msgs


def visible_history(state: SessionState, until: str | None = None) -> SessionState:
    """The slice of `state` whose turns are sent verbatim in `_context` (stopping before `until`
    on a resume turn, since the paused turn's own messages are restored separately)."""
    kept = state.turns[state.first_kept:]
    if until is not None:
        kept = kept[:next((i for i, t in enumerate(kept) if t.message_id == until), len(kept))]
    if len(kept) == len(state.turns) - state.first_kept:
        return state
    return state.model_copy(update={"turns": state.turns[:state.first_kept + len(kept)]})


def _context(deps: TurnDeps, info: SessionInfo, msg: MessageIn,
             state: SessionState, carry: CarryOver, ctx: AssistantContext,
             policy: CompactPolicy, att: Plan | None = None,
             rules: str = "", turn_rule: str = "", ops_line: str = "",
             until: str | None = None,
             memory_snapshot: str | None = None,
             memory_deltas: Sequence[str] = (),
             tail_notes: str = "",
             *,
             idle_expired: bool = False,
             active_skills: Collection[str] = (),
             active_refs: Collection[str] = (),
             forgotten_words: Sequence[str] = (),
             ) -> tuple[str, list[ChatMessage], "_Asked", StatusNames]:
    """The system prompt, every answered turn from `first_kept` as chat messages, and this
    turn's user message (built once per turn). assistant@v5, for prompt caching: the system holds
    only what stays the same for the whole session (SYSTEM, the language rule, the frozen
    `<memory_snapshot>`, static CORE_RULES), so every turn reads it from the cache; the per-turn
    context pack (K, ranked pages), dynamic skill tail_notes, the Bridge order and, last, the
    question go into this turn's user message, the selection and its paragraph into a material
    part before it (`_quote`). Within an epoch, past turns replay their persisted canonical
    messages byte-identically (re-attaching attachment parts) and collapse inactive skill outputs
    only when >300s cache TTL expires (`idle_expired`). Compaction handoff (`state.summary`) lives
    at `messages[0]` and only refreshes on epoch compaction; `render_carry(carry)` and
    `FORGOT_LINE` always go in the current turn's incremental tail, never mutating `messages[0..k]`
    mid-epoch. `until`: a resumed run's first user message (session.PendingAsk): the history stops
    before that turn (the run's own messages follow)."""
    data, uid = deps.data, info.user_id
    lang = data.language(uid)
    parts: list[Part] = []
    here = current_page_id(info, msg)
    page = data.page(uid, here) if here else None
    quote: tuple[ChatPart, ...] = ()
    if msg.selection is not None:
        sel = clip_selection(msg.selection.text, ctx.selection_max)
        if msg.selection.heading:
            sel += f"\n（所在小节：{msg.selection.heading}）"
        quote = (_quote(sel, _paragraph(page, msg, ctx.paragraph_max)),)
    written = _page_part(page) if page is not None else None
    if written is not None:
        quote = (*quote, written)
    concepts: tuple[str, ...] = (page.concepts if page is not None
                                 else (info.note_concept_id,) if info.note_concept_id else ())
    if concepts:
        k = data.k_text(uid, concepts)
        if k.strip():
            parts.append(Part(name="k", header="他在相关概念上的掌握估计（内部参考，回答里不提 K，不报 m/u 数字或编号）", items=(k,)))
    digests = data.pages(uid)
    ranked = rank_pages(digests, concepts, data.prereqs(uid, concepts),
                        exclude=(page.page_id,) if page is not None else ())
    # what the status line can name without another read (conversation/status_line.py)
    names = StatusNames(
        language=lang,
        pages={**{d.page_id: d.title for d in digests},
               **({page.page_id: page.title} if page is not None else {})},
        current_page=page.page_id if page is not None else None,
        sections={s.section_id: i for i, s in enumerate(page.sections, 1)} if page else {})
    lines = tuple(digest_line(d) for d in ranked[:ctx.top_k_pages])
    if lines:
        parts.append(Part(name="pages", header="他的 Wiki 里相关的页面", items=lines))
    # a fact read now, ahead of whatever history says about the graph (live, PROMPT_VERSION v70)
    named = data.named_nodes(uid, msg.text)
    if named:
        parts.append(Part(name="nodes", header="他这句话说到的、图谱里现在有的点", items=named))
    pack = assemble(parts, ctx.context_budget)
    history: list[ChatMessage] = []
    visible = visible_history(state, until)
    kept = visible.turns[visible.first_kept:]
    if history_tokens(visible) > policy.hard_cap:
        raise ContextOverBudget("assistant history over the hard cap")
    # compaction handoff goes in messages[0] (NOT system) and ONLY changes at an
    # epoch compaction boundary; NEVER prepend or mutate messages[0..k] mid-epoch.
    if state.summary:
        history.append(
            ChatMessage(role="user", text=f"这次对话更早部分的交接：\n{state.summary}", origin="memory")
        )
    # a turn he forgot is not shown: a masked answer in the assistant's own voice gets echoed
    # (run 110422344bfc: the whole answer was the mask)
    answered = [t for t in kept if (t.answer is not None or t.stopped) and t.user_text != MASKED]
    for t in answered:
        files = att.parts.get(t.message_id, ()) if att is not None else ()
        replayed = _replay_turn_prefix(
            t, files, forgot_active=carry.forgot, forgotten_words=forgotten_words,
        )
        if replayed is not None:
            history.extend(replayed)
            continue
        quoted, text = _history_user(t, ctx.selection_max)
        history.append(ChatMessage(role="user", text=text, parts=(*files, *quoted)))
        answer = (t.answer or "") + "".join(ASKED_NOTE.format(q=q) for q in t.asks)
        if t.stopped:
            answer = (answer + STOPPED_NOTE).lstrip()
        history.append(ChatMessage(role="assistant", text=answer))
    if idle_expired and history:
        history = collapse_stale_skill_outputs(
            history, active_skills=active_skills, active_refs=active_refs,
        )
    if sum(estimate_tokens(m.text) for m in history if m.role != "tool") > policy.hard_cap:
        # Safety net when compaction failed repeatedly near hard_cap: fall back to compact
        # `(user, assistant)` history so non-tool history never exceeds `policy.hard_cap`.
        history = []
        if state.summary:
            history.append(
                ChatMessage(role="user", text=f"这次对话更早部分的交接：\n{state.summary}", origin="memory")
            )
        for t in answered:
            files = att.parts.get(t.message_id, ()) if att is not None else ()
            quoted, text = _history_user(t, ctx.selection_max)
            history.append(ChatMessage(role="user", text=text, parts=(*files, *quoted)))
            answer = (t.answer or "") + "".join(ASKED_NOTE.format(q=q) for q in t.asks)
            if t.stopped:
                answer = (answer + STOPPED_NOTE).lstrip()
            history.append(ChatMessage(role="assistant", text=answer))
    # carry-over and FORGOT_LINE always enter in the current turn's incremental tail (after
    # past turns, never inserted at messages[0]), and are skipped if already present verbatim in
    # the current epoch's history.
    has_carry = False
    if until is None:
        existing_memory = "\n".join(m.text for m in history if m.origin == "memory")
        carry_parts: list[str] = []
        rendered = render_carry(carry)
        if rendered and rendered not in existing_memory:
            carry_parts.append(rendered)
        if carry.forgot and FORGOT_LINE not in existing_memory:
            carry_parts.append(FORGOT_LINE)
        if carry_parts:
            history.append(ChatMessage(role="user", text="\n\n".join(carry_parts), origin="memory"))
            has_carry = True
    bridge = f"\n{turn_rule}" if turn_rule else ""
    snap_text = (
        memory_snapshot if memory_snapshot is not None
        else (deps.memory.memory_snapshot(uid) if deps.memory is not None else "")
    )
    mem_block = f"\n\n{snap_text}" if snap_text else ""
    delta_block = (
        "\n\n[本会话刚记住（本纪元增量）]\n" + "\n".join(memory_deltas)
        if memory_deltas else ""
    )
    statement = f"{att.statement}\n\n" if att is not None and att.statement else ""
    ops = f"{ops_line}\n\n" if ops_line else ""
    where = HERE_LINE.format(title=page.title) if page is not None else NOWHERE_LINE
    where = f"{where}\n{today_line(deps.clock().astimezone(ZoneInfo(deps.timezone(uid))))}"
    body = f"{statement}{where}\n\n{ops}{pack.render()}{delta_block}".rstrip()
    if tail_notes:
        body = f"{body}\n\n{tail_notes}" if body else tail_notes
    if bridge:
        body = f"{body}{bridge}"
    return (f"{SYSTEM}\n\n{MEMORY_PRIORITY_RULE}{rules}\n{language_rule(lang)}{mem_block}", history,
            _Asked(quote, body.rstrip(),
                   _asked(_question(msg.text)), concepts, has_carry=has_carry),
            names)


def today_line(now: datetime) -> str:
    """The date the turn runs on: without it 「下周三要考试」 cannot become a deadline, and a web search
    guesses the year. `now` is in his zone."""
    return f"今天是 {now:%Y-%m-%d}（星期{'一二三四五六日'[now.weekday()]}）。"


def current_page_id(info: SessionInfo, msg: MessageIn) -> str | None:
    """The turn's 当前页: the page whose note is open as he sends, else the session's own page."""
    return msg.page_id or info.page_id


@dataclass(frozen=True)
class _Asked:
    """This turn's user message: the selection as material parts, the context (attachment
    statement, page context pack, Bridge order) and the question, always last."""
    quote: tuple[ChatPart, ...]
    context: str
    question: str
    concepts: tuple[str, ...] = ()     # the turn's concepts (the page's, or the note's)
    has_carry: bool = False            # True when `_context` appended a turn-local carry memory msg

    def text(self, notes: Sequence[str] = ()) -> str:
        noted = f"{NOTES_HEAD}\n" + "\n\n".join(notes) if notes else ""
        return "\n\n".join(t for t in (self.context, noted, self.question) if t)

    def brief(self) -> str:
        """The whole message as one text, for a before-answer step."""
        return "\n\n".join([*(p.text for p in self.quote if isinstance(p, TextPart)),
                             self.text()])


def _turn_rule(msg: MessageIn) -> str:
    """A Skill rule for this turn only, by a code signal: the wrong-answer Bridge order (the
    assess Skill's `turn_rule` reference) when the question quotes a check he got wrong."""
    if not quotes_wrong_answer(msg):
        return ""
    s = library().get("assess")
    if s is None or s.turn_rule is None:
        raise RuntimeError("the assess Skill has no wrong-answer rule")     # fail closed
    return s.refs[s.turn_rule].body
