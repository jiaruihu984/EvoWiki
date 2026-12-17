"""Reading assistant shared contracts (plan rev 3.2 §9.1). Pure data and one Protocol — no IO, no LLM.

Lanes build against these types in parallel:
  F1 (loop)     runs turns: model → tool calls → results → model, streams `AssistantEvent`s;
  F2 (tools)    implements `Tool`s;
  F3 (UIs)      speak the HTTP shapes at the bottom and render the events.
Changing a type here is a cross-lane change: do it in its own commit and tell the other lanes."""

from datetime import datetime
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from evowiki.agent.tools import (
    ActionItem,
    ProposalDraft,
    Source,
    ToolEffect,
)
from evowiki.contracts.memory import MemoryConflictOut
from evowiki.conversation.contracts import AttachmentOut, MessageIntent, ProposalChange, Selection
from evowiki.llm.usage import Area

# ---- streamed events (SSE `event:` = type) ----

class _Ev(BaseModel):
    model_config = ConfigDict(frozen=True)


class TextDelta(_Ev):
    """Answer text. `at` (character position in the turn's answer): the client keeps
    `answer[:at]` and appends `text`, so a resent or corrected piece replaces what was shown
    from there on (spec 2026-10-15 §3); None appends."""

    type: Literal["text_delta"] = "text_delta"
    text: str
    at: int | None = Field(default=None, ge=0)


class ToolStart(_Ev):
    type: Literal["tool_start"] = "tool_start"
    call_id: str
    name: str
    effect: ToolEffect
    summary: str = ""                   # e.g. the search query, for the UI
    # the row while the call runs, one plain-Chinese line (conversation/status_line.py)
    label: str = Field(default="", max_length=200)


class StatusLine(_Ev):
    """What the assistant is doing right now, one short plain-Chinese line (conversation/status_line.py),
    sent when a tool call starts (before its `tool_start`, if any). The UI shows it under the
    question in place of the previous one until answer text arrives or that call ends; it is
    never logged or replayed."""

    type: Literal["status"] = "status"
    text: str = Field(min_length=1, max_length=200)


class ToolEnd(_Ev):
    type: Literal["tool_end"] = "tool_end"
    call_id: str
    ok: bool
    sources: tuple[Source, ...] = ()
    # the row once done (conversation/tool_rows.py): what was done, the group it folds into with the
    # calls next to it, that group's line ({n} calls, {k} different items), the result titles
    # behind a click, and the sources the answer can cite
    label: str = Field(default="", max_length=200)
    group: str = Field(default="", max_length=40)
    group_label: str = Field(default="", max_length=60)
    items: tuple[str, ...] = ()
    refs: tuple[Source, ...] = ()


class ProposalEvent(_Ev):
    type: Literal["proposal"] = "proposal"
    proposal_id: str
    draft: ProposalDraft
    change: ProposalChange | None = None


class ActionEvent(_Ev):
    """An action tool wrote a ledger row (a draft to confirm, or an action done): the card the chat
    shows. Re-sent with a new `status` when a later tool changes that row (undo)."""

    type: Literal["action"] = "action"
    content_hash: str = ""
    action_id: str
    kind: str
    title: str
    goal_title: str | None = None       # goal_new's summarized topic, separate from the action heading
    items: tuple[ActionItem, ...] = ()
    status: str = "proposed"
    confirm: bool = False
    can_undo: bool = False
    # the waiting draft this one replaced (a goal's blocks edited in chat; "" = none): the
    # client marks only that card 已换成新的分法
    replaces: str = ""
    # the page this row changes (None = none): a change made in the chat moves that page's note too
    page_id: str | None = None


class AskEvent(_Ev):
    """The assistant asks the learner (a pausing tool, e.g. ask_user): the turn ends on it (`done`
    follows) and waits for nothing. His next message, typed or an option he clicked (sent as his
    message, through the normal send), resumes that turn: the server sees the session's pending
    question. Any message clears it; one that does not answer it is answered as a new request.
    `kind` names the payload's type: ask_user's is `{question, options}` (options empty: he types
    the answer)."""

    type: Literal["ask"] = "ask"
    call_id: str
    kind: str
    payload: dict[str, Any]


class CellChange(_Ev):
    cell: str
    from_band: str
    to_band: str


