from typing import Literal

from pydantic import BaseModel, Field

from evowiki.sources.models import SourceKind

from .common import _In


class PageSourceOut(BaseModel):
    """A material the page was written from (materials). `title`: the name when the page
    was written (what its 〔…〕 marks say); `origin`: where the original lies in the vault / the url."""

    id: str
    title: str
    current_title: str
    kind: SourceKind
    origin: str | None
    deleted: bool


class GoalSourceOut(BaseModel):
    """A material a goal came from; `uncovered`: titles of its topmost sections no node of the goal
    comes from (the client words the line; [] once the material is deleted)."""

    id: str
    title: str
    deleted: bool
    uncovered: list[str]


# ---- 真题 (F): the page's exam practice, self-reports, the material's summary ----

class ExamItemOut(BaseModel):
    """One question of the page's 真题. `graded`: an objective question whose key fits its options,
    answered on the page like a 小测 (`options` are its choices, 对 / 错 for tf); its `answer` /
    `explanation` / `correct` come only once `answered` (today's pick, [-1] = 不知道). The others
    (open questions, objective ones without a usable key) show the key on demand and take a
    self-report. `answer_ref` / `section_id`: what a follow-up after a graded answer names (None
    when the answer made no K evidence)."""

    item_id: str
    number: str | None                     # the printed question number, verbatim
    context: str | None                    # the passage of its 大题 (group), if any
    stem: str
    options: list[str]
    kind: Literal["single", "multi", "tf", "open"]
    has_key: bool
    graded: bool
    answer: str | None
    explanation: str | None
    source_title: str
    page: int | None                       # PDF page
    printed_page: str | None               # the number printed on that page (None: show `page`)
    done: bool                             # reported or answered today
    answered: list[int] | None = None
    correct: list[int] | None = None
    answer_ref: str | None = None
    section_id: str | None = None
    item_version: str | None = None


class PageExamOut(BaseModel):
    """GET /wiki/pages/{id}/exam: the page's 真题 in material order. Nothing attached: no items
    (the plugin draws nothing)."""

    items: list[ExamItemOut]
    sources: list[str]                     # the materials' titles (the ? hover)
    frequent: bool                         # one of the page's nodes is 常考


class ExamAnswerIn(_In):
    """A graded question answered on the page: the option indices picked ([-1] = 不知道)."""

    choice: list[int] = Field(min_length=1, max_length=26)
    page_id: str | None = None
    item_version: str | None = None


class ExamSelfIn(_In):
    result: Literal["right", "wrong", "done"]
    page_id: str | None = None
    item_version: str | None = None


class ExamSelfOut(BaseModel):
    """k: weak self-report evidence in K; score: recorded, the item's cell is not in K; done: marked
    done (no evidence); duplicate: already reported today."""

    status: Literal["k", "score", "done", "duplicate"]


class ExamSummaryOut(BaseModel):
    """SourceDetail.exam: the extraction state (progress) with the stored counts; questions only
    (a group is a passage). `unattached_items`: the first 20, 「第 3 题：题干前 60 字」 (+ reason)."""

    state: Literal["extracting", "done", "failed"]
    items: int
    attached: int
    unattached: int
    pending: int
    unreadable: int
    incomplete: int
    unattached_items: list[str]
    detail: str | None
