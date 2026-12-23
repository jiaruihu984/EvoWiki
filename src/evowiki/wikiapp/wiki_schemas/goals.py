from typing import Annotated, Literal

from pydantic import BaseModel, Field, field_validator, model_validator

from evowiki.goals.contracts import Aspect, Band
from evowiki.goals.regions import MapNode

from .common import IDK, _In


# ---- goals ----
class DraftConceptOut(BaseModel):
    id: str
    name: str
    target: bool
    reused: bool
    aspects: list[Aspect]
    prereqs: list[str]


QuestionKind = Literal["self_report", "quiz"]
OptionMeans = Literal["know", "partly", "forgot", "dont", "unsure"]     # 会 / 熟悉 / 学过但忘了 / 不会 / 说不清
# what the KST diagnosis asked (goals/probe): a region's mastery question, a goal-use question on
# a concept / member, or a self-report. None: a round from before probe@v4
QuestionIntent = Literal["mastery", "goal_use", "self_report"]


class QuestionOut(BaseModel):
    """One diagnostic question. The key stays on the server; the client adds 「不知道」 (= -1).
    self_report: 「学过线性代数吗？」, `target` = the node (region / concept) id, `cell` "" and
    `aspect` None, `option_means` aligned with options (weak evidence). quiz: `target` = `cell`
    (a mastery quiz on a region without cells of its own: `target` = the region id, `cell` "").
    `intent`: which kind of item the diagnosis picked (additive; None for older rounds)."""
    index: int
    kind: QuestionKind = "quiz"
    target: str = ""
    cell: str
    concept_id: str                      # the node the question is about
    concept_name: str                    # as the intake LLM named it
    aspect: Aspect | None
    stem: str
    options: list[str]
    option_means: list[OptionMeans] | None = None
    intent: QuestionIntent | None = None


class AnswerResultOut(BaseModel):
    """One question of the round just answered, for the closed round card: the choice and, for a
    quiz, the key (revealed now) and whether the choice was right."""
    index: int
    kind: QuestionKind
    choice: int                          # -1 = 不知道
    answer: int | None = None            # quiz: the key; self_report: None
    correct: bool | None = None          # quiz only
    means: OptionMeans | None = None     # self_report: what the choice meant
    intent: QuestionIntent | None = None
    node_id: str = ""                    # the node the question was about ("" before probe@v4)


class NodeDecisionOut(BaseModel):
    """The diagnosis's verdict on one node (goals/probe): known (skip) or teach, the probability
    that it is known, and the evidence that decided it."""
    node_id: str
    name: str
    decision: Literal["known", "teach"]
    p: float
    # opening: an entered region's member the map's opening diagnosis decided; none: no evidence
    source: Literal["quiz", "self_report", "described", "k", "inferred", "opening", "none"]


# ---- goal map (big goals) ----
MapNodeKind = Literal["region", "concept"]
# collapsed = this goal has not entered the node yet, expanded = entered (its parts shown, or a
# point opened), known = not entered and K puts every cell it covers at likely or above (derived
# from K on every read, regions.block_known; never stored): skipped. An older map's concept node is
# always "expanded".
MapNodeState = Literal["collapsed", "expanded", "known"]
MapNodeEnter = Literal["split", "children", "learn", "page"]


class MapNodeOut(BaseModel):
    """One map node. Colour = a mastery-weighted mix (no numbers on the cloud): `mix` is the
    share of the node's cells per band (sums to 1; {} = no cells), `mastery` their mean m. Cells:
    a collapsed / known region → its own K cells; an expanded region → its descendant concepts'
    cells; a concept → its cells. `counts` stays for the API, not the cloud. `id` is the K concept
    id, the same on every map and in the K grid (one node for one thing: merge by id); `reused`:
    the wiki already had it before this goal."""
    id: str
    kind: MapNodeKind
    name: str
    parent: str | None
    scope: str                           # region: 「矩阵、矩阵乘法、向量和点积」; concept: ""
    prereqs: list[str]                   # same-level edges, acyclic
    target: bool
    state: MapNodeState
    path_id: str | None                  # the region's learning path once entered
    page_id: str | None
    reused: bool
    members: list[str]                   # region: its knowledge points (concept ids); concept: []
    level: str = ""                      # a chat-first block's level word (基础 / 核心 / 进阶 / 拓展); else ""
    #, computed when read (never stored on the map): the knowledge node's
    # `atomic` (None: not judged) and what entering it does — split: one level is split (a model
    # call); children: its parts are shown (0 calls); learn: it is a point, opening it learns it
    # (it can still be split further: POST /wiki/nodes/{id}/split with this map_id)
    atomic: bool | None = None
    enter: MapNodeEnter = "learn"
    mix: dict[Band, float]
    mastery: float | None
    counts: dict[Band, int]


