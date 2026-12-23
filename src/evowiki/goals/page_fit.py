"""Does a page written for one goal fit another goal that has the same knowledge point (a point is an abstract concept, a page explains it for one goal; sharing the point
shares neither the page nor what is asked of the learner)?

ONE call (purpose `goals.page_fit`, page-fit@v4, step 「已有页面能否复用」) reads the point, this goal
and the page's whole text and fills structured fields; code derives the verdict from them:
- `full`: every check holds (the page is not written around another object, by the model's own check
  with its evidence), everything is left, no difference to state. Opened as it is, no write;
- `partial`: most of it is left and the model states the differences, each with what holds here. The
  page is opened as it is, `note` beside it; the page itself is never changed;
- `none`: the page's core answer belongs to the other object, little is left, or it can state no
  difference although the page does not fit as it is. This goal gets its own page.

Whether a page fits is the model's judgement, on its evidence; code matches no words in the page. An answer that contradicts itself is asked again once with the problem, then
`none`: an own page is always correct. A call error propagates. Pure: the LLM is injected; goals/
never imports the LLM layer."""

import re
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from evowiki.goals.intake import _fence
from evowiki.goals.language import Language, language_rule
from evowiki.goals.observe import JsonLLM, refused

PURPOSE = "goals.page_fit"
COARSE_PURPOSE = "goals.page_fit.coarse"
PREFETCH_PURPOSE = "goals.page_fit.prefetch"
BACKFILL_PURPOSE = "goals.page_fit.backfill"
STEP = "page_fit"
FIT_VERSION = "page-fit@v5"
Verdict = Literal["full", "partial", "none"]
FitStage = Literal["full_text", "coarse_rejected", "coarse_unselected"]
PageCardGenerality = Literal["general", "domain_bound", "object_bound"]
_GEN_TO_ZH: dict[PageCardGenerality, str] = {
    "general": "通用原理",
    "domain_bound": "领域限定",
    "object_bound": "对象绑定",
}
_ZH_TO_GEN: dict[str, PageCardGenerality] = {
    **{v: k for k, v in _GEN_TO_ZH.items()},
    "general": "general",
    "domain_bound": "domain_bound",
    "object_bound": "object_bound",
}
_CARD_META_RE = re.compile(
    r"\[(?P<gen>通用原理|领域限定|对象绑定|general|domain_bound|object_bound)\]"
    r"(?:\s*对象：(?P<obj>[^；\n]+?))?"
    r"(?:\s*原目标：(?P<wf>[^；\n]+?))?$"
)


def format_page_card_summary(
    *,
    written_for: str = "",
    generality: PageCardGenerality = "domain_bound",
    bound_object: str = "",
    core_question: str = "",
    headings: Sequence[str] = (),
) -> str:
    """Format a 5-field `PageCard` into a compact <=320-char summary string (lossless for
    `parse_page_card_summary` while remaining human-readable for legacy summary displays)."""
    parts: list[str] = []
    cq = " ".join(core_question.split()).strip()[:120]
    if cq:
        parts.append(cq)
    meta = f"[{_GEN_TO_ZH[generality]}]"
    bo = " ".join(bound_object.split()).strip()[:60]
    if bo:
        meta += f" 对象：{bo}"
    wf = " ".join(written_for.split()).strip()[:80]
    if wf:
        meta += f" 原目标：{wf}"
    parts.append(meta)
    clean_headings = [" ".join(h.split()).strip() for h in headings if str(h).strip()][:8]
    if clean_headings:
        parts.append("小节：" + " / ".join(clean_headings))
    return "；".join(parts)[:320]


def parse_page_card_summary(summary: str) -> dict[str, Any]:
    """Recover structured 5-field `PageCard` fields from a `format_page_card_summary` string.
    Returns empty dict for unstructured legacy summaries."""
    text = (summary or "").strip()
    if not text:
        return {}
    segments = [seg.strip() for seg in text.split("；") if seg.strip()]
    meta_idx = next((i for i, seg in enumerate(segments) if _CARD_META_RE.match(seg)), None)
    if meta_idx is None:
        return {}
    m = _CARD_META_RE.match(segments[meta_idx])
    assert m is not None
    out: dict[str, Any] = {
        "generality": _ZH_TO_GEN[m.group("gen")],
        "bound_object": (m.group("obj") or "").strip(),
        "written_for": (m.group("wf") or "").strip(),
        "core_question": "；".join(segments[:meta_idx]).strip(),
        "headings": (),
    }
    for seg in segments[meta_idx + 1:]:
        if seg.startswith("小节："):
            raw = seg.removeprefix("小节：").strip()
            out["headings"] = tuple(h.strip() for h in raw.split(" / ") if h.strip())[:8]
            break
    return out


