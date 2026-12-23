from typing import Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field

from evowiki.goals.contracts import SectionRole
from evowiki.goals.fold import LectureBeat
from evowiki.goals.reading_annotations import ReadingKey
from evowiki.store.artifacts import ARTIFACT_PATTERN

from .common import IDK, CellOut, Changed, ChangeOut, ConflictOut, DiffNoteOut, _In
from .sources import PageSourceOut as _PageSourceOut


class PageSourceOut(_PageSourceOut):
    page_offset: int | None = None


# ---- page ----
class CheckOut(BaseModel):
    stem: str
    options: list[str]
    answered: int | None = None          # the user's choice, -1 = 不知道
    correct_index: int | None = None     # only after answering
    correct: bool | None = None          # None before answering or for 不知道
    artifact_id: str | None = None       # this question's version (0091): sent back with the answer
    # what the user already said about this answer (the row under it is drawn with it chosen)
    followup: Literal["slip", "learned", "unclear", "sure", "vague", "guess"] | None = None


class CitationPassageOut(BaseModel):
    source_id: str
    source_title: str
    page: int | None
    printed_page: str
    quote: str
    has_locator: bool
    deleted: bool = False


class CitationGroupOut(BaseModel):
    id: str
    mark: str
    passages: list[CitationPassageOut]


class SectionOut(BaseModel):
    __module__ = __package__  # Keep the original qualified OpenAPI component name.

    id: str
    heading: str
    role: SectionRole
    cue: str
    body: str
    # Exact Markdown quotes + zero-based occurrence: the plugin maps rendered text, rather than
    # applying source offsets to DOM text (links, emphasis and MathJax have different lengths).
    keys: list[ReadingKey] = []
    note_body: str | None = None         # a hand edit, as the note shows it (SectionText.note_body)
    folded: bool
    fold_locked: bool
    foldable: bool
    pinned: bool
    changed: Changed | None = None
    why: str
    cells: list[CellOut]
    lookups: list[str] = []              # ⟦待查证：…⟧ items in body
    citations: list[CitationGroupOut] = []
    check: CheckOut | None = None
    # the version of this section's text shown (0091; None while unwritten): the client sends it
    # back with know / deeper / other, page feedback and a selection for the assistant
    artifact_id: str | None = None
    # heading + body as stored now (`page_version.text_fingerprint`): a hand edit sends back the one
    # its note was written from, and is refused when the section has changed since
    fingerprint: str = ""


class FeedbackMarkOut(BaseModel):
    """The page-feedback patch on the page now; undo: POST /wiki/pages/{id}/feedback/{feedback_id}/undo
    (only while the page still holds what it left)."""

    feedback_id: str
    at: AwareDatetime
    summary: str
    reading: str                         # 「系统的理解」
    sections: list[str]                  # added to / inserted, page order
    assets: list[str] = []               # library components placed (GET /wiki/assets/{id})
    can_undo: bool


class HandEditMarkOut(BaseModel):
    """The user's last hand edit still on the page (`wikiapp.hand_edit`); undo: POST
    /wiki/pages/{id}/hand-edit/{edit_id}/undo (while its sections still hold what it left)."""

    edit_id: str
    at: AwareDatetime
    summary: str
    sections: list[str]                  # the sections it wrote that still hold it, page order
    can_undo: bool


class WriterOut(BaseModel):
    """Who wrote the page's current text (single writer): the model that finished, when, what it
    cost (USD, this write only), and why the fallback wrote it (None = the primary writer did)."""

    model: str
    at: AwareDatetime
    cost_usd: float
    fallback_reason: str | None = None


class GoalNoteOut(BaseModel):
    """A goal that reuses this page: what it adds (goals/page_fit.py; "" = it fits as it is)."""

    map_id: str
    goal: str
    note: str = ""


class LectureOut(BaseModel):
    beats: list[LectureBeat]


