"""The harness judge: routed by the writer's provider family, blind,
both orders, with a quote check.

Routing (`judge_for`): cross-family blindness is enforced whenever multiple vendors are configured.
If the user's explicit RSI role model (`JudgeConfigs.own`) comes from a different provider family
than the writer, it is preferred first (preserving its real provider and `reasoning_effort`);
otherwise the first configured real-provider candidate of another family is selected. If none of
another family is available, `JudgeUnavailable` is raised with a plain Chinese reason and the
round skips.
A same-family judge is allowed only when the app runs on a single configured vendor (single-provider downgrade, `JudgeConfigs.same_vendor`): then the judge is
the user's RSI role model (`own`) when set, or else that single configured vendor's default model
— never an unconfigured vendor.

Comparison (`compare`): the judge sees the learner's signals and the two texts as 「甲」/「乙」,
twice: (a, b) and (b, a). Each call names the better text (or "same") and copies one sentence of
it. A side wins only when both orders name it; a flip, or "same" in either order, is a tie. An
order whose quote is not in the text it names, or is also in the other text (a shared sentence is
no proof), counts as "same", so the comparison is a tie (both compared after collapsing runs of
whitespace and stripping; an empty quote never matches). Then the length rule (as in
`evaluation.page`): when the candidate `a` won and is longer than LENGTH_RATIO × the reference
`b` (characters, stripped), it is a tie unless the learner asked for more (`asked_for_more`). A
longer reference that wins stays a reference win.
Content only: the judge never sees a replay's 【模拟】 lines (`content_of`), and two replays that did
different things (`ReplayResult.actions`, compared by tool name) are not its to decide: what it says is kept, the comparison
is a tie with `actions_differ`, and whether the task got done is code's (`gate.layers`). It picked the
answer that wrote a quiz in the chat over one that called open_review, the very thing the learner
complained about (fault injection).
A judge reply that does not parse raises (the gateway's LLMParseError / ProviderOutputError): an
error, never a silent tie. The caller decides what an error means for its round."""

import hashlib
import os
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Literal

from pydantic import BaseModel

from evowiki.deep.llm import DeepLLM
from evowiki.harness.anchors import LENGTH_RATIO
from evowiki.harness.judge_prompt import (
    ASSISTANT_SYSTEM,
    JUDGE_PURPOSE,
    JUDGE_VERSION,
    PLANNER_SYSTEM,
    PROMPT_VERSION_ASSISTANT,
    PROMPT_VERSION_PLANNER,
    SYSTEM,
    assistant_judge_prompt,
    judge_prompt,
    planner_judge_prompt,
)
from evowiki.harness.replay import Case, ReplayResult
from evowiki.llm.catalog import PROVIDERS, ModelSpec, configured, reasoning_levels
from evowiki.llm.gateway import Gateway, Provider
from evowiki.llm.models import GatewayConfig, LLMCall, LLMRequest, ModelRef
from evowiki.llm.prices import canonical_model_key
from evowiki.llm.providers.base import ProviderTimeoutError
from evowiki.llm.usage import Account
from evowiki.llm.usage_control import UsageControl
from evowiki.runtime.llm import runtime_providers
from evowiki.teach.contracts import Signal
from evowiki.teach.localize import asked_for_more as _asked_for_more
from evowiki.teach.localize import quotes

Winner = Literal["a", "b", "tie"]
_Side = Literal["a", "b", "same"]
Kind = Literal["page", "assistant", "planner"]

FLIP_NOTE = "两次判断相反，计为持平"
QUOTE_NOTE = "引用的句子不在所选段落中，或另一段落中也有，计为持平"
LONGER_NOTE = "篇幅更长但未必更好，计为持平"
ACTIONS_NOTE = "两份执行的动作不同（{a} / {b}），任务是否完成由真实回归判定，裁判仅比较内容，计为持平"
_SIMULATED_LINE = re.compile(r"^【模拟(?:动作)?】.*(?:\n|$)", re.MULTILINE)


