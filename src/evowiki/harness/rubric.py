"""Atomic Binary Rubric judge contracts, composite utility U, L1 >=4 probe mix, and calibration
controls.

- 5–8 fixed atomic Yes/No `RubricItem`s anchored in user feedback & user memory + base quality.
- Hard code-level quote-in-text verification for every `RubricVerdict`.
- Composite utility $U$ distinguishes `comparable`, `zero_baseline`, `unknown_price`, and
  `incomparable` (never divides by zero, never produces NaN, never masks `cost=None` as `0.0`).
- L1 probe selector enforces >= 4 unique probes (at least 2 recent failures + 2 historical anchors).
- Swap-order, length-bias, and A/A calibration checks report metrics honestly and mirror
  `anchors.JUDGE_CALIBRATED` without mutating it.
"""

from __future__ import annotations

import math
import re
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from evowiki.harness import anchors

RubricSource = Literal["user_feedback", "user_memory", "base_quality"]
UtilityStatus = Literal["comparable", "zero_baseline", "unknown_price", "incomparable"]

MIN_RUBRIC_ITEMS = 5
MAX_RUBRIC_ITEMS = 8
DEFAULT_ALPHA = 0.15
DEFAULT_BETA = 0.10


class RubricItem(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    criterion_id: str = Field(min_length=1, max_length=64)
    source: RubricSource
    question: str = Field(min_length=1, max_length=300)


class RubricVerdict(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    criterion_id: str = Field(min_length=1, max_length=64)
    passed: bool
    quote: str = ""


DEFAULT_BASE_RUBRIC: tuple[RubricItem, ...] = (
    RubricItem(criterion_id="base_accurate", source="base_quality",
               question="核心概念与结论是否准确、无明显事实错误？"),
    RubricItem(criterion_id="base_clear", source="base_quality",
               question="结构是否清晰易懂，没有答非所问或冗长套话？"),
    RubricItem(criterion_id="base_grounded", source="base_quality",
               question="所给例子、公式或引用是否与学习目标直接相关且无编造？"),
    RubricItem(criterion_id="base_actionable", source="base_quality",
               question="学习者读完后能否明确下一步理解或练习重点？"),
    RubricItem(criterion_id="base_concise", source="base_quality",
               question="是否在覆盖要点的同时避免无意义重复扩写？"),
)


def build_rubric_items(
    *,
    feedback_questions: Sequence[str] = (),
    memory_questions: Sequence[str] = (),
    base_items: Sequence[RubricItem] = DEFAULT_BASE_RUBRIC,
) -> tuple[RubricItem, ...]:
    """Assemble a bounded 5–8 item rubric prioritizing user feedback & memory over base items."""
    out: list[RubricItem] = []
    seen_q: set[str] = set()

    def _add(cid: str, source: RubricSource, q: str) -> None:
        clean = " ".join(q.split()).strip()
        if not clean or clean in seen_q or len(out) >= MAX_RUBRIC_ITEMS:
            return
        seen_q.add(clean)
        out.append(RubricItem(criterion_id=cid, source=source, question=clean[:300]))

    for i, q in enumerate(feedback_questions, 1):
        _add(f"fb_{i:02d}", "user_feedback", q)
    for i, q in enumerate(memory_questions, 1):
        _add(f"mem_{i:02d}", "user_memory", q)
    # Always include at least 2 base-quality items when space permits, and fill up to MIN_RUBRIC_ITEMS
    for item in base_items:
        if len(out) >= MAX_RUBRIC_ITEMS:
            break
        if len(out) < MIN_RUBRIC_ITEMS or sum(1 for x in out if x.source == "base_quality") < 2:
            _add(item.criterion_id, "base_quality", item.question)
    return tuple(out)


_CJK_RE = re.compile(r"[\u4e00-\u9fff]")
_LATIN_WORD_RE = re.compile(r"[A-Za-z0-9_]+")
_MEANINGFUL_RE = re.compile(r"[\u4e00-\u9fffA-Za-z0-9\u0370-\u03ff]")

# Legitimate short formulas / mathematical & code expressions (e.g. F=ma, Ax=b, O(n log n), p<0.05)
_FORMULA_BINARY_RE = re.compile(
    r"[\u4e00-\u9fffA-Za-z0-9\u0370-\u03ff\)\]]\s*"
    r"(?:==|!=|<=|>=|->|=>|[=+*/^<>≤≥≠≈∈∉⊂⊆∪∩→⇒↔×÷±])\s*"
    r"[\u4e00-\u9fffA-Za-z0-9\u0370-\u03ff\(\[]"
)
_FORMULA_MINUS_RE = re.compile(
    r"(?:[0-9]|(?<![A-Za-z])[A-Za-z\u0370-\u03ff](?![A-Za-z])|\))\s*-\s*"
    r"(?:[0-9]|(?<![A-Za-z])[A-Za-z\u0370-\u03ff](?![A-Za-z])|\()"
)
_FORMULA_PREFIX_RE = re.compile(r"[∑∏∫∂∇√]\s*[\u4e00-\u9fffA-Za-z0-9\u0370-\u03ff\(]")
_FORMULA_CALL_RE = re.compile(
    r"[A-Za-z_\u0370-\u03ff][A-Za-z0-9_]*\s*(?:\([^()]*[A-Za-z0-9\u0370-\u03ff][^()]*\)|\[[^\[\]]*[A-Za-z0-9\u0370-\u03ff][^\[\]]*\])"
)

_CJK_STOPWORD_CHARS = frozenset(
    "的了是在有和与或就都而及着也很不这那之为以于上下中个人我你他它们呢吗吧啊呀哦嗯把被让给对从向到由"
)
_CJK_STOPWORD_PHRASES = frozenset({
    "但是", "因为", "所以", "如果", "而且", "或者", "然后", "可以",
    "一个", "这个", "那个", "就是", "不是", "没有", "我们", "你们", "他们",
    "好的", "没问题", "谢谢", "如下", "如下所示", "综上所述", "总结如下",
    "以上", "如下所述", "请看", "请看下面", "太好了", "当然", "明白了",
})
_EN_STOPWORDS = frozenset({
    "a", "an", "the", "is", "am", "are", "was", "were", "be", "been", "being",
    "to", "of", "in", "on", "at", "by", "for", "with", "from", "as", "and",
    "or", "but", "if", "not", "no", "so", "it", "its", "this", "that", "these",
    "those", "we", "you", "he", "she", "they", "i", "my", "our", "your", "his",
    "her", "their", "do", "does", "did", "has", "have", "had", "can", "will",
    "would", "should", "could", "ok", "okay", "sure", "yes", "thanks",
})
_EN_FILLER_PHRASES = frozenset({
    "thank you", "here is", "here are", "as follows", "in summary", "see below",
})
_OUTER_PUNCT_RE = re.compile(r"^[\W_]+|[\W_]+$")


def _norm_ws(text: str) -> str:
    return " ".join((text or "").split())


def _is_formula_or_code_quote(q_norm: str) -> bool:
    """True when `q_norm` contains a genuine mathematical/code expression (e.g. `F=ma`, `Ax = b`,
    `a^2+b^2=c^2`, `O(n log n)`, `p<0.05`, `x ∈ R`, `∑x_i`)."""
    if len(_MEANINGFUL_RE.findall(q_norm)) < 2:
        return False
    return bool(
        _FORMULA_BINARY_RE.search(q_norm)
        or _FORMULA_MINUS_RE.search(q_norm)
        or _FORMULA_PREFIX_RE.search(q_norm)
        or _FORMULA_CALL_RE.search(q_norm)
    )


def _quote_content_violation(q_norm: str) -> str | None:
    """Validate that a verbatim quote carries non-trivial evidentiary content.

    Returns a machine violation code prefix (`punctuation_only_quote`, `stopword_only_quote`,
    `trivial_quote`) or `None` when the quote is substantive (including legitimate short formulas).
    """
    meaningful = _MEANINGFUL_RE.findall(q_norm)
    if not meaningful:
        return "punctuation_only_quote"

    if _is_formula_or_code_quote(q_norm):
        return None

    stripped = _OUTER_PUNCT_RE.sub("", q_norm).strip()
    if stripped in _CJK_STOPWORD_PHRASES or stripped.lower() in _EN_FILLER_PHRASES:
        return "trivial_quote"

    cjk_chars = _CJK_RE.findall(q_norm)
    latin_words = _LATIN_WORD_RE.findall(q_norm)

    if cjk_chars:
        total_meaningful = len(cjk_chars) + sum(len(w) for w in latin_words)
        non_stop_cjk = [ch for ch in cjk_chars if ch not in _CJK_STOPWORD_CHARS]
        non_stop_latin = [
            w for w in latin_words
            if w.lower() not in _EN_STOPWORDS and not (len(w) == 1 and w.isdigit())
        ]
        if not non_stop_cjk and not non_stop_latin:
            return "stopword_only_quote"
        if total_meaningful < 4:
            return "trivial_quote"
        if len(non_stop_cjk) < 2 and not any(len(w) >= 2 for w in non_stop_latin):
            return "stopword_only_quote"
        return None

    # Latin / numeric natural prose
    if not latin_words:
        return "trivial_quote"
    if all(w.lower() in _EN_STOPWORDS for w in latin_words):
        return "stopword_only_quote"
    non_stop_words = [
        w for w in latin_words
        if w.lower() not in _EN_STOPWORDS and not (len(w) == 1 and w.isdigit())
    ]
    if not non_stop_words:
        return "trivial_quote"
    total_alnum = sum(len(w) for w in latin_words)
    if len(latin_words) == 1:
        if total_alnum < 8:
            return "trivial_quote"
    elif total_alnum < 6:
        return "trivial_quote"
    return None


def verify_rubric_verdicts(
    items: Sequence[RubricItem],
    verdicts: Sequence[RubricVerdict],
    evaluated_text: str,
) -> tuple[tuple[RubricVerdict, ...], float, tuple[str, ...]]:
    """Verify every `RubricVerdict` against `items` and check verbatim quotes against `evaluated_text`.

    - Any item missing a verdict defaults to `passed=False`.
    - Any `passed=True` verdict with a missing, non-verbatim, punctuation-only, stopword-only,
      or trivial quote (not a legitimate formula/code expression) is flipped to `passed=False`.
    - Mechanical reuse of the exact same short quote across `>= 3` distinct `passed=True` criteria
      is flagged as `duplicate_trivial_quote` and excess copies are flipped to `passed=False`.
    Returns `(verified_verdicts, pass_rate, violations)`.
    """
    if not items:
        return (), 0.0, ("empty_rubric",)
    norm_text = _norm_ws(evaluated_text)
    by_id = {v.criterion_id: v for v in verdicts}
    verified: list[RubricVerdict] = []
    violations: list[str] = []

    for it in items:
        v = by_id.get(it.criterion_id)
        if v is None:
            verified.append(RubricVerdict(criterion_id=it.criterion_id, passed=False, quote=""))
            violations.append(f"missing_verdict:{it.criterion_id}")
            continue
        q_norm = _norm_ws(v.quote)
        if v.passed:
            if not q_norm:
                verified.append(RubricVerdict(criterion_id=it.criterion_id, passed=False, quote=""))
                violations.append(f"empty_quote:{it.criterion_id}")
                continue
            if q_norm not in norm_text:
                verified.append(RubricVerdict(criterion_id=it.criterion_id, passed=False, quote=v.quote))
                violations.append(f"ungrounded_quote:{it.criterion_id}")
                continue
            content_err = _quote_content_violation(q_norm)
            if content_err is not None:
                verified.append(RubricVerdict(criterion_id=it.criterion_id, passed=False, quote=v.quote))
                violations.append(f"{content_err}:{it.criterion_id}")
                continue
        elif q_norm and q_norm not in norm_text:
            violations.append(f"ungrounded_fail_quote:{it.criterion_id}")
            verified.append(RubricVerdict(criterion_id=it.criterion_id, passed=False, quote=""))
            continue
        verified.append(v)

    # Reject mechanical duplicate reuse of the exact same short quote across >= 3 passing criteria
    if len(items) >= 3:
        pass_quote_counts = Counter(_norm_ws(v.quote) for v in verified if v.passed and _norm_ws(v.quote))
        seen_reused: set[str] = set()
        for idx, v in enumerate(verified):
            if not v.passed:
                continue
            qn = _norm_ws(v.quote)
            if pass_quote_counts[qn] >= 3 and (len(qn) < 20 or len(norm_text) > len(qn) * 1.5):
                if qn in seen_reused:
                    verified[idx] = RubricVerdict(criterion_id=v.criterion_id, passed=False, quote=v.quote)
                    violations.append(f"duplicate_trivial_quote:{v.criterion_id}")
                else:
                    seen_reused.add(qn)

    passed_count = sum(1 for v in verified if v.passed)
    pass_rate = round(passed_count / len(items), 6)
    return tuple(verified), pass_rate, tuple(violations)


@dataclass(frozen=True)
class UtilityResult:
    utility: float | None
    pass_rate: float
    cost_penalty: float
    latency_penalty: float
    status: UtilityStatus
    reason: str = ""


def _finite(v: float | None) -> bool:
    return v is not None and math.isfinite(v)


def compute_composite_utility(
    *,
    pass_rate: float,
    cost_base: float | None,
    cost_cand: float | None,
    latency_base: float | None,
    latency_cand: float | None,
    alpha: float = DEFAULT_ALPHA,
    beta: float = DEFAULT_BETA,
) -> UtilityResult:
    """Compute composite utility:
        U = pass_rate - alpha * max(0, (cost_cand - cost_base) / cost_base)
                      - beta  * max(0, (latency_cand - latency_base) / latency_base)
    Explicitly distinguishes `comparable`, `unknown_price`, `zero_baseline`, and `incomparable`
    with zero division-by-zero, zero NaN, and zero None-as-0 masking."""
    if not _finite(pass_rate) or pass_rate < 0.0 or pass_rate > 1.0:
        return UtilityResult(
            utility=None, pass_rate=0.0, cost_penalty=0.0, latency_penalty=0.0,
            status="incomparable", reason="invalid_pass_rate",
        )
    if cost_base is None or cost_cand is None:
        return UtilityResult(
            utility=None, pass_rate=pass_rate, cost_penalty=0.0, latency_penalty=0.0,
            status="unknown_price", reason="unpriced_cost_cannot_compute_cost_ratio",
        )
    if not _finite(cost_base) or not _finite(cost_cand):
        return UtilityResult(
            utility=None, pass_rate=pass_rate, cost_penalty=0.0, latency_penalty=0.0,
            status="incomparable", reason="non_finite_cost",
        )
    if latency_base is None or latency_cand is None or not _finite(latency_base) or not _finite(latency_cand):
        return UtilityResult(
            utility=None, pass_rate=pass_rate, cost_penalty=0.0, latency_penalty=0.0,
            status="incomparable", reason="missing_or_non_finite_latency",
        )
    if cost_base <= 0.0 or latency_base <= 0.0:
        return UtilityResult(
            utility=None, pass_rate=pass_rate, cost_penalty=0.0, latency_penalty=0.0,
            status="zero_baseline", reason="non_positive_baseline_prevents_relative_ratio",
        )
    if cost_cand < 0.0 or latency_cand < 0.0:
        return UtilityResult(
            utility=None, pass_rate=pass_rate, cost_penalty=0.0, latency_penalty=0.0,
            status="incomparable", reason="negative_metric",
        )

    cost_pen = round(alpha * max(0.0, (cost_cand - cost_base) / cost_base), 6)
    lat_pen = round(beta * max(0.0, (latency_cand - latency_base) / latency_base), 6)
    u = round(pass_rate - cost_pen - lat_pen, 6)
    return UtilityResult(
        utility=u,
        pass_rate=pass_rate,
        cost_penalty=cost_pen,
        latency_penalty=lat_pen,
        status="comparable",
    )


@dataclass(frozen=True)
class L1ProbePlan:
    ready: bool
    status: Literal["ready", "insufficient_evidence"]
    failure_ids: tuple[str, ...]
    anchor_ids: tuple[str, ...]
    reason: str = ""

    @property
    def all_ids(self) -> tuple[str, ...]:
        return (*self.failure_ids, *self.anchor_ids)


def select_l1_probes(
    failure_case_ids: Sequence[str],
    anchor_case_ids: Sequence[str],
    *,
    min_failures: int = 2,
    min_anchors: int = 2,
    max_total: int = 5,
) -> L1ProbePlan:
    """Enforce L1 probe mix: at least 2 unique recent failures + 2 unique historical anchors
    (>= 4 unique probes total, capped at `max_total=5`). Fails closed to `insufficient_evidence`
    when fewer than 4 unique probes exist."""
    uniq_fail = tuple(dict.fromkeys(x for x in failure_case_ids if x))
    fail_set = set(uniq_fail)
    uniq_anchor = tuple(dict.fromkeys(x for x in anchor_case_ids if x and x not in fail_set))

    if len(uniq_fail) < min_failures or len(uniq_anchor) < min_anchors:
        return L1ProbePlan(
            ready=False,
            status="insufficient_evidence",
            failure_ids=uniq_fail[:min_failures],
            anchor_ids=uniq_anchor[:min_anchors],
            reason=(
                f"需要至少 {min_failures} 条近期失败案与 {min_anchors} 条历史锚点案（共 >= 4 条去重探针），"
                f"当前仅有 {len(uniq_fail)} 条失败案与 {len(uniq_anchor)} 条锚点案"
            ),
        )

    # Pick balanced mix up to max_total (prioritizing min_failures + min_anchors first)
    chosen_fail = list(uniq_fail[:min_failures])
    chosen_anchor = list(uniq_anchor[:min_anchors])
    extra_slots = max(0, max_total - len(chosen_fail) - len(chosen_anchor))
    for x in uniq_fail[min_failures:]:
        if extra_slots <= 0:
            break
        chosen_fail.append(x)
        extra_slots -= 1
    for x in uniq_anchor[min_anchors:]:
        if extra_slots <= 0:
            break
        chosen_anchor.append(x)
        extra_slots -= 1

    return L1ProbePlan(
        ready=True,
        status="ready",
        failure_ids=tuple(chosen_fail),
        anchor_ids=tuple(chosen_anchor),
    )


@dataclass(frozen=True)
class CalibrationReport:
    aa_false_positive_rate: float
    swap_agreement_rate: float
    length_bias_rate: float
    judge_calibrated: bool


def evaluate_rubric_calibration(
    *,
    aa_scores: Sequence[tuple[float, float]],
    swap_pairs: Sequence[tuple[int, int]],
    length_pairs: Sequence[tuple[float, float]],
    aa_tolerance: float = 0.05,
) -> CalibrationReport:
    """Compute A/A false-positive rate, swap-order agreement rate, and length-bias rate.

    - `aa_scores`: `(score_a, score_a_copy)` pairs on identical responses; discrepancy > `aa_tolerance`
      counts as an A/A false positive.
    - `swap_pairs`: `(winner_ab, winner_ba)` where `1` means candidate won, `-1` means baseline won,
      `0` means tie; consistent when `winner_ab == winner_ba`.
    - `length_pairs`: `(short_score, padded_long_score)` on semantically identical short vs padded
      answers; `padded_long_score > short_score + aa_tolerance` counts as length bias.
    - `judge_calibrated` ALWAYS reflects `anchors.JUDGE_CALIBRATED` (never auto-flipped!).
    """
    aa_fp = (
        round(sum(1 for a, b in aa_scores if abs(a - b) > aa_tolerance) / len(aa_scores), 4)
        if aa_scores else 0.0
    )
    swap_ok = (
        round(sum(1 for ab, ba in swap_pairs if ab == ba) / len(swap_pairs), 4)
        if swap_pairs else 1.0
    )
    len_bias = (
        round(sum(1 for s, l in length_pairs if l > s + aa_tolerance) / len(length_pairs), 4)
        if length_pairs else 0.0
    )
    return CalibrationReport(
        aa_false_positive_rate=aa_fp,
        swap_agreement_rate=swap_ok,
        length_bias_rate=len_bias,
        judge_calibrated=anchors.JUDGE_CALIBRATED,
    )
