"""Session messages, ratings, proposals and attachments as read from the conversation log."""

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from evowiki.agent.tools import ActionCard, ProposalDraft, Source, ToolEffect, VisualCard
from evowiki.store.artifacts import ARTIFACT_PATTERN


class ProposalChange(BaseModel):
    """What a page-edit proposal changes, read when it was raised (an applied edit changes exactly
    this: `WikiApplier.apply` refuses once the section is no longer the one read here). Bodies as
    shown (`bot.diffs.shown_body`). `old_heading`: None for an added section."""

    old_heading: str | None = None
    old_body: str = ""
    new_body: str


# waiting: his next message answers it (the session's pending question); answered: a message came
AskStatus = Literal["waiting", "answered"]


class AttachmentRead(BaseModel):
    """How one attachment was given to the model in a turn (what the model was told in its
    「本会话的附件」 block). For debugging and tests: the UIs do not show it (no
    process text). `full`: the whole text; `toc`: the table of contents and each section's first
    line (the model reads more with read_source); `image`: the picture itself; `text_only`: only
    the text read from the picture; `unseen`: neither. `unseen_pages`: pages the model got nothing
    of (unreadable, or figure pages over the per-turn image cap)."""

    model_config = ConfigDict(frozen=True)

    mode: Literal["full", "toc", "image", "text_only", "unseen"]
    pages_total: int | None = None
    pages_read: int | None = None
    sections: int | None = None
    tokens: int | None = None
    unseen_pages: tuple[int, ...] = ()


class AttachmentOut(BaseModel):
    """A chat attachment (a material with use=ask, or any of the user's materials) on its user
    message. `deleted`: deleted or cleaned up (the row and title stay). `expires_at`: when the
    original is cleaned up (its newest use + 30 days, as the cleanup counts); None when it never
    is (it has a non-ask use, or a node links to it) or is already gone. `unreadable_pages`: pages nothing could be read from
    (the card says 「部分页读不出 · 第 a–b 页」). `chars`: characters of its text (「约 N 万字」;
    None while reading, for an image, or deleted). `read`: that turn's AttachmentRead (None when
    the turn never got that far). `importing`: an import run of it has not ended yet (the card
    shows 正在解析 + bar while it follows that run)."""

    model_config = ConfigDict(frozen=True)

    source_id: str
    title: str
    kind: str
    status: str
    deleted: bool
    uses: tuple[str, ...] = ()
    bytes: int = 0
    pages: int | None = None
    expires_at: datetime | None = None
    unreadable_pages: tuple[int, ...] = ()
    chars: int | None = None
    read: AttachmentRead | None = None
    importing: bool = False


class Selection(BaseModel):
    kind: Literal["text", "wrong_answer"] = "text"
    text: str = Field(min_length=1, max_length=4000)
    heading: str | None = Field(default=None, max_length=300)
    # the section version the text was selected from, as the client showed it (0091)
    artifact_id: str | None = Field(default=None, pattern=ARTIFACT_PATTERN)


MessageIntent = Literal["chat", "learn_goal", "diagnose", "reteach_section"]


class ToolCallOut(BaseModel):
    """One stored tool call of a turn, replayed with GET session (read from the log, no LLM call):
    the restored turn shows its tool line as a live one did. `summary` is the live ToolStart summary
    (the query / url), else the title of the one thing the call read."""

    call_id: str
    name: str
    effect: ToolEffect
    summary: str = ""
    ok: bool
    sources: tuple[Source, ...] = ()
    # the row as the live tool_end drew it (conversation/tool_rows.py)
    label: str = ""
    group: str = ""
    group_label: str = ""
    items: tuple[str, ...] = ()
    refs: tuple[Source, ...] = ()


AnswerChip = Literal["不对", "没帮上忙", "太啰嗦", "其他"]
"""A 👎's reasons for an answer."""
QuestionChip = Literal["问过了", "我说过不会", "问得看不懂", "没必要问"]
"""A 👎's reasons for a question the turn ended on (ask_user)."""
RatingChip = Literal[AnswerChip, QuestionChip]
RATING_NOTE_MAX = 200
"""The longest note kept with a rating (characters); a longer one is clipped."""


class RatingIn(BaseModel):
    """POST /assistant/sessions/{sid}/messages/{mid}/rating, `mid` = the assistant answer's
    message id (`Done.message_id` / an assistant `MessageOut.message_id`). `value` None clears the
    rating. Chips only with "down" (422 otherwise); the note is clipped to RATING_NOTE_MAX and
    dropped with a clear."""

    model_config = ConfigDict(extra="forbid")

    value: Literal["up", "down"] | None
    chips: tuple[RatingChip, ...] = Field(default=(), max_length=4)
    note: str = Field(default="", max_length=4000)

    @model_validator(mode="after")
    def _shape(self) -> "RatingIn":
        if self.chips and self.value != "down":
            raise ValueError("chips go only with a down rating")
        return self