def content_of(text: str) -> str:
    """What the judge reads of a replay: its text without the lines saying a tool was called."""
    return _SIMULATED_LINE.sub("", text).strip()


def case_inputs(case: Case, signals: Sequence[Signal]) -> tuple[str, bool, Kind]:
    """What `compare` is told for `case`: (signals_text, asked_for_more, kind), from the case's own
    signals among `signals`. A deep case: the page prompt, its signals' quotes
    (`localize.quotes`) and whether they ask for more. An assistant case (harness 3b follow-up 3):
    the assistant prompt and the rejection texts, one per line; a rejection never asks for more
    (the length rule holds)."""
    sigs = [s for s in signals if s.signal_id in case.signal_ids]
    if case.kind == "assistant":
        return "\n".join(s.text.strip() for s in sigs if s.text.strip()), False, "assistant"
    if case.kind == "planner":
        return "\n".join(s.text.strip() for s in sigs if s.text.strip()), False, "planner"
    qs = quotes(sigs, len(sigs)) if sigs else ()
    return "\n".join(qs), _asked_for_more(qs), "page"


class JudgeUnavailable(RuntimeError):
    """No compliant judge for this writer: the round skips with `reason` (plain Chinese)."""

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


def family(provider: str) -> str:
    """The canonical provider family (normalizes legacy hyphenated provider aliases when reading
    historical trace records)."""
    canon, _ = canonical_model_key(provider, "")
    return canon.partition("-")[0]


@dataclass(frozen=True)
class JudgeConfigs:
    """Configured real-provider judge candidates (vendor-agnostic)."""

    candidates: tuple[ModelRef, ...] = ()
    same_vendor: bool = False       # the app runs on one vendor: `own` judges its writer
    own: ModelRef | None = None     # explicit RSI role model (set per round / caller)
    others: tuple[ModelRef, ...] = ()   # compatibility alias for legacy callers passing `others=`

    @property
    def all_candidates(self) -> tuple[ModelRef, ...]:
        return (*self.candidates, *self.others)


def _configured_ref(name: str, env: Mapping[str, str]) -> ModelRef | None:
    """Build a real-provider ModelRef for `name` from `PROVIDERS` and `env`, or None."""
    spec = PROVIDERS[name]
    if not configured(name, env):
        return None
    model = (env.get(spec.model_env) or spec.default_model).strip()
    if not model:
        return None
    level = ModelSpec(name, model, reasoning_levels(name, model)).default_reasoning
    return ModelRef(provider=name, model=model, reasoning_effort=level)


def judge_configs(env: Mapping[str, str] = os.environ) -> JudgeConfigs:
    """Configured real-provider judge candidates from `PROVIDERS` and `env`.

    Each configured provider uses its real provider name, configured/default model, and
    catalog default reasoning effort (never virtual aliases or legacy fast tiers).
    """
    refs: list[ModelRef] = []
    for name in PROVIDERS:
        ref = _configured_ref(name, env)
        if ref is not None:
            refs.append(ref)
    return JudgeConfigs(candidates=tuple(refs), same_vendor=len(refs) == 1)


def judge_providers(env: Mapping[str, str] = os.environ) -> dict[str, Provider]:
    """Configured real providers for the judge gateway (`runtime_providers`)."""
    return runtime_providers(env)


def judge_for(writer_provider: str, configs: JudgeConfigs) -> ModelRef:
    """Resolve the judge model for texts written by `writer_provider` (module doc)."""
    fam = family(writer_provider)
    configured_refs = configs.all_candidates
    if not configs.same_vendor and configs.own is not None and family(configs.own.provider) != fam:
        return configs.own
    for ref in configured_refs:
        if family(ref.provider) != fam:
            return ref
    if configs.same_vendor:
        if configs.own is not None and family(configs.own.provider) == fam:
            return configs.own
        for ref in configured_refs:
            if family(ref.provider) == fam:
                return ref
    raise JudgeUnavailable(
        f"没有与写作模型提供商（{fam}）不同的可用评审模型：请在设置中再配置一个提供商的 API key，"
        "或为 RSI 角色选择其他提供商的模型，本轮跳过"
    )