class Observed(_Ev):
    """After the turn: the deterministic question-as-evidence step (§9.1 point 4)."""

    type: Literal["observed"] = "observed"
    observations: int
    changes: tuple[CellChange, ...] = ()


class Done(_Ev):
    type: Literal["done"] = "done"
    message_id: str
    tool_calls: int
    llm_calls: int
    cost_usd: float | None = None
    attachments: tuple[AttachmentOut, ...] = ()   # this turn's attachments, as on its user message
    # after an action in the turn: the session's earlier attachments as they are now (an action may
    # have given one a use, 「刚才那份是往年题」); the UI updates every card of each source
    session_attachments: tuple[AttachmentOut, ...] = ()
    stopped: bool = False   # he stopped this answer: what was shown is all of it (assistant.loop)
    # his 「好」 decided a card of an earlier turn (no event names it): the client reads its cards again
    confirmed: bool = False


class ErrorEv(_Ev):
    type: Literal["error"] = "error"
    code: Literal["budget_exceeded", "tool_limit", "llm_unavailable", "llm_busy", "llm_timeout",
                  "reasoning_unsupported", "bad_request", "needs_vision", "refused", "internal"]
    retryable: bool
    # for logs only; UIs show their own copy per code, except llm_busy, llm_timeout,
    # needs_vision, budget_exceeded and refused: the text to show (「请切换模型重试」: the composer has a
    # model picker, 「请切换模型重试」, 「这张图片现在看不了」; refused: why the tool a turn runs
    # itself (learn_goal's new_goal) did nothing, e.g. 「请切换模型重试」)
    detail: str = ""
    # answer text was already shown and stays: the answer broke off here (spec 2026-10-15 §4)
    interrupted: bool = False


AssistantEvent = Annotated[
    TextDelta | StatusLine | ToolStart | ToolEnd | ProposalEvent | ActionEvent | AskEvent
    | Observed | Done | ErrorEv,
    Field(discriminator="type")]


# ---- HTTP shapes ----

class SessionCreateIn(BaseModel):
    page_id: str | None = None
    note_concept_id: str | None = None


class SessionCreateOut(BaseModel):
    session_id: str


MAX_ATTACHMENTS = 50
"""Attachments on one message: a runaway guard only, not a product limit."""


RETEACH_INTENT = "reteach_section"              # 「重讲这一节」 as 标记为不会 leaves it in the composer
CONFLICTS_INTENT = "resolve_memory_conflicts"   # 「处理」 on 个性化's 待确认的记忆 card


RoughMark = Literal["know", "partly", "dont"]


class ReplyData(BaseModel):
    """The structured answer a card sends with the learner's message that answers it: the ask_rough
    摸底 grid's marks, block id -> 掌握 (know) / 熟悉 (partly) / 不会 (dont); a block left unmarked
    is skipped. Read only when the message resumes a waiting ask_rough (else ignored)."""

    model_config = ConfigDict(extra="forbid")

    marks: dict[Annotated[str, Field(min_length=1, max_length=200)], RoughMark] = Field(
        default_factory=dict, max_length=60)