class GoalMapOut(BaseModel):
    map_id: str
    goal: str
    title: str                         # the existing intake's summarized topic name
    nodes: list[MapNodeOut]              # regions first-level in prerequisite order, children after
    next_region: str | None              # the region to enter next; None: nothing left
    reading: "ReadingOut | None" = None   # a 读懂 goal's units (its nodes are the prerequisites)


def _name_text(v: str) -> str:
    if not v.strip():
        raise ValueError("名字不能为空")
    return v.strip()


class MapLinksIn(_In):
    """Relations an edit took off block `id` (its prerequisites / members that pointed at a dropped
    block or backwards after a reorder): its inverse (撤销) puts them back where they were."""

    id: str = Field(min_length=1)
    prereqs: list[str] = Field(default_factory=list, max_length=500)
    members: list[str] = Field(default_factory=list, max_length=500)
    before_prereqs: list[str] = Field(default_factory=list, max_length=500)
    before_members: list[str] = Field(default_factory=list, max_length=500)


class MapReorderIn(_In):
    """The top-level blocks in their new order (every one of them, once). `links` (an inverse op
    only): the prerequisites the reordered-away edit dropped, put back."""

    op: Literal["reorder"]
    ids: list[str] = Field(min_length=1, max_length=200)
    links: list[MapLinksIn] = Field(default_factory=list, max_length=500)


class MapDropIn(_In):
    """Remove a block from the map (its graph node stays)."""

    op: Literal["drop"]
    id: str = Field(min_length=1)


class MapRenameIn(_In):
    op: Literal["rename"]
    id: str = Field(min_length=1)
    name: str = Field(min_length=1, max_length=120)

    _name = field_validator("name")(_name_text)


class MapAddIn(_In):
    """A new block at the end (collapsed, no members: it is split when entered)."""

    op: Literal["add"]
    name: str = Field(min_length=1, max_length=120)
    covers: list[str] = Field(default_factory=list, max_length=50)

    _name = field_validator("name")(_name_text)


class MapInsertIn(_In):
    """撤销 of a drop (its inverse op, `MapEditOut.undo`): the dropped block `node` back among the
    top-level blocks at `index` (0-based; past the end = last), with the nodes that hung under it
    (`under`). Refused (409) when the map changed so it cannot go back: its id or its name is
    on the map again."""

    op: Literal["insert"]
    node: MapNode
    under: list[MapNode] = Field(default_factory=list, max_length=500)
    index: int = Field(ge=0)
    # the relations of other blocks that pointed at the dropped ones (撤销 brings them back too)
    links: list[MapLinksIn] = Field(default_factory=list, max_length=500)


MapEditOpIn = Annotated[MapReorderIn | MapDropIn | MapRenameIn | MapAddIn | MapInsertIn,
                        Field(discriminator="op")]


class MapEditIn(_In):
    """Edits of the 学习路径 card, applied in order, all or none."""

    ops: list[MapEditOpIn] = Field(min_length=1, max_length=50)


class ReadingPointOut(BaseModel):
    """A point a reading unit teaches or uses (a shared-graph node). K
    colour as a map node's (`mix` per band of its cells, `mastery` their mean m); `known`: every
    cell likely or better (no cells: False); `page_id`: a page that teaches it (None: none yet),
    the 先补 chip's target; `on_map`: a top-level node of this goal's map (a prerequisite to 补)."""
    id: str
    name: str
    atomic: bool | None = None
    known: bool
    mix: dict[Band, float]
    mastery: float | None
    page_id: str | None = None
    on_map: bool = False


# 未开始 / 在读 / 读完 / 不读, from the unit's page only (wikiapp.reading_view.unit_status; never K)
ReadingUnitStatus = Literal["not_started", "reading", "done", "skipped"]


class ReadingUnitOut(BaseModel):
    """One unit of a 读懂 goal's reading. `teaches` / `uses` / `focus`
    are empty until `analyzed`; `page_id`: its reading page once started; `location`: 「§3.2
    p.4–5」 ("" where the material's sections were not read)."""
    unit_id: str
    order: int
    title: str
    about: str
    analyzed: bool
    skipped: bool
    page_id: str | None
    status: ReadingUnitStatus = "not_started"
    location: str = ""
    teaches: list[ReadingPointOut]
    uses: list[ReadingPointOut]
    focus: list[str]
    uncertain: bool = False              # a span re-anchoring could not find (「原文位置可能不准」)