class AskCardOut(BaseModel):
    """A question a turn ended on, as a restored turn shows it (read from the session log):
    `waiting` while no message came after it (a reload shows it answerable), else `answered`."""

    call_id: str
    kind: str
    payload: dict[str, Any]
    status: AskStatus


class RatingOut(BaseModel):
    """An answer's current rating (the latest one stored; latest wins). `value` None = cleared."""

    message_id: str                     # the assistant answer it rates
    value: Literal["up", "down"] | None
    chips: tuple[RatingChip, ...] = ()
    note: str = ""


class MessageOut(BaseModel):
    message_id: str
    role: Literal["user", "assistant"]
    text: str
    sources: tuple[Source, ...] = ()
    proposals: tuple[str, ...] = ()     # proposal ids raised in this message
    actions: tuple[str, ...] = ()       # ledger action ids the turn's tools wrote (SessionOut.actions).
    #   An undo turn's `undo` tool re-lists the id of the card it undid: that card is updated in
    #   place (same action_id, new status), not shown twice.
    selection: Selection | None = None  # user messages: the quote sent with it (replayable)
    tools: tuple[ToolCallOut, ...] = ()  # assistant messages: the turn's stored tool calls, in order
    attachments: tuple[AttachmentOut, ...] = ()  # user messages: what was attached, in order
    rating: RatingOut | None = None     # assistant messages: the current 👍 / 👎 (None: none or cleared)
    asks: tuple[AskCardOut, ...] = ()        # assistant messages: what the turn asked the learner
    draft_id: str | None = None             # intent diagnose: the diagnosis it started
    intent: MessageIntent | None = None     # user messages: how it was sent (learn_goal: 学点新的's 开始,
    #   diagnose: its 确认), as the session log stored it; None: a plain chat message
    card_at: int | None = None          # assistant messages: the offset in `text` where the turn's
    #   first action card goes (the length of the text streamed before the first action event);
    #   None: no card, or no text came before it (a replay renders text[:card_at] → cards → the rest)
    stopped: bool = False               # assistant messages: he stopped this answer (`text` may be "")


DECISION_INTERNAL = "internal"
"""`ProposalStateOut.detail` code for a failure that is not an ApplyRefused (no Chinese; UIs show
their generic copy)."""


class ProposalStateOut(BaseModel):
    """Latest decision on a proposal (failed included), returned with GET session; after a reload
    the UI restores each proposal card from it. `undone`: accepted, then the page change was
    undone in the ledger (the card says 已撤销). `action_id` / `can_undo`: the ledger row of an
    accepted edit, which the card's 撤销 undoes."""

    proposal_id: str
    status: Literal["accepted", "rejected", "failed", "undone"]
    applied: tuple[str, ...] = ()
    detail: str = ""                    # failed: the ApplyRefused reason or DECISION_INTERNAL
    action_id: str = ""
    can_undo: bool = False


class ProposalOut(BaseModel):
    """A proposal raised in a stored session: what the live `proposal` event carried (id +
    draft), so a resumed session can show the same card."""

    proposal_id: str
    draft: ProposalDraft
    change: ProposalChange | None = None


class SessionRecapOut(BaseModel):
    """The latest compaction as the learner sees it (compact@v7, conversation/summary.py): points he
    said he got (or answered right), points he said he didn't (or answered wrong) — both only
    with a checked message behind them —, what is left to do, and the accepted page edits. Plain
    items; the client words them. Never enters K."""

    understood: tuple[str, ...] = ()
    unclear: tuple[str, ...] = ()
    edits: tuple[str, ...] = ()


class SessionOut(BaseModel):
    """GET /assistant/sessions/{id}."""

    session_id: str
    page_id: str | None
    recap: SessionRecapOut | None = None   # compacted earlier turns; None = nothing to show
    messages: tuple[MessageOut, ...]
    decisions: tuple[ProposalStateOut, ...] = ()   # in the order proposals were first decided
    proposals: tuple[ProposalOut, ...] = ()        # every proposal raised, in raise order
    actions: tuple[ActionCard, ...] = ()           # every action card, in order, with the ledger's status
    visuals: tuple[VisualCard, ...] = ()           # interactive visual preview cards (show_visual)
    gone_sources: tuple[str, ...] = ()     # materials its answers cite that are deleted or cleaned up


MessageOut.model_rebuild()
SessionOut.model_rebuild()