class MessageIn(BaseModel):
    """POST /assistant/sessions/{id}/messages → SSE stream of AssistantEvent. `attachments`: the
    source ids sent with this message (ready or partial; still reading → 409). Text may be empty
    when there are attachments; neither → 422.

    `intent`: "chat" (the model infers what the message wants) or "learn_goal" (学点新的 → 开始:
    the turn runs new_goal with `goal` itself and `text` as his words — the form's goal and 背景
    line, as the chat shows them —, then the model writes the tail) or "diagnose" (a goal's
    diagnosis starts in the chat: the turn loads the diagnosis tools and calls ask_rough itself on
    `draft_id`, the diagnosis of the card he clicked, never his newest open one; stage 3 T11) or "resolve_memory_conflicts" (「处理」 on 个性化's 待确认的记忆 card:
    the turn loads the 冲突 Skill and reads his open groups first) or "reteach_section" (the turn loads
    edit-wiki's page reference first, so 重讲 comes out as a draft of the quoted section). `goal` belongs to learn_goal only, which
    needs a goal and takes no selection or attachments (422 otherwise)."""

    message_id: str | None = Field(default=None, pattern=r"^msg_[0-9a-f]{20}$")
    text: str = Field(default="", max_length=4000)
    selection: Selection | None = None
    # the EvoWiki page whose note is open in the editor as he sends (any session: a free chat read back from 历史对话
    # too); None = no EvoWiki note open. The turn's 当前页 (else the session's own page).
    page_id: str | None = Field(default=None, min_length=1, max_length=200)
    attachments: tuple[Annotated[str, Field(min_length=1, max_length=200)], ...] = Field(
        default=(), max_length=MAX_ATTACHMENTS)
    intent: MessageIntent = "chat"
    # no caps of their own: they are the parts of `text` (what the chat shows), whose limit is the message's
    goal: str = ""
    # intent diagnose only (needed there): the diagnosis this message starts
    draft_id: str | None = Field(default=None, min_length=1, max_length=200)
    # the answer of the card this message answers (the ask_rough grid; `text` is only his bubble)
    reply_data: ReplyData | None = None

    @model_validator(mode="after")
    def _something(self) -> "MessageIn":
        if not self.text.strip() and not self.attachments:
            raise ValueError("a message needs text or an attachment")
        if self.intent == "learn_goal":
            if not self.goal.strip():
                raise ValueError("learn_goal needs a goal")
            if self.selection is not None or self.attachments:
                raise ValueError("learn_goal takes no selection or attachments")
        elif self.goal:
            raise ValueError("goal belongs to intent learn_goal")
        if (self.intent == "diagnose") != (self.draft_id is not None):
            raise ValueError("draft_id belongs to intent diagnose, which needs one")
        return self


DETAIL_MAX = 500
"""The longest failure detail kept on a decision / proposal state (characters)."""

class SessionSummaryOut(BaseModel):
    """One row of GET /assistant/sessions (the history list)."""

    session_id: str
    title: str                          # first user message, trimmed (see `conversation_title`)
    page_id: str | None
    page_title: str                     # "" when the session has no page or the page is gone
    note_concept_id: str | None
    created_at: datetime
    last_activity_at: datetime          # newest entry of the conversation, else created_at
    message_count: int                  # user + assistant messages, as SessionOut.messages


class SessionListOut(BaseModel):
    """GET /assistant/sessions: newest activity first; empty conversations are not listed."""

    sessions: tuple[SessionSummaryOut, ...]


class ForgetRuleOut(BaseModel):
    """A teaching rule whose words came from the session (its evidence is never shown)."""

    item_id: str
    text: str
    authority: str                      # "user" | "pending" | ...


class ForgetFactOut(BaseModel):
    """A profile line the session gave."""

    key: str
    section: str
    text: str


class ForgetSessionOut(BaseModel):
    """Another session with turns that used this one's content (their answers will read as
    removed; his words stay)."""

    session_id: str
    title: str
    turns: int


class ForgetMaterialOut(BaseModel):
    """A material the session used: tick it to delete it from the library too; unticked it
    stays (only its tie to this session goes). `used_by`: where else it is used
    (session:<id> / page:<id> / goal:<id> / node:<id>)."""

    source_id: str
    title: str
    in_use_elsewhere: bool
    used_by: tuple[str, ...]


class ForgetPreviewOut(BaseModel):
    """GET /assistant/sessions/{id}/forget-preview: what the delete dialog lists. `rules` /
    `facts`: tick the ones to revoke with it; the others stay in force (`note`)."""

    rules: tuple[ForgetRuleOut, ...]
    facts: tuple[ForgetFactOut, ...]
    tainted_sessions: tuple[ForgetSessionOut, ...]
    memory_counts: dict[str, int]
    materials: tuple[ForgetMaterialOut, ...]
    note: str


class ForgetIn(BaseModel):
    """DELETE /assistant/sessions/{id}: the rules / profile lines he ticked to revoke too."""

    model_config = ConfigDict(extra="forbid")

    revoke_rule_ids: list[str] = Field(default_factory=list, max_length=200)
    revoke_fact_keys: list[str] = Field(default_factory=list, max_length=200)
    delete_source_ids: list[str] = Field(default_factory=list, max_length=200)


class ForgetPendingOut(BaseModel):
    """A session whose delete was asked and has not finished (retried automatically); it is no
    longer listed in GET /assistant/sessions and its content is not shown."""

    session_id: str
    state: Literal["requested", "deleting", "failed"]
    requested_at: datetime