class ReadingProgressOut(BaseModel):
    """Units read / units to read (a skipped unit is in neither; read = its page 学完, never K)."""
    done: int
    total: int


class ReadingOut(BaseModel):
    __module__ = __package__  # Keep the original qualified OpenAPI component name.

    source_deleted: bool = False
    """A 读懂 goal's reading as the learn view shows it (reading-mode spec §5), computed at read
    time: the units in the material's order and the progress. `path_id`: the reading's path once
    a unit's page is started."""
    reading_id: str
    source_id: str
    title: str
    path_id: str | None
    units: list[ReadingUnitOut]
    progress: ReadingProgressOut


GoalMapOut.model_rebuild()       # GoalMapOut.reading refers to ReadingOut, defined after it


class ReadingUnitOpenIn(_In):
    """POST /wiki/readings/{reading_id}/units/{unit_id}/open: `start` also starts its page."""
    start: bool = False


class ReadingUnitOpenOut(BaseModel):
    """The unit after 「看这一段」 (`llm_calls`: 1, 2 when its first answer was asked again, 0 when
    it was analyzed already); `page_id` / `path_id`: its reading page and the reading's path
    (GET /wiki/paths/{path_id}) once started."""
    reading_id: str
    map_id: str
    unit: ReadingUnitOut
    page_id: str | None = None
    path_id: str | None = None
    llm_calls: int = 0


class ReadingUseIn(_In):
    """A prerequisite found while reading: an existing node (`existing_id`) or a new one
    (`name`, `summary`, `atomic`)."""
    existing_id: str = ""
    name: str = ""
    summary: str = ""
    atomic: bool = False

    @model_validator(mode="after")
    def _one(self) -> "ReadingUseIn":
        if not self.existing_id.strip() and not self.name.strip():
            raise ValueError("要写已有节点的 id 或新知识点的名字")
        return self


class MapEditOut(BaseModel):
    """The map after the edits, and `undo`: the inverse ops of the edits (撤销 sends them back as
    `{"ops": undo}`): a drop → insert, a rename → the old name, a reorder → the old order, an add
    → drop. An inverse op undoes only its own edit, never a later one (a stale one is refused)."""

    map: GoalMapOut
    undo: list[MapEditOpIn]


class MapCardOut(BaseModel):             # catalog
    map_id: str
    goal: str
    regions: int
    expanded: int
    known: int
    next_region: str | None


class DraftNotesOut(BaseModel):
    from_background: int      # 从描述读出几条
    reused_concepts: int      # 复用了几个概念
    dropped_questions: int    # 丢了几道题（没通过独立核题）


class GoalDraftOut(BaseModel):
    """Exactly one of: `draft_id` (a diagnosis round is waiting: `questions`, `round` 1-based),
    `page_id` (the page was created), `path_id` (a learning path: GET /wiki/paths/{path_id}),
    `map_id` (a big goal's map is ready to enter). `map` is attached whenever
    the draft belongs to a goal map (also while its rounds run). `results`: the round just
    answered (POST …/answers), shown on the closed round card."""
    draft_id: str | None
    page_id: str | None
    path_id: str | None = None
    map_id: str | None = None
    title: str
    concepts: list[DraftConceptOut]
    questions: list[QuestionOut]
    notes: DraftNotesOut
    round: int = 0                       # 第 round 轮 (0 when no round is waiting)
    round_title: str = ""                # the model's short heading, e.g. 「了解你的基础」
    round_why: str = ""                  # one sentence: why these questions, or why it ended
    results: list[AnswerResultOut] = []
    map: GoalMapOut | None = None
    # the per-node verdicts of the last round (the final ones once the diagnosis ended)
    decisions: list[NodeDecisionOut] = []

    @model_validator(mode="after")
    def _one(self) -> "GoalDraftOut":
        if sum(x is not None for x in (self.draft_id, self.page_id, self.path_id,
                                       self.map_id)) != 1:
            raise ValueError("只能四选一：draft_id、page_id、path_id 或 map_id")
        if self.draft_id is None and self.questions:
            raise ValueError("只有等待作答的草稿才带题目")
        return self


class AnswersIn(_In):
    answers: list[int] | None = Field(default=None, min_length=1)   # aligned with questions; -1 = 不知道
    skip: bool = False

    @model_validator(mode="after")
    def _one(self) -> "AnswersIn":
        if (self.answers is not None) == self.skip:
            raise ValueError("请给出 answers，或 skip=true")
        if self.answers is not None and any(a < IDK for a in self.answers):
            raise ValueError("答案必须是选项序号或 -1")
        return self
