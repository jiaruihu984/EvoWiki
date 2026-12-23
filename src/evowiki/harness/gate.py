"""The gates over the judge's comparisons. Orientation: `a` is the candidate text, `b` the current-pack
reference, so a loss is winner "b". A flipped comparison is already a tie, so every loss is a clear
loss.

`check` is the first step of the harness round's gate (`round`, step 5; `harness.evidence` is the
judged part after it). A smoke check, not a proof. The candidate pack rewrites a section or two (`anchors.SMOKE_CASES`); the change is
applied when it wrote every one it was asked to (a case it could not write is `broken`, and one fails
it) and the composition cites its evidence. Nothing is judged: the live A/A run showed the judge picks
the longer text 9 times in 10 and splits identical packs into wins and losses, so a win count over a
handful of cases is noise, not worth the replays of the current pack it needs. Protection after the apply is the user's undo (a lesson)
and `observe`'s rollback.

`layers` is the round's last word: code on whether the task got done, the judge on the content.

`decide` is the stricter evidence rule, kept for forge code patches
(`patch_gate`), whose pass only hands the patch to the user's review."""

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Literal

from evowiki.harness import anchors
from evowiki.harness.anchors import LAMBDA, MIN_CASES, WIN_MARGIN
from evowiki.harness.judge import Comparison
from evowiki.harness.rubric import (
    L1ProbePlan,
    RubricItem,
    RubricVerdict,
    UtilityResult,
    compute_composite_utility,
    select_l1_probes,
    verify_rubric_verdicts,
)


@dataclass(frozen=True)
class GateDecision:
    verdict: Literal["pass", "thin", "fail"]
    reasons: tuple[str, ...]
    wins: int
    losses: int
    ties: int
    anchor_losses: int
    utility_delta: float


def decide(
    problem: Sequence[Comparison],
    anchors: Sequence[Comparison],
    *,
    complexity: float,
    cited: bool,
) -> GateDecision:
    wins = sum(c.winner == "a" for c in problem)
    losses = sum(c.winner == "b" for c in problem)
    ties = len(problem) - wins - losses
    anchor_losses = sum(c.winner == "b" for c in anchors)
    delta = wins - losses - LAMBDA * complexity

    fail: list[str] = []
    thin: list[str] = []
    if losses:
        fail.append(f"{losses} 段明显劣于现行版本")
    if anchor_losses:
        fail.append(f"锚点样例中 {anchor_losses} 段劣于现行版本")
    if len(problem) < MIN_CASES:
        thin.append(f"问题样例不足：{len(problem)} 段，至少需要 {MIN_CASES} 段")
    if wins < WIN_MARGIN:
        thin.append(f"胜出段数不足：{wins} 段，至少需要 {WIN_MARGIN} 段")
    if wins < losses + WIN_MARGIN:
        fail.append(f"胜 {wins} 段、负 {losses} 段，差距不足 {WIN_MARGIN} 段")
    if delta <= 0:
        fail.append(f"净收益 {delta:.2f} 不大于 0")
    if not cited:
        fail.append("改动未引用证据")

    if losses or anchor_losses:
        verdict = "fail"
    elif thin:
        verdict = "thin"
    elif fail:
        verdict = "fail"
    else:
        verdict = "pass"
    reasons = tuple(fail + thin) or ("证据充分，通过",)
    return GateDecision(verdict, reasons, wins, losses, ties, anchor_losses, delta)


@dataclass(frozen=True)
class TaskLayer:
    """What code knows of the task, from real turns graded by code (never a replay). `outcome`:
    restored (cases fixed past the sign test, none broken), broken (a confirmed new failure),
    unchanged, unknown (a run that did not finish or cannot be compared), not_run. `says`: in words."""

    outcome: Literal["restored", "broken", "unchanged", "unknown", "not_run"]
    says: str = ""


NOT_RUN = "未运行真实回归"
ACTS_UNPROVEN = "重放中的动作发生变化（{what}）；因重放不执行写操作，须通过真实回归验证，证据不足"


def content_loss(content: GateDecision) -> bool:
    return content.verdict == "fail" and (content.anchor_losses > 0 or content.losses > content.wins)


def layers(task: TaskLayer, content: GateDecision, *, acted: Sequence[str] = (),
           failed_validation: bool = False) -> GateDecision:
    """The gate's verdict from its two layers. A task code confirmed failing never wins on its words;
    a replay that acts differently proves nothing until real turns do; with the task settled, the
    judge decides on content, and its loss on content stands against a task restored."""
    if task.outcome == "broken":
        verdict: Literal["pass", "thin", "fail"] = "fail"
        why = task.says
    elif failed_validation:
        verdict, why = content.verdict, "；".join(content.reasons)
    elif content_loss(content):
        verdict, why = "fail", "；".join(content.reasons)
    elif task.outcome == "unknown":
        verdict, why = "thin", f"证据不足：{task.says}"
    elif task.outcome == "restored":
        verdict, why = "pass", task.says
    elif content.verdict == "fail":
        verdict, why = "fail", "；".join(content.reasons)
    elif acted:
        verdict, why = "thin", ACTS_UNPROVEN.format(what="、".join(acted))
    else:
        verdict, why = content.verdict, "；".join(content.reasons)
    first = f"第一层（代码判定任务，真实回归）：{task.says or NOT_RUN}"
    second = f"第二层（裁判比较内容，重放）：{'；'.join(content.reasons)}"
    return GateDecision(verdict, (why, first, second), content.wins, content.losses, content.ties,
                        content.anchor_losses, content.utility_delta)