class ForgetPendingListOut(BaseModel):
    """GET /assistant/forget-requests: the 「删除中」 sessions, oldest request first."""

    sessions: tuple[ForgetPendingOut, ...]


class ForgetOut(BaseModel):
    """DELETE result: 200 `committed`; 202 `failed` = recorded, finished by a retry (`detail`)."""

    state: Literal["committed", "failed"]
    detail: str = ""


# ---- possibly conflicting memories (memory/conflicts.py; 个性化 「可能矛盾的记忆」) ----

class MemoryConflictListOut(BaseModel):
    """GET /assistant/memory/conflicts: the open groups (all of whose entries still exist)."""

    conflicts: list[MemoryConflictOut]


class MemoryConflictResolveIn(BaseModel):
    """POST /assistant/memory/conflicts/{id}: `keep` one entry (「保留这条」: the others go out of
    force, each its own normal way; undoable from the activity log), or `keep_both` (「两条都保留」:
    nothing changes; the group is not raised again)."""

    model_config = ConfigDict(extra="forbid")

    keep: str | None = Field(default=None, min_length=1, max_length=200)
    keep_both: bool = False

    @model_validator(mode="after")
    def _one(self) -> "MemoryConflictResolveIn":
        if (self.keep is None) == (not self.keep_both):
            raise ValueError("give exactly one of keep / keep_both")
        return self


class MemoryConflictResolveOut(BaseModel):
    """`action_id`: for `keep`, the activity-log row (kind memory_conflict_resolve) whose undo
    puts the others back and reopens the group (the usual action undo); None for keep_both."""

    conflict_id: str
    status: Literal["kept_both", "resolved"]
    action_id: str | None = None


class ProposalDecisionOut(BaseModel):
    """POST /assistant/proposals/{id}/accept|reject. On accept the page change goes through the
    Phase 1 minimal patch; `applied` lists the section ids written; `action_id` / `can_undo`: its
    ledger row, which the card's 撤销 undoes."""

    proposal_id: str
    status: Literal["accepted", "rejected", "already_decided", "failed"]
    applied: tuple[str, ...] = ()
    detail: str = ""
    action_id: str = ""
    can_undo: bool = False


class KnownItemOut(BaseModel):
    """GET /assistant/actions/{id}/confirm: the one confirm question after 「这个我早会了」 (the key
    is not sent)."""

    stem: str
    options: tuple[str, ...]


class KnownAnswerOut(BaseModel):
    correct: bool
    correct_index: int
    undone: bool
    message: str


class LevelOut(BaseModel):
    """A concrete reasoning option supported by this model."""

    reasoning: str
    name: str


class ModelOut(BaseModel):
    """One model of the composer's picker (runtime.models): `name` is shown in the picker only;
    `reason` (when not `available`) behind its ?."""

    id: str
    name: str
    provider: str
    provider_name: str
    available: bool
    reason: str = ""
    levels: tuple[LevelOut, ...] = ()   # the thinking levels it has (the picker's second section)
    vision: bool = False
    priced: bool = True   # False: no price known; its spend is not counted toward the USD limits


class AreaModelOut(BaseModel):
    """One area's pick (设置 · 模型): the model its calls use and their thinking level."""

    area: Area
    current: str | None
    reasoning: str | None


class ModelsOut(BaseModel):
    """GET /assistant/models: every model the server knows; `current` / `reasoning`: the requested
    area's (the assistant's by default: the composer's picker); `areas`: every area's."""

    models: tuple[ModelOut, ...]
    current: str | None          # None: no model can be routed at all
    reasoning: str | None
    areas: tuple[AreaModelOut, ...] = ()


class ModelIn(BaseModel):
    """A pick for one area, or for every area (`all`: 首次设置): the model, the thinking level, or
    both (at least one). With `all`, the assistant's current model is the base of a level-only pick."""

    model_config = ConfigDict(extra="forbid")

    area: Area | Literal["all"] = "assistant"
    model: str | None = Field(default=None, min_length=1, max_length=256)
    reasoning: str | None = Field(default=None, min_length=1, max_length=32)

    @model_validator(mode="after")
    def _one(self) -> "ModelIn":
        if self.model is None and self.reasoning is None:
            raise ValueError("pick a model or a reasoning level")
        return self