class PageFit(BaseModel):
    """One judgement, kept per point, page version and goal context (the key is `fresh`'s): opening
    the point again reads this, no call.

    `stage` distinguishes how a `none` verdict was produced:
    - `full_text`: full-text `judge_fit` verdict (settled for this page version + context).
    - `coarse_rejected`: Listwise coarse screen returned `best_page_id=None` (all candidates
      rejected as wrong object/scope; settled for this version + context).
    - `coarse_unselected`: another candidate was picked as top-1 by coarse screen; NOT full-text
      rejected, so if the top-1 pick fails full-text verification, secondary candidates remain
      eligible for re-screening within budget."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    map_id: str
    node_id: str
    page_id: str
    page_version: str               # goals never hash a page: wikiapp.page_version.page_text_fingerprint
    context: str                    # `fit_context`
    verdict: Verdict
    why: str = ""
    note: str = ""                  # partial: what this goal adds; "" otherwise
    written_for: str = ""           # the goal the page was written for
    stage: FitStage = "full_text"

    def fresh(self, page_version: str, context: str) -> bool:
        return self.page_version == page_version and self.context == context


class _Check(BaseModel):
    model_config = ConfigDict(extra="ignore", strict=True)

    fits: bool = False
    evidence: str = Field(default="", description="不成立时：从页面原文摘一句；成立时：一句话说为什么")


class _Difference(BaseModel):
    model_config = ConfigDict(extra="ignore", strict=True)

    page_says: str = ""
    here: str = Field(default="", description="这个目标里的具体说法")


class _FitOut(BaseModel):
    model_config = ConfigDict(extra="ignore", strict=True)

    core_question: str = ""
    definition: _Check = _Check()
    scope: _Check = _Check()
    examples: _Check = _Check()
    steps: _Check = _Check()
    own_object: _Check = _Check()
    differences: list[_Difference] = []
    same_answer: bool = False
    remaining: Literal["all", "most", "little"] = "little"
    why: str = Field(default="", description="一句话，为什么")
    note: str = ""


FIT_PROMPT = """学习者在学「{goal}」，现在要学其中的知识点「{point}」。{about}
Wiki 里已有一页讲这个知识点，是为「{written_for}」写的：
{page}

判断这一页能不能给这个目标用。只看内容是否相容，不看字面相似：
⟦g:page_fit⟧- core_question：这一页要回答的那个核心问题，一句话。
- definition：页面讲的这个知识点，和这个目标要的是不是同一件事。
- scope：讲解范围够不够这个目标用，有没有大段内容在这个目标里用不上。
- examples：例子和说法放到这个目标里是否成立。
- steps：具体操作、数值和判断标准放到这个目标里是否成立。
- own_object：学习者在学的是「{goal}」。页面的页头、开头或例子如果在讲另一个具体对象（比如另一种动物、另一款产品），读的人会以为这页在讲那个对象：fits 为 false，evidence 摘那句原文。只是提到一个知识点或一门学问的名字，不算：fits 为 true。
- same_answer：只看 core_question 这一句，不看页面里顺带讲的通用内容。它问的是做法或原理，换个对象思路还能用：true；它问的就是那个对象自己的东西（它的数值、它特有的结构），换个对象就是另一个问题：false。
- remaining：把只对那个对象成立的内容（它的数值、做法、例子）都去掉，还剩多少对这个目标有用：all 全部；most 主要内容还在；little 只剩零散的常识或框架。
- differences：这个目标和页面不同的地方，每条写页面的说法和这个目标里的具体说法，按你知道的写。说不出具体说法就不写这条；「以资料为准」「自己查一下」不算。
- note：有 differences 时，学习者读完这一页接着读的一小段话，把这些差异讲清楚，不重复页面讲过的，用普通文字，不用 Markdown；没有 differences 时填空字符串。