class PageOut(BaseModel):
    page_id: str
    # the goal the page was written for, when another goal reuses it ("" = none does)
    written_for: str = ""
    goal_notes: list[GoalNoteOut] = []
    title: str                           # the page's name, with no path position (the file name)
    # EvoWiki/Wiki/<folder>/<title>.md: chosen when the page was created, it never moves
    # (`wikiapp.page_folder`; "" = the Wiki root)
    folder: str = ""
    # the name of the part_of parent of the page's main node ("" = none): added to the file name when
    # the title is taken in the folder (「定义（食品添加剂）」)
    parent_name: str = ""
    # in the trash (a merge's original, a taken-back bot page): the record is all there is -
    # not organized, no sections, nothing is updated or written
    trashed: bool = False
    goal: str
    organized: bool                      # an outline is available, including a partial draft
    write: "PageWriteOut | None" = None    # a current or unfinished write of this page
    # the step once this page is read (wikiapp.progress, PageProgressOut.after); None: on no goal
    next_step: "StepOut | None" = None
    source: Literal["organizer", "fallback"] | None = None
    profile: str = ""
    assumed: list[CellOut] = []
    sections: list[SectionOut] = []      # the outline, in order
    diff: DiffNoteOut | None = None      # 「自你上次来」; None when nothing changed since last visit
    # conflicts: structured twin of unresolved_conflicts (K2)
    unresolved_conflicts: list[str] = []  # organizer lane messages, as-is
    conflicts: list[ConflictOut] = []     # same source as unresolved_conflicts, structured
    budget_exceeded: bool = False         # this open's page update only folded (over budget, no LLM)
    collapsed: bool = False              # 已收成参考卡 (the learner shelved it)
    can_shelve: bool = False             # 收为参考卡 is offered: organized, not shelved, every target 确定会
    shelf_line: str = ""                 # the reference card's line: the page's first recall cue
    done: bool = False
    llm_calls: int = 0                      # LLM calls spent by this open (lazy patch)
    writer: WriterOut | None = None         # the writer run behind the text (None: written before it)
    feedback: "FeedbackMarkOut | None" = None   # 「这一页按你的反馈改了：…· 撤回」
    hand_edit: "HandEditMarkOut | None" = None  # 「已写入你的改动：…· 撤销」
    # True only on the read of a page-view open (?rewrite=1) that started the background rewrite of a page an
    # RSI change left out of date: `writer.at` changes when it lands (the client re-reads, then).
    rewriting: bool = False
    sources: list[PageSourceOut] = []       # materials it was written from (GET /wiki/pages/{id})
    source_changed: list[str] = []         # titles of materials whose used text needs a manual rewrite
    page_version: str = ""                  # page_fingerprint(record) for optimistic concurrency checks


# ---- organize SSE: outline → writer → (section_added? section_delta section_done)* → done | error ----
# One writer writes the page (single writer); a section's events may repeat (the last one
# wins: the writer fixed it, an interactive landed on it, or its committed body differs from what was
# streamed). `writer` comes before the first section and again when the fallback takes over.
ORGANIZE_EVENTS = ("planning", "outline", "writer", "section_added", "section_delta", "section_done", "done",
                   "error")


class PlanningEvent(BaseModel):
    """The page is being planned: one event (`pass` 1) before the writer's loop, which sends
    `outline` once its plan_page is accepted; the plugin counts the seconds itself."""

    model_config = ConfigDict(populate_by_name=True, serialize_by_alias=True)

    pass_: int = Field(alias="pass", ge=1)


class DroppedCheckOut(BaseModel):
    section_id: str
    reason: str                          # no_answer | multiple_correct | verifier_error | …


class OutlineEvent(BaseModel):
    page_id: str
    source: Literal["organizer", "fallback"]
    profile: str
    assumed: list[CellOut]
    sections: list[SectionOut]           # body empty until its section_delta
    dropped_checks: list[DroppedCheckOut] = []   # always [] now: no verification call drops checks


class SectionDeltaEvent(BaseModel):
    section_id: str
    cue: str
    body: str                            # whole text (D3: not token-streamed yet)
    heading: str | None = None           # the section's heading as written (None: unchanged)


class WriterEvent(BaseModel):
    """The model writing this page / section: at the start, and again (fallback=True, reason) when
    the primary writer was unavailable and the fallback took over (fail closed: never silent)."""

    model: str                           # "provider:model", e.g. anthropic:claude-sonnet-5-5
    fallback: bool = False
    reason: str = ""


class SectionAddedEvent(BaseModel):
    """A section the writer inserted (not in `outline`): insert it after `after` (None = page top);
    its text follows in `section_delta`."""

    section: SectionOut
    after: str | None


class SectionDoneEvent(BaseModel):
    section_id: str
    cached: bool


class OrganizeDoneEvent(BaseModel):
    page_id: str
    llm_calls: int
    cost_usd: float = 0.0         # the writer's spend on this page (USD; the outline call is metered apart)
    model: str = ""               # the writer that finished the page
    fallback: bool = False        # True: the fallback writer finished it (see the  event)
    prefetched: bool = False      # True: written ahead (path prefetch); the stream was a replay / attach


class ErrorEvent(BaseModel):
    code: Literal["llm_unavailable", "llm_busy", "llm_timeout", "llm_failed", "conflict",
                  "not_found", "invalid", "budget_exceeded", "internal"]
    retryable: bool
    # technical detail for logs, not for display; except llm_busy (a provider overloaded) and
    # llm_timeout (a request timed out): the text to show, 「请切换模型重试」 /
    # 「请切换模型重试」
    detail: str = ""


