from typing import Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator

from evowiki.goals.contracts import Aspect, Band
from evowiki.goals.review import Grade, Period
from evowiki.store.artifacts import ARTIFACT_PATTERN

from .common import IDK, CellChangeOut, ChangeOut, _In

# ---- answer follow-up ----
# POST /wiki/pages/{id}/checks/{sid}/followup  CheckFollowupIn → CheckFollowupOut
#   after a wrong answer (page check, review card in check or cue mode): 粗心答错 / 现在会了 / 还没掌握
#   (slip / learned / unclear; no slip on 不知道 or a cue card); after a right one (page check, review
#   card in check mode): 完全掌握 / 有点印象 / 全凭直觉 (sure / vague / guess). A choice of the other
#   kind → 422.
# POST /wiki/review/confirms/{followup_id}     ConfirmAnswerIn → ConfirmAnswerOut
#   the confirmation question of a slip / learned follow-up (listed in GET /wiki/review/today `confirms`)

WrongChoice = Literal["slip", "learned", "unclear"]
ConfidenceChoice = Literal["sure", "vague", "guess"]
FollowupChoice = Literal["slip", "learned", "unclear", "sure", "vague", "guess"]
CONFIDENCE_LABEL: dict[str, str] = {"sure": "完全掌握", "vague": "有点印象", "guess": "全凭直觉"}


class CheckFollowupIn(_In):
    choice: FollowupChoice
    # the wrong answer it is about (CheckAnswerOut / ReviewGradeOut `answer_ref`); None = the latest
    # wrong answer on this section (page check or review card)
    answer_ref: str | None = Field(default=None, min_length=1, max_length=200)
    # the artifact version the user was shown (the `artifact_id` this view carried; 0091)
    artifact_id: str | None = Field(default=None, pattern=ARTIFACT_PATTERN)


class ReviewTargetOut(BaseModel):
    """Where to (re)read a cell: a page section, or (section_id None) the page itself."""

    page_id: str
    page_title: str
    section_id: str | None = None
    heading: str = ""


class SuggestedPageOut(BaseModel):
    """No page teaches the cell yet: what a new page would cover (`goal`: the text for a new goal)."""

    concept_id: str
    concept_name: str
    goal: str


class AssistantQuoteOut(BaseModel):
    kind: Literal["text", "wrong_answer"] = "text"
    """Open the assistant with this as the quoted selection (assistant `Selection`)."""

    text: str = Field(max_length=4000)   # 题目 + 选项 + 你选的 + 正确答案 (+ 解释)
    heading: str | None = Field(default=None, max_length=300)


class CheckFollowupOut(BaseModel):
    followup_id: str
    choice: FollowupChoice
    cell: str
    concept_name: str
    status: Literal["pending", "done"]   # pending: a confirmation question is scheduled
    confirm_due: AwareDatetime | None = None
    band: CellChangeOut                  # the cell, before → after this follow-up
    review: ReviewTargetOut | None = None          # unclear: where to go back to
    suggest: SuggestedPageOut | None = None        # unclear and no page teaches it
    quote: AssistantQuoteOut | None = None         # unclear / sure / vague / guess: for the assistant
    signal_id: str | None = None                   # unclear: check_unclear; sure / vague / guess: answer_confidence
    change: ChangeOut | None = None                # sure / vague / guess: the K-change pass on the page
    llm_calls: int = 0


class ConfirmCardOut(BaseModel):
    """A pending confirmation question (a new question on the same cell, never the original)."""

    followup_id: str
    kind: Literal["slip", "learned"]
    cell: str
    concept_id: str
    concept_name: str
    aspect: Aspect
    page_id: str
    page_title: str
    check: "ReviewCheckOut"
    due: AwareDatetime
    artifact_id: str | None = None       # this question's version (0091): sent back with the answer


class ConfirmAnswerIn(_In):
    choice: int = Field(ge=IDK)
    # the artifact version the user was shown (the `artifact_id` this view carried; 0091)
    artifact_id: str | None = Field(default=None, pattern=ARTIFACT_PATTERN)


class ConfirmAnswerOut(BaseModel):
    followup_id: str
    correct: bool | None                 # None = 不知道 (counts as not confirmed)
    correct_index: int
    outcome: Literal["confirmed", "refuted"]
    band: CellChangeOut
    reteach: ReviewTargetOut | None = None     # learned, refuted: the section to re-teach
    signal_id: str | None = None               # learned, refuted: the check_unclear signal


class DoneOut(BaseModel):                      # POST /wiki/pages/{id}/done (nothing else runs)
    pass


class ShelveOut(BaseModel):                    # POST /wiki/pages/{id}/collapse | expand
    change: ChangeOut                          # the sections folded / unfolded