def judge_gateway(llm: DeepLLM, judge: ModelRef, *, providers: Mapping[str, Provider],
                  record_max_attempts: int = 1) -> Gateway:
    """A gateway whose every role is `judge`, over `providers` (`judge_providers()`) and the deep
    tier's logs, prices and user meter (like `DeepLLM`'s own gateways). Its usage control has no
    tiers, so an account never routes the call to another model. The judge's provider missing →
    JudgeUnavailable. The improver's own model is built the same way (`round._Round.improver_gw`),
    with the gateway's usual retries."""
    if judge.provider not in providers:
        raise JudgeUnavailable(f"评审模型 {judge.provider} 未配置或对应 SDK 不可用，本轮跳过")
    kw = {"clock": llm.clock} if llm.clock is not None else {}
    return Gateway(GatewayConfig(generator=judge, verifier=judge, allow_single_provider=True),
                   llm.log, mode="record", providers=providers, attempts=llm.attempts,
                   record_max_attempts=record_max_attempts, usage=UsageControl(llm.meter, llm.prices, clock=llm.clock),
                   requests=llm.requests, **kw)


class JudgeOut(BaseModel):
    better: Literal["甲", "乙", "same"]
    quote: str = ""
    reason: str = ""


@dataclass(frozen=True)
class Comparison:
    """One blind both-order comparison. `a_id` / `b_id`: the replay run ids of the texts.
    `quote`: the sentence the judge copied from the winner (empty on most ties). `flipped`: the two
    orders named opposite texts. `call_ids`: the judge's llm_call ids, (a first, b first).
    `sides`: what it named in each order before any rule ("a" / "b" / "same"), which a canary
    reads: on identical or reordered texts the quote rule alone ties everything."""

    cmp_id: str
    case_id: str
    a_id: str
    b_id: str
    winner: Winner
    reason: str
    quote: str
    flipped: bool
    call_ids: tuple[str, str]
    sides: tuple[_Side, _Side] = ("same", "same")
    actions_differ: bool = False


def _norm(s: str) -> str:
    return " ".join(s.split())


def _quoted(quote: str, text: str, other: str) -> bool:
    """`quote` is in `text` and not in `other` (both normalised; empty never matches)."""
    q = _norm(quote)
    return bool(q) and q in _norm(text) and q not in _norm(other)


_FIRST: dict[str, _Side] = {"甲": "a", "乙": "b"}     # the (a, b) order
_SECOND: dict[str, _Side] = {"甲": "b", "乙": "a"}    # the (b, a) order


def _ask(case: Case, first: str, second: str, order: str, signals_text: str, gw: Gateway,
         account: Account, kind: Kind = "page") -> tuple[JudgeOut, LLMCall]:
    if kind == "assistant":
        version, system = PROMPT_VERSION_ASSISTANT, ASSISTANT_SYSTEM
        prompt = assistant_judge_prompt(first, second, signals=signals_text)
    elif kind == "planner":
        version, system = PROMPT_VERSION_PLANNER, PLANNER_SYSTEM
        prompt = planner_judge_prompt(first, second, signals=signals_text)
    else:
        version, system = JUDGE_VERSION, SYSTEM
        prompt = judge_prompt(first, second, signals=signals_text, anchor=case.anchor)
    req = LLMRequest(purpose=JUDGE_PURPOSE, prompt_version=version,
                     subject=f"{case.user_id}/{case.case_id}/{order}", system=system, prompt=prompt)
    try:
        return gw.call("verifier", req, JudgeOut, account=account)
    except ProviderTimeoutError:      # one call in a round's hundred must not void the round's spend
        return gw.call("verifier", req, JudgeOut, account=account)