def check(written: int, *, broken: Sequence[tuple[str, str]], complexity: float,
          cited: bool) -> GateDecision:
    """The round's smoke check (module doc). `written`: the touched cases the candidate pack wrote;
    `broken`: (case id, reason) of every one it could not write while the current pack could.
    Verdicts: fail on a broken case or no citation; thin when nothing could be written at all;
    else pass. Nothing is judged, so the win / loss fields are 0."""
    fail: list[str] = []
    if broken:
        fail.append(f"新设置有 {len(broken)} 段未能生成：{broken[0][1]}")
    if not cited:
        fail.append("改动未引用证据")
    if fail:
        verdict: Literal["pass", "thin", "fail"] = "fail"
    elif not written:
        verdict, fail = "thin", ["没有可用于重写的段落"]
    else:
        verdict, fail = "pass", [f"新设置已生成 {written} 段"]
    return GateDecision(verdict, tuple(fail), 0, 0, 0, 0, -LAMBDA * complexity)


@dataclass(frozen=True)
class RubricGateResult:
    """Combined L1 probe plan, quote-verified atomic rubric score, and composite utility U."""

    verdict: Literal["pass", "thin", "fail"]
    reasons: tuple[str, ...]
    probe_plan: L1ProbePlan
    verified_verdicts: tuple[RubricVerdict, ...]
    pass_rate: float
    violations: tuple[str, ...]
    utility: UtilityResult
    judge_calibrated: bool


def evaluate_l1_rubric_gate(
    *,
    items: Sequence[RubricItem],
    verdicts: Sequence[RubricVerdict],
    evaluated_text: str,
    cost_base: float | None,
    cost_cand: float | None,
    latency_base: float | None,
    latency_cand: float | None,
    failure_case_ids: Sequence[str],
    anchor_case_ids: Sequence[str],
    min_pass_rate: float = 0.6,
    min_utility: float = 0.0,
    enforce_probe_mix: bool = True,
) -> RubricGateResult:
    """Evaluate L1 probe mix, hardened rubric quote verification, and composite utility U.

    Always reports `anchors.JUDGE_CALIBRATED` honestly (never auto-flips it).
    """
    probe_plan = select_l1_probes(failure_case_ids, anchor_case_ids)
    verified, pass_rate, violations = verify_rubric_verdicts(items, verdicts, evaluated_text)
    utility = compute_composite_utility(
        pass_rate=pass_rate,
        cost_base=cost_base,
        cost_cand=cost_cand,
        latency_base=latency_base,
        latency_cand=latency_cand,
    )

    reasons: list[str] = []
    if enforce_probe_mix and not probe_plan.ready:
        reasons.append(probe_plan.reason)
        return RubricGateResult(
            verdict="thin",
            reasons=tuple(reasons),
            probe_plan=probe_plan,
            verified_verdicts=verified,
            pass_rate=pass_rate,
            violations=violations,
            utility=utility,
            judge_calibrated=anchors.JUDGE_CALIBRATED,
        )

    if pass_rate < min_pass_rate:
        reasons.append(
            f"原子量表通过率 {pass_rate:.2f} 低于阈值 {min_pass_rate:.2f}"
            + (f"（违例：{', '.join(violations[:3])}）" if violations else "")
        )
    if (
        utility.status == "comparable"
        and utility.utility is not None
        and utility.utility < min_utility
    ):
        reasons.append(
            f"综合效用 U={utility.utility:.2f} 低于阈值 {min_utility:.2f}"
            f"（费用惩罚 {utility.cost_penalty:.2f}，延迟惩罚 {utility.latency_penalty:.2f}）"
        )

    if reasons:
        verdict: Literal["pass", "thin", "fail"] = "fail"
    else:
        verdict = "pass"
        note = f"原子量表通过率 {pass_rate:.2f}"
        if utility.status == "comparable" and utility.utility is not None:
            note += f"，综合效用 U={utility.utility:.2f}"
        else:
            note += f"（效用状态：{utility.status}）"
        reasons.append(note)

    return RubricGateResult(
        verdict=verdict,
        reasons=tuple(reasons),
        probe_plan=probe_plan,
        verified_verdicts=verified,
        pass_rate=pass_rate,
        violations=violations,
        utility=utility,
        judge_calibrated=anchors.JUDGE_CALIBRATED,
    )