# ---- review ----
ReviewMode = Literal["cue", "check"]   # cue: cover the cue, recall, compare, grade; check: answer it


class ReviewCheckOut(BaseModel):             # the answer key stays server-side
    stem: str
    options: list[str]


class ReviewItemOut(BaseModel):
    card_id: str                             # stable per (page, section, mode); POST /wiki/review/cards/{id}/feedback
    cell: str                                # the card's lead cell (concept / aspect / band below are its)
    cells: list[str]                         # every due cell this card reviews, lead first; POST grade sends them
    concept_id: str
    concept_name: str
    aspect: Aspect
    band: Band                               # as shown now (forgetting included)
    mode: ReviewMode
    page_id: str
    page_title: str
    section_id: str
    heading: str
    cue: str = ""                            # the recall cue: the card's question ("" in check mode)
    answer: str = ""                         # cue mode: one or two sentences (Markdown); "": none written
    check: ReviewCheckOut | None = None      # check mode only
    recall_now: float
    days_to_threshold: float                 # < 0: already below the threshold
    in_goal: bool
    exam: bool = False                       # the concept is examined often (常考)
    artifact_id: str | None = None           # this card's version (0091): sent back with grade / feedback


class ReviewTodayOut(BaseModel):
    items: list[ReviewItemOut]               # cards, most urgent × important first, at most limit - done_today
    due: int                                 # every due card (beyond the cap too)
    done_today: int                          # cards answered since local midnight (Bot time zone), what the batch counts
    page_round_today: int = 0                # answers in 考考我这页's rounds since then: shown, outside the batch
    limit: int                               # settings review_per_day
    streak_days: int = 0                     # consecutive local days (Bot time zone) with a review / check answer, ending today (or yesterday while today has none)
    confirms: list[ConfirmCardOut] = []      # due confirmation questions (wrong-answer follow-ups)


class ReviewGradeIn(_In):
    cell: str = Field(min_length=1)
    cells: list[str] = Field(default_factory=list, max_length=64)   # a cue card's other cells (ReviewItemOut.cells): one grade for each
    grade: Grade | None = None               # 熟悉 / 模糊 / 忘了
    choice: int | None = Field(default=None, ge=IDK)   # check mode: the option, -1 = 不知道
    page_id: str | None = Field(default=None, min_length=1)
    section_id: str | None = Field(default=None, min_length=1)
    # the artifact version the user was shown (the `artifact_id` this view carried; 0091)
    artifact_id: str | None = Field(default=None, pattern=ARTIFACT_PATTERN)
    page_round: bool = False                 # 考考我这页: not counted against the daily batch

    @model_validator(mode="after")
    def _one(self) -> "ReviewGradeIn":
        if (self.grade is None) == (self.choice is None):
            raise ValueError("请给出 grade，或 choice")
        if self.choice is not None and (self.page_id is None or self.section_id is None):
            raise ValueError("答确认题要给出 page_id 和 section_id")
        if self.section_id is not None and self.page_id is None:
            raise ValueError("给出 section_id 时也要给出 page_id")
        return self


class ReviewGradeOut(BaseModel):
    band: CellChangeOut                      # the graded cell, before → after
    correct: bool | None = None              # check mode; None for 不知道 and in cue mode
    correct_index: int | None = None         # check mode only
    page_id: str | None                      # the page the K change updated (given, else current)
    change: ChangeOut                        # folds / patch there; other_pages_stale = 待更新
    answer_ref: str = ""                     # this answer's evidence ref (for POST …/followup)
    misconception: str | None = None         # check mode, a wrong pick: the item's misconception for it


class BandChangeOut(BaseModel):
    model_config = ConfigDict(populate_by_name=True, serialize_by_alias=True)
    cell: str
    concept_id: str
    concept_name: str
    aspect: Aspect
    from_: Band = Field(alias="from")
    to: Band
    forgot: bool = False                     # the drop is (partly) forgetting


class FadingOut(BaseModel):
    cell: str
    concept_id: str
    concept_name: str
    aspect: Aspect
    band: Band
    recall_now: float
    days_to_threshold: float
    relearning: bool


class ReviewCountsOut(BaseModel):
    recalled: int
    fuzzy: int
    forgot: int


class DigestOut(BaseModel):
    period: Period
    start: AwareDatetime
    end: AwareDatetime
    progressed: list[BandChangeOut]          # 进步了什么
    slipped: list[BandChangeOut]             # 哪些在退步 / 遗忘
    fading: list[FadingOut]                  # 快忘了的
    reviews: ReviewCountsOut                 # 这段时间的自评复习
    today: ReviewTodayOut                    # 今天该复习什么