例子（只演示怎么判）：
- 《这款卡车的标准胎压是多少》给「轿车」：答案就是这款卡车的数值，same_answer 是 false，remaining 是 little。
- 《你在给卡车选轮胎》给「轿车」：选法相同，只有规格不同，same_answer 是 true，own_object 的 fits 是 false，remaining 是 most，differences 写轿车的规格。
- 《什么是摩擦系数》给「轿车」：不提任何车，same_answer 是 true，own_object 的 fits 是 true，remaining 是 all，differences 为空。⟦/g⟧
{retry}只回复一个 JSON 对象，字段按这个顺序：core_question、definition、scope、examples、steps、own_object（这五项各有 fits、evidence）、differences（各有 page_says、here）、same_answer、remaining、why、note。先写前面的，再根据它们定 same_answer 和 remaining。
{language_rule}"""
RETRY = "你上一次的回答没法使用：{problem}\n"
FAILED_CHECK = "{names} 不成立，却没有写出和这个目标不同的地方。写出具体差异（differences）并在 note 里写明；说不出来就把 remaining 写成 little。"


@dataclass(frozen=True)
class PageText:
    """What the page says, as it is judged: its header line and its sections."""

    title: str
    profile: str
    sections: tuple[tuple[str, str], ...]   # heading, body

    def rendered(self) -> str:
        head = [f"标题：{self.title}", *([f"页头：{self.profile}"] if self.profile else [])]
        return "\n\n".join(["\n".join(head), *(f"## {h}\n{b}" for h, b in self.sections)])


def fit_prompt(*, goal: str, point: str, about: str, written_for: str, page: PageText, problem: str = "",
               language: Language = "zh") -> str:
    return FIT_PROMPT.format(goal=goal, point=point, about=about, written_for=written_for,
                             page=_fence(page.rendered()), retry=RETRY.format(problem=problem) if problem else "",
                             language_rule=language_rule(language))


def _stated(out: _FitOut) -> bool:
    """Does the answer state a difference, with what holds here, and a note on it?"""
    return any(d.here.strip() for d in out.differences) and bool(out.note.strip())


def _problem(out: _FitOut) -> str:
    """Why an answer with no difference stated cannot be read as a full fit ("" when it can)."""
    failed = [n for n, c in (("definition", out.definition), ("scope", out.scope), ("examples", out.examples),
                             ("steps", out.steps), ("own_object", out.own_object)) if not c.fits]
    if failed or out.remaining != "all":
        return FAILED_CHECK.format(names="、".join(failed) or "remaining")
    return ""


class PageCardCandidate(BaseModel):
    """Compact 5-field page card input for Tier-3 Listwise coarse screening."""

    model_config = ConfigDict(frozen=True)

    page_id: str
    title: str
    written_for: str = ""
    summary: str = ""
    generality: Literal["", "general", "domain_bound", "object_bound"] = ""
    bound_object: str = ""
    core_question: str = ""
    headings: tuple[str, ...] = ()


class PageCardBackfillOut(BaseModel):
    """Structured 5-field `PageCard` produced by lazy backfill for legacy pages."""

    model_config = ConfigDict(extra="ignore")

    written_for: str = ""
    generality: PageCardGenerality = "domain_bound"
    bound_object: str = ""
    core_question: str = ""
    headings: list[str] = Field(default_factory=list)


BACKFILL_CARD_PROMPT = """请为下面这篇已写好的 Wiki 页面生成一张紧凑的 5 字段结构化索引卡（用于后续目标复用粗筛，总长不超过 150 字）：
原目标提示：{written_for}
{page}

字段要求：
- written_for：这篇页面是为哪个学习目标/语境写的（<=80 字）。
- generality：只能是 "general"（通用原理，不绑定具体对象）、"domain_bound"（绑定特定学科或框架）、"object_bound"（绑定具体对象/物种/产品案例）之一。
- bound_object：绑定的具体对象、框架或案例名称；如果是通用页填 ""。
- core_question：这篇页面回答的核心问题，一句话（<=120 字）。
- headings：本页一级小节骨架标题列表（最多 8 条）。

只回复一个 JSON 对象：{{"written_for":"...","generality":"general|domain_bound|object_bound","bound_object":"...","core_question":"...","headings":["..."]}}
{language_rule}"""


def backfill_page_card(
    llm: JsonLLM,
    *,
    page: PageText,
    written_for: str = "",
    language: Language = "zh",
    purpose: str = BACKFILL_PURPOSE,
) -> PageCardBackfillOut:
    """Single-shot structured 5-field `PageCard` backfill for a legacy un-carded page."""
    prompt = BACKFILL_CARD_PROMPT.format(
        written_for=written_for or "（未标明）",
        page=_fence(page.rendered()[:6000]),
        language_rule=language_rule(language),
    )
    out = llm("generator", purpose, prompt, PageCardBackfillOut)
    headings = [h.strip() for h in out.headings if h.strip()][:8] or [
        h for h, _ in page.sections if h.strip()
    ][:8]
    return PageCardBackfillOut(
        written_for=(out.written_for.strip() or written_for)[:80],
        generality=out.generality,
        bound_object=out.bound_object.strip()[:60],
        core_question=(out.core_question.strip() or page.title)[:120],
        headings=headings,
    )


class PageFitCoarseOut(BaseModel):
    """Structured output of Tier-3 Listwise coarse screening: at most ONE candidate page_id,
    or None if all candidates clearly belong to another object/scope."""

    model_config = ConfigDict(extra="ignore")

    best_page_id: str | None = None
    confidence: Literal["high", "medium", "none"] = "none"
    reason: str = ""


COARSE_FIT_PROMPT = """学习者在学「{goal}」，现在要学其中的知识点「{point}」。{about}
以下是 Wiki 中为其他学习目标写过的多篇候选页面的摘要卡片（只包含摘要，不含全文）：
{cards}

