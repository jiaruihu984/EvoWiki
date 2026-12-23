from typing import Annotated, Literal

from pydantic import BaseModel, Field

from evowiki.goals.contracts import Aspect, Band, ConceptRole
from evowiki.goals.language import Language

from .common import ChangeOut, _In
from .goals import MapCardOut
from .paths import PathCardOut


# ---- catalog ----
class PageCardOut(BaseModel):
    page_id: str
    title: str
    goal: str
    stale: bool                          # 「待更新」
    done: bool
    organized: bool


class ShelfOut(BaseModel):
    pages: list[PageCardOut]             # the pages shelved as reference cards


class SettingsPatch(_In):
    namespace: str = Field(pattern=r"^[a-z][a-z0-9_]{0,63}$")
    payload: dict = Field(min_length=1)
    expected_version: int | None = Field(default=None, ge=0, strict=True)


class SettingsIO(_In):
    review_per_day: int = Field(default=10, ge=0, le=500)   # 每天最多复习几条 (a batch; more on request)
    # 单页写作花费上限（美元）；None = 不限（开发期默认）
    page_limit_usd: Annotated[float, Field(allow_inf_nan=False, ge=0.05, le=10000.0)] | None = None
    language: Language = "zh"                               # 生成内容的语言

class CatalogOut(BaseModel):
    learning: list[PageCardOut]          # 在学
    shelf: ShelfOut                      # 参考书架
    settings: SettingsIO
    current_page: str | None
    names: dict[str, str] = {}                 # every concept / page id referenced -> display name
    paths: list[PathCardOut] = []                          # 学习路径
    maps: list[MapCardOut] = []                            # 大目标的学习地图


# ---- K grid ----
class NoteOut(BaseModel):
    entry_id: str
    cell: str
    kind: Literal["quiz", "check", "self", "feedback", "ask", "declare", "review"]
    text: str                            # raw content: user's quote / LLM reason / option text
    evidence_ref: str
    label: str | None = None             # quiz evidence: 「题目：<题干>；选了「…」」 shown as-is; else / old None


class CellBeliefOut(BaseModel):
    cell: str
    concept_id: str                      # concept name is on KConceptOut.name
    aspect: Aspect
    band: Band
    m: float
    u: float
    recall: float
    direct: float
    inferred_pos: float
    inferred_neg: float
    inferred_only: bool
    declared: Literal["know", "dont"] | None


class KConceptOut(BaseModel):
    id: str
    name: str
    role: ConceptRole | None
    aspects: list[Aspect]
    prereqs: list[str]
    on_current_page: bool
    cells: list[CellBeliefOut]
    notes: list[NoteOut]


class KGridOut(BaseModel):
    concepts: list[KConceptOut]


class DeclareIn(_In):
    value: Literal["know", "dont"] | None


class DeclareOut(BaseModel):
    cell: CellBeliefOut
    change: ChangeOut


# ---- GET /wiki/engine (the plugin's 参数 tab) ----

class EnginePromptOut(BaseModel):
    """One step of the pipeline: the prompt version ids it uses (joined with " · "), the model this
    user's calls would go to right now (human label), and the prompt text verbatim (per-call parts
    as 〈…〉 placeholders; several prompts each under a one-line 【id】 header)."""

    step: str
    ver: str
    model: str | None = None
    text: str


class EngineParamOut(BaseModel):
    """One tunable θ_infer path (teach/infer_paths.PATHS order): its Chinese label, the formatted
    value ("0.6", "× 1.0"), whether it is the default, and — when tuned — the date (ISO, in
    EVOWIKI_USAGE_TZ) and why of the latest live track-A patch that set it (None when unknown)."""

    path: str
    label: str
    description: str
    value: str
    default: bool
    tuned_at: str | None = None
    why: str | None = None


class EngineOut(BaseModel):
    prompts: list[EnginePromptOut]
    params: list[EngineParamOut]


# ---- /wiki/prompts (Prompt 设置 参数 redesign D1 / D3) ----

class PromptIn(_In):
    """The user's own guidance for one step (checked by `bot.prompts.validate`: 422 with a plain
    Chinese reason)."""

    text: str


class PromptStepOut(BaseModel):
    """One model step (contracts/prompt_steps.STEPS order): its key, learner-facing name, the guidance
    the model reads now (`text`: the user's override, else the default), the default wording
    (per-call parts as 〈…〉 placeholders) and whether the user changed it. `format_note`: on
    `understand` when his own wording was kept as 拿不准 by the old-format rules
    (`harness.understand_format` item 1), else ""."""

    step: str
    name: str
    category: Literal["global", "planning", "materials", "writing", "review", "assistant", "memory"]
    description: str
    text: str
    default_text: str
    edited: bool
    format_note: str = ""
