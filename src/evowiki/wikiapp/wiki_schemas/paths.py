from typing import Annotated, Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, field_validator

from .common import _In
from .pages import PageState, PathPageStatus, StepOut, WriteProgressOut
from .review import DoneOut
from .sources import GoalSourceOut


class BlockOut(BaseModel):
    region_id: str
    name: str
    level: str = ""
    # choosing: entered, its parts are shown and none is begun — the learner picks one
    state: Literal["not_started", "diagnosing", "learning", "choosing", "done", "known"]
    path_id: str | None = None
    draft_id: str | None = None
    pages_done: int = 0
    pages_total: int = 0


class GoalProgressOut(BaseModel):
    """A goal's progress: done only when every block is done (known, or all its pages read /
    mastered / skipped). A lone path (no goal map) has no blocks."""

    goal_id: str
    kind: Literal["map", "path"]
    goal: str
    state: Literal["not_started", "learning", "done"]
    blocks: list[BlockOut] = []
    path_ids: list[str] = []
    pages_done: int = 0
    pages_total: int = 0
    step: StepOut


class ProgressOut(BaseModel):
    """GET /wiki/progress: `today` is the step of the goal the learner was last on (else the first
    goal not done; `none` when every goal is done or there is none)."""

    today: StepOut
    goals: list[GoalProgressOut]


class PageProgressOut(BaseModel):
    """The page's state and the step that follows once it is read (`after`, `PageOut.next_step`).
    `goal_id` None: the page is on no goal."""

    page_id: str
    state: PageState
    goal_id: str | None = None
    after: StepOut


class PathConceptOut(BaseModel):
    concept_id: str
    name: str
    target: bool            # False: a prerequisite this page uses from an earlier page


class PathPageOut(BaseModel):
    index: int = Field(ge=1)                 # 第 index 页
    aim: str                                 # 「学完这页你能……」 (LLM-written or the rule version)
    concepts: list[PathConceptOut]           # prerequisites first, then the page's targets
    status: PathPageStatus
    state: PageState = "planned"             # wikiapp.progress (status is derived from it)
    progress: WriteProgressOut | None = None  # state writing: how far the write is
    page_id: str | None                      # the wiki page once started
    # that page is in the trash: the row counts as unwritten (status not_started), 「下一页」 does not
    # write it again by itself; the plugin offers 重新写
    trashed: bool = False
    skipped: bool = False                    # the user skipped it: 「下一页」 passes it (path_order.startable)
    key: str = ""                            # the row's path-edit key (PathItemOut.key): 学点新的 edits a block's pages by it
    title: str = ""                          # path@v6: the model's page title ("" on older paths)
    abstract: str = ""                       # path@v6: two or three sentences on the page (writer-only: never shown as the row's line)
    sections: list[str] = []                 # the materials' § labels of its target nodes (as PathItemOut.sections)
    exam: int = 0                            # the most items one target node has in the exams; 0 below EXAM_FREQUENT


class PathOut(BaseModel):
    path_id: str
    goal: str
    source: Literal["single", "llm", "fallback", "reading"]   # who grouped the pages (reading: units in order)
    pages: list[PathPageOut]
    next_index: int | None                   # the page 「下一页」 starts; None when all started
    prefetch: "PrefetchOut | None" = None    # the next page written ahead, if one is
    sources: list[GoalSourceOut] = []        # the materials this path came from (coverage, as GoalOut.sources)


class PrefetchOut(BaseModel):
    """The first page of the path the idle Bot wrote (or is writing) that nobody has read yet.
    writing: 「下一页」 attaches to the running stream; ready: it opens at once (it is a committed
    wiki page); failed: 「下一页」 writes it as usual."""

    index: int = Field(ge=1)
    page_id: str
    status: Literal["writing", "ready", "failed"]


class FileOut(BaseModel):
    """GET /wiki/files: one of the user's pages as its file needs it - where it goes and what it is
    called (the plugin moves / renames / trashes files to match). No sections; reading it records
    nothing."""

    page_id: str
    title: str
    folder: str = ""
    parent_name: str = ""
    trashed: bool = False
    organized: bool                          # False: the page has no text (yet)


class PageChangesOut(BaseModel):
    seq: int
    pages: list[str]
    truncated: bool


class WriteOut(BaseModel):
    """GET /wiki/writes: where one page's write is. `queued`: behind the
    user's other page run; `planning`: running, no outline yet; `writing`: `section` of `of`
    sections done; `done`; `failed`; `undone`: a Bot write the learner took back (the page is in
    the trash); `unwritten` (only when asked, `?unwritten=true`): no run, and the page holds no
    content yet. `pass` is the writing round, retained after planning; `started_at`: when the run began
    (queued: when it was queued); `cost_usd`: what the run cost (known when it ends)."""

    model_config = ConfigDict(populate_by_name=True)

    page_id: str
    run_id: str | None
    kind: str = "organize"                   # the run kind (organize / feedback / refine / ...)
    state: Literal["queued", "planning", "writing", "done", "failed", "undone", "unwritten"]
    pass_: int | None = Field(default=None, alias="pass")
    section: int | None = None
    of: int | None = None
    started_at: AwareDatetime | None = None
    cost_usd: float = 0.0