ORGANIZE_PAYLOADS: dict[str, type[BaseModel]] = {
    "planning": PlanningEvent,
    "outline": OutlineEvent,
    "writer": WriterEvent,
    "section_added": SectionAddedEvent,
    "section_delta": SectionDeltaEvent,
    "section_done": SectionDoneEvent,
    "done": OrganizeDoneEvent,
    "error": ErrorEvent,
}


# ---- section actions ----
class FeedbackIn(_In):
    kind: Literal["know"]
    # the artifact version the user was shown (the `artifact_id` this view carried; 0091)
    artifact_id: str | None = Field(default=None, pattern=ARTIFACT_PATTERN)


class FeedbackOut(BaseModel):            # 0 LLM calls for the fold
    section: SectionOut
    change: ChangeOut


class RewriteDoneEvent(BaseModel):       # the end of a section rewrite (wikiapp.kchange)
    page_id: str
    llm_calls: int
    cost_usd: float = 0.0                # the writer's spend on this rewrite (USD)
    model: str = ""                      # the writer that finished it
    fallback: bool = False               # True: the fallback writer finished it


REWRITE_PAYLOADS: dict[str, type[BaseModel]] = {
    "writer": WriterEvent,
    "section_added": SectionAddedEvent,
    "section_delta": SectionDeltaEvent,
    "section_done": SectionDoneEvent,
    "change": ChangeOut,
    "done": RewriteDoneEvent,
    "error": ErrorEvent,
}


class FoldIn(_In):
    folded: bool


class PinIn(_In):
    pinned: bool


class CheckAnswerIn(_In):
    choice: int = Field(ge=IDK)
    # the artifact version the user was shown (the `artifact_id` this view carried; 0091)
    artifact_id: str | None = Field(default=None, pattern=ARTIFACT_PATTERN)


class CheckAnswerOut(BaseModel):
    correct: bool | None                 # None = 不知道
    correct_index: int
    change: ChangeOut
    answer_ref: str = ""                 # this answer's evidence ref (for POST …/followup)
    misconception: str | None = None     # a wrong pick: the item's misconception for that option


# ---- learning path ----
PathPageStatus = Literal["not_started", "learning", "done"]    # 还没开始 / 在学 / 学完
# the one page state (wikiapp.progress): planned → writing → written → read → mastered, plus
# failed (no body, its write failed) and trashed. read = the learner said 学完 (opening never);
# mastered = K puts every target at likely or above on a written page.
PageState = Literal["planned", "writing", "written", "read", "mastered", "failed", "trashed"]


class WriteProgressOut(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    section: int                              # planned writer sections with a completed body
    of: int | None = None                     # sections in the accepted writing plan
    pass_: int | None = Field(default=None, alias="pass")


class PageWriteOut(BaseModel):
    state: Literal["writing", "failed", "stopped"]
    draft: bool = False                   # the committed outline/sections belong to this unfinished run
    failure: str | None = None
    progress: WriteProgressOut | None = None


class ReviewFirstOut(BaseModel):
    """「建议先复习 `name`」 on a step (wikiapp.review_first). `page_id`: the page that teaches it, the
    chat turn's page (None: no page yet)."""

    node_id: str
    name: str
    page_id: str | None = None
    page_title: str = ""


class ReviewFirstIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    node_id: str = Field(min_length=1, max_length=200)
    choice: Literal["review", "skip"]


class StepOut(BaseModel):
    """The learner's one next step (wikiapp.progress). `kind`:
    diagnosis - a diagnosis round waits (`draft_id`; GET /wiki/goals/{draft_id});
    read - a written page not finished yet: open `page_id`;
    writing - the current page is being written (`progress`; attach to its run stream);
    failed - open the current page to see its failed write (`failure`) and explicitly retry;
    start_page - the next row has no page / no body yet: POST /paths/{path_id}/next (page_id None)
      or open `page_id`;
    enter_block - the current block is done, or an entered block waits for the learner to pick a
      part: POST /maps/{map_id}/regions/{region_id}/enter (any map node);
    goal_done - every block / page of the goal is done; none - nothing to learn."""

    kind: Literal["diagnosis", "read", "writing", "failed", "start_page", "enter_block",
                  "goal_done", "none"]
    goal_id: str | None = None                # map id of a big goal, path id of a lone path
    goal: str = ""
    map_id: str | None = None
    region_id: str | None = None
    region_name: str = ""
    path_id: str | None = None
    index: int | None = None                  # the row's stored 1-based index (PathPageOut.index)
    page_id: str | None = None
    title: str = ""
    draft_id: str | None = None
    progress: WriteProgressOut | None = None
    failure: str | None = None
    review_first: ReviewFirstOut | None = None


PageOut.model_rebuild()          # PageOut.next_step refers to StepOut, defined after it