请你做一次快速粗筛（Listwise）：
- 从上述候选页面中最多挑出 **1 篇** 最有可能直接复用或仅补少量差异即可复用的页面，将其 page_id 写入 `best_page_id`。
- 如果所有候选明显都是针对完全不同的具体对象（例如给另一种动物/另一款产品写的专有参数）或范围完全不符，请将 `best_page_id` 设为 `null`，`confidence` 设为 `"none"`。
- `best_page_id` 只能是上面列表中的某一个精确 page_id 或 `null`，严禁编造。

只回复一个 JSON 对象：{{"best_page_id": "<page_id 或 null>", "confidence": "high|medium|none", "reason": "一句话理由"}}
{language_rule}"""


def coarse_screen_fit(
    llm: JsonLLM,
    *,
    goal: str,
    point: str,
    definition: str,
    scope: str,
    candidates: Sequence[PageCardCandidate],
    language: Language = "zh",
    purpose: str = COARSE_PURPOSE,
) -> PageFitCoarseOut:
    """Tier-3 Listwise coarse screen over Page Cards (at most 1 LLM call; 0 calls when empty)."""
    if not candidates:
        return PageFitCoarseOut(best_page_id=None, confidence="none", reason="no_candidates")
    about = "".join(f"{x}。" for x in (definition, scope if scope != definition else "") if x)
    lines = []
    valid_ids = {c.page_id for c in candidates}
    for c in candidates:
        parts: list[str] = []
        if c.written_for:
            parts.append(f"原目标：{c.written_for}")
        if c.generality:
            parts.append(f"通用性：{_GEN_TO_ZH[c.generality]}")
        if c.bound_object:
            parts.append(f"绑定对象：{c.bound_object}")
        if c.core_question:
            parts.append(f"核心问题：{c.core_question}")
        if c.headings:
            parts.append("小节：" + " / ".join(c.headings[:8]))
        summary = (c.summary or "").strip().replace("\n", " ")[:320]
        if summary and not c.core_question:
            parts.append(summary)
        detail = "；".join(parts) or "（无摘要）"
        lines.append(f"- [{c.page_id}] 《{c.title}》：{detail}")
    prompt = COARSE_FIT_PROMPT.format(
        goal=goal,
        point=point,
        about=about,
        cards=_fence("\n".join(lines)),
        language_rule=language_rule(language),
    )
    out = llm("generator", purpose, prompt, PageFitCoarseOut)
    chosen = out.best_page_id.strip() if isinstance(out.best_page_id, str) and out.best_page_id.strip() else None
    if chosen is not None and chosen not in valid_ids:
        return PageFitCoarseOut(
            best_page_id=None,
            confidence="none",
            reason=f"unknown_candidate_fallback_none:{chosen}",
        )
    return PageFitCoarseOut(best_page_id=chosen, confidence=out.confidence, reason=out.reason.strip())


def judge_fit(llm: JsonLLM, *, goal: str, point: str, definition: str, scope: str, page: PageText,
              written_for: str, language: Language = "zh",
              purpose: str = PURPOSE) -> tuple[Verdict, str, str]:
    """(verdict, why, note) for the page on this goal's point (module doc)."""
    about = "".join(f"{x}。" for x in (definition, scope if scope != definition else "") if x)
    problem = ""
    for attempt in range(2):
        out = llm("generator", purpose, fit_prompt(goal=goal, point=point, about=about, written_for=written_for,
                                                   page=page, problem=problem, language=language), _FitOut)
        why = out.why.strip()
        if out.remaining == "little" or not out.same_answer:
            return "none", why, ""
        if _stated(out):
            return "partial", why, out.note.strip()
        problem = _problem(out)
        if not problem:
            return "full", why, ""
        if attempt == 0:
            refused(llm, problem)
    return "none", problem, ""