class PathNextIn(BaseModel):
    """POST /wiki/paths/{id}/next: no body or no key = the next page; `key` = the row he picked."""
    model_config = ConfigDict(extra="forbid")
    key: str | None = Field(default=None, max_length=200)


class PathNextOut(BaseModel):
    path_id: str
    index: int = Field(ge=1)                 # 1-based, as PathPageOut.index
    page_id: str                             # then POST /wiki/pages/{page_id}/organize (SSE)
    prefetched: bool = False                 # True: written ahead; organize replays / attaches to it


class PathPageDoneOut(BaseModel):
    path: PathOut
    done: DoneOut                            # as POST /wiki/pages/{page_id}/done


class PathCardOut(BaseModel):                # catalog
    path_id: str
    goal: str
    pages: int
    done: int
    next_index: int | None


# ---- editable path (unified node graph) ----
class PathItemOut(BaseModel):
    """One page of a path as the user sees it (goals.path_edit). `key`: stable identity (edits
    refer to it); `node_ids`: the nodes the page teaches; `mine`: the user added it; `skipped`:
    the learner said 「我会了」 for every node of it; `page_id`: the wiki page once started;
    `skippable`: a row not started whose cells K all holds as 确定会 (可以跳过, a hint only)."""

    key: str
    title: str
    summary: str             # writer-facing (abstract / objective); the plugin shows `question`, never this
    question: str = ""       # the question the page answers, in the learner's words ("" when none was written)
    node_ids: list[str]
    status: PathPageStatus
    skipped: bool
    mine: bool
    state: PageState = "planned"             # wikiapp.progress (status is derived from it)
    progress: WriteProgressOut | None = None  # state writing: how far the write is
    page_id: str | None
    trashed: bool = False      # the page is in the trash: shown as unwritten, 重新写 offered
    skippable: bool = False    # K: the learner already knows it (可以跳过); still enterable
    opened: bool = False       # the learner opened the page (state.opened_at): 读了还是不懂, no 拆成多页
    sections: list[str] = []     # 「§3.2」 of the material sections its nodes come from
    exam: int = 0                # the most exam items one node has; 0 below EXAM_FREQUENT (常考)


class PathMoveIn(_In):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    op: Literal["move"]
    from_: int = Field(alias="from", ge=0)
    to: int = Field(ge=0)


class PathRemoveIn(_In):
    op: Literal["remove"]
    page_key: str = Field(min_length=1)


class PathUnremoveIn(_In):
    """Undo of a remove: the row with this key (hidden by the learner's remove) is shown again where it was."""

    op: Literal["unremove"]
    page_key: str = Field(min_length=1)


class PathAddIn(_In):
    op: Literal["add"]
    request_id: str = Field(min_length=1, max_length=128)
    title: str = Field(min_length=1, max_length=120)
    node_id: str | None = None
    to_index: int | None = Field(default=None, ge=0)        # None: the end of the shown path

    @field_validator("title")
    @classmethod
    def _not_blank(cls, v: str) -> str:
        if not v.strip():
            raise ValueError("标题不能为空")
        return v.strip()


# indices refer to the shown path (PathEditOut.path / GoalOut.path), 0-based
class PathRetitleIn(_In):
    """重命名: the row's page by a new title (its note follows); 撤销 sends the old one."""

    op: Literal["retitle"]
    page_key: str = Field(min_length=1)
    title: str = Field(min_length=1, max_length=120)

    @field_validator("title")
    @classmethod
    def _title(cls, v: str) -> str:
        v = " ".join(v.split())
        if not v:
            raise ValueError("标题不能是空的")
        return v


PathEditIn = Annotated[PathMoveIn | PathRemoveIn | PathUnremoveIn | PathAddIn | PathRetitleIn, Field(discriminator="op")]


class PathEditOut(BaseModel):
    """`undo`: only after 「拆成多页」 — the graph change to undo it with
    (POST /wiki/paths/{id}/rows/{key}/split/undo). `kept`: 「拆成多页」 left the row's node whole
    (the path unchanged; one line to the learner why)."""

    path: list[PathItemOut]
    undo: str | None = None
    kept: str = ""


class SplitUndoIn(_In):
    change_id: str = Field(min_length=1)


class NodeWantIn(_In):
    map_id: str = Field(min_length=1)


class NodeActionOut(BaseModel):
    """「我会了，跳过」 / 「我想学这个」. `path`: the goal's path as shown now ([] without a goal
    or when the goal has no path). The graph-level response comes with GraphOut."""

    ok: bool = True
    path_id: str | None = None
    path: list[PathItemOut] = Field(default_factory=list)
