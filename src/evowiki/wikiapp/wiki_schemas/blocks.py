import json
from typing import Any, Literal

from pydantic import BaseModel, Field, model_validator

from evowiki.deep.evoui.contracts import MAX_OPTIONS

from .common import ChangeOut, _In

# ---- EvoUI block results ----
# POST /wiki/assets/{asset_id}/results  BlockResultsIn → BlockResultsOut
#   what the reader did in an evoui block: quiz answers (graded server-side from the stored block;
#   a question with a `cell` becomes quiz evidence in K), result events (evoui.js `onEvent` /
#   `events()`, EvoUI v2 D3; graded the same way), the final state (kept in the signal) and the
#   progress object (`progress()`; stored when its revision is newer)
# GET /wiki/assets/{asset_id}/progress → BlockProgressOut ({revision: 0, data: null} when none)

MAX_BLOCK_EVENTS = 200
MAX_EVENT_RESPONSE_CHARS = 2000
MAX_PROGRESS_CHARS = 20000
MAX_REVISION = 2_147_483_647          # block_progress.revision is a Postgres integer
BlockEventType = Literal["item", "summary", "route"]
BlockEventStatus = Literal["k", "score", "signal", "duplicate"]


class BlockAnswerIn(_In):
    quiz: int = Field(ge=0, le=50)        # the block's quiz nodes in document order (onQuizResult)
    question: int = Field(ge=0)
    chosen: int = Field(ge=0, le=MAX_OPTIONS - 1)


class BlockEventIn(_In):
    """One evoui.js result event, exactly as `onEvent` sends it (EvoUI v2 D3). The client's
    `correct` is ignored except for `app` items (graded "client")."""

    type: BlockEventType
    block: str | None = Field(default=None, max_length=200)
    node: str = Field(min_length=1, max_length=64)     # node key (`deep.evoui.node_keys`)
    kind: str | None = Field(default=None, min_length=1, max_length=32)
    revision: int = Field(ge=0, le=MAX_REVISION)
    # the render that sent it (evoui.js makeCtx: random hex per render); part of the dedup key, so a
    # fresh render whose attempt / revision restarted (no progress restored) is not taken for a resend.
    # Absent (older clients): the key is node / item / attempt / revision only.
    session: str | None = Field(default=None, pattern=r"^[0-9a-f]{8,32}$")
    attempt: int | None = Field(default=None, ge=1, le=100000)
    # item
    item: int | str | None = None          # int index; app: the item id (1–64 characters)
    response: Any = None                   # ≤ 2000 characters as JSON
    correct: bool | None = None
    hint_used: bool = Field(default=False, alias="hintUsed")
    latency_ms: int | None = Field(default=None, ge=0, le=3_600_000, alias="latencyMs")   # ≤ 1 h (evoui APP.latency)
    # summary
    total: int | None = Field(default=None, ge=0, le=10000)
    right: int | None = Field(default=None, ge=0, le=10000)
    missed: list[int | str] | None = Field(default=None, max_length=200)
    time_ms: int | None = Field(default=None, ge=0, alias="timeMs")
    timer_ms: int | None = Field(default=None, ge=0, alias="timerMs")
    hints_used: int | None = Field(default=None, ge=0, alias="hintsUsed")
    # route
    option: Any = None
    next: str | None = Field(default=None, max_length=600)
    preference: str | None = Field(default=None, min_length=1, max_length=64)

    @model_validator(mode="after")
    def _shape(self) -> "BlockEventIn":
        if self.type == "item":
            if self.kind is None or self.item is None or self.attempt is None:
                raise ValueError("an item event needs kind, item and attempt")
            if isinstance(self.item, int) and not 0 <= self.item <= 10000:
                raise ValueError("item index out of range")
            if isinstance(self.item, str) and not 1 <= len(self.item) <= 64:
                raise ValueError("item id: 1–64 characters")
            if len(json.dumps(self.response, ensure_ascii=False)) > MAX_EVENT_RESPONSE_CHARS:
                raise ValueError("response too large")
        elif self.type == "summary":
            if self.attempt is None:
                raise ValueError("a summary event needs attempt")
        else:
            if self.option is None:
                raise ValueError("a route event needs option")
            if len(json.dumps(self.option, ensure_ascii=False)) > 600:
                raise ValueError("option too large")
        return self


class AssetGeneratedIn(_In):
    text: str = Field(max_length=2_000_000)   # a fence's JSON or an asset file, as the plugin read it
    kind: Literal["evoui", "html"] = "evoui"


class AssetGeneratedOut(BaseModel):
    generated: bool


class BlockProgressIn(_In):
    revision: int = Field(ge=0, le=MAX_REVISION)
    data: dict[str, Any]                  # evoui.js progress() (≤ 20000 characters as JSON)

    @model_validator(mode="after")
    def _size(self) -> "BlockProgressIn":
        if len(json.dumps(self.data, ensure_ascii=False)) > MAX_PROGRESS_CHARS:
            raise ValueError("progress too large")
        return self


class BlockResultsIn(_In):
    answers: list[BlockAnswerIn] = Field(default=[], max_length=64)
    state: dict[str, Any] | None = None   # the block's final state (≤ 4000 characters as JSON)
    events: list[BlockEventIn] = Field(default=[], max_length=MAX_BLOCK_EVENTS)
    progress: BlockProgressIn | None = None

    @model_validator(mode="after")
    def _something(self) -> "BlockResultsIn":
        if not self.answers and self.state is None and not self.events and self.progress is None:
            raise ValueError("send answers, state, events or progress")
        if self.state is not None and len(json.dumps(self.state, ensure_ascii=False)) > 4000:
            raise ValueError("state too large")
        return self


class BlockEventOut(BaseModel):
    """`k`: graded and went into K (answer_ref set); `score`: graded, counted in right/total only;
    `signal`: recorded in the block_result signal text (summary / route, or an app item
    the app did not judge); `duplicate`: already recorded by an earlier post, skipped."""

    index: int                            # position in BlockResultsIn.events
    status: BlockEventStatus
    correct: bool | None = None           # item events
    graded: Literal["server", "client"] | None = None
    answer_ref: str | None = None         # status k (POST …/checks/{sid}/followup)


class BlockProgressOut(BaseModel):
    revision: int
    data: dict[str, Any] | None = None


class BlockAnswerOut(BaseModel):
    quiz: int
    question: int
    correct: bool
    case: str | None = None
    cell: str | None = None
    answer_ref: str | None = None         # set when it went into K (POST …/checks/{sid}/followup)


class BlockCaseOut(BaseModel):
    case: str
    label: str
    right: int
    total: int
    advice: str = ""


class BlockResultsOut(BaseModel):
    asset_id: str
    page_id: str
    section_id: str
    answers: list[BlockAnswerOut]
    right: int
    total: int
    cases: list[BlockCaseOut] = []        # diagnostic quizzes: per case
    signal_id: str | None = None          # None: nothing new to record (progress only / duplicates)
    change: ChangeOut | None = None       # K evidence → the K-change pass on the block's page
    events: list[BlockEventOut] = []      # one per BlockResultsIn.events, same order
    progress_revision: int | None = None  # the stored progress revision after this post (progress sent)
    progress_stale: bool = False          # the sent progress was not newer than the stored one