def compare(case: Case, a: ReplayResult, b: ReplayResult, *, signals_text: str,
            asked_for_more: bool, gw: Gateway, account: Account,
            kind: Kind = "page", same_vendor: bool = False) -> Comparison:
    """Judge `a` against `b` on `case` (module doc). Callers pass the candidate (or composed) text
    as `a` and the current pack's reference as `b`: a loss for the candidate is winner "b".

    `gw`: a gateway whose verifier is the judge for the texts' writer (`judge_gateway(llm,
    judge_for(...))`); `account`: whose usage the two calls are charged to. Both texts must be of
    `case` and have the same `writer_provider` (one judge has to be compliant for both), else
    ValueError. A judge from the writer's family raises JudgeUnavailable, before any call when the
    gateway's verifier shows it, otherwise once the first call reports its provider (before the
    second call). The same request served again from the call log (same texts, case and order)
    gives the same verdict and the same `cmp_id`: callers dedupe comparisons by `cmp_id`, and
    re-judging an identical pair never draws a new judge sample.

    `same_vendor`: the judge is the user's own RSI model on a one-vendor app (`JudgeConfigs.own`):
    the writer's family is allowed.

    `kind`: "page" (default) judges two versions of a page section with the page prompt;
    "assistant" judges two assistant answers with the assistant prompt. Everything else (both
    orders, flip = tie, the quote check, the length rule) is the same for both."""
    if a.case_id != case.case_id or b.case_id != case.case_id:
        raise ValueError(f"texts of case {a.case_id!r} / {b.case_id!r}, "
                         f"compared on case {case.case_id!r}")
    if a.writer_provider != b.writer_provider:
        raise ValueError(f"texts of different writers ({a.writer_provider} / {b.writer_provider}) "
                         "cannot share one judge")
    writer = "" if same_vendor else family(a.writer_provider)
    if family(gw.config.verifier.provider) == writer:
        raise JudgeUnavailable("评审模型与写作模型来自同一提供商，本轮跳过")
    ta, tb = content_of(a.text), content_of(b.text)
    j1, c1 = _ask(case, ta, tb, "ab", signals_text, gw, account, kind)
    if family(c1.provider) == writer:
        raise JudgeUnavailable("评审模型与写作模型来自同一提供商，本轮跳过")
    j2, c2 = _ask(case, tb, ta, "ba", signals_text, gw, account, kind)
    if family(c2.provider) == writer:
        raise JudgeUnavailable("评审模型与写作模型来自同一提供商，本轮跳过")
    s1, s2 = _FIRST.get(j1.better, "same"), _SECOND.get(j2.better, "same")
    text = {"a": ta, "b": tb}
    other = {"a": tb, "b": ta}
    unquoted = any(s != "same" and not _quoted(j.quote, text[s], other[s])
                   for s, j in ((s1, j1), (s2, j2)))
    flipped = {s1, s2} == {"a", "b"}
    winner: Winner = "tie"
    if s1 == s2 and s1 != "same" and not unquoted:
        winner = s1
    notes = []
    if flipped:
        notes.append(FLIP_NOTE)
    if unquoted:
        notes.append(QUOTE_NOTE)
    if (winner == "a" and not asked_for_more
            and len(ta) > LENGTH_RATIO * len(tb)):
        winner = "tie"
        notes.append(LONGER_NOTE)
    names_a, names_b = {n for n, _ in a.actions}, {n for n, _ in b.actions}
    differ = names_a != names_b
    if differ:
        winner = "tie"
        notes.append(ACTIONS_NOTE.format(a="、".join(sorted(names_a)) or "无动作",
                                         b="、".join(sorted(names_b)) or "无动作"))
    quote = j1.quote.strip() if winner != "tie" else ""      # a win: both orders quoted it
    reason = "；".join(notes + [f"甲乙顺序：{j1.reason[:200]}", f"乙甲顺序：{j2.reason[:200]}"])
    key = f"{case.case_id}\n{a.run_id}\n{b.run_id}\n{c1.id}\n{c2.id}"
    return Comparison(cmp_id="cmp:" + hashlib.sha256(key.encode("utf-8")).hexdigest()[:20],
                      case_id=case.case_id, a_id=a.run_id, b_id=b.run_id, winner=winner,
                      reason=reason, quote=quote, flipped=flipped, call_ids=(c1.id, c2.id),
                      sides=(s1, s2), actions_differ=differ)
