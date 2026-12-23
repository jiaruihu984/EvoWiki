"""The page writer's model gateway (single writer, 6-role unified routing): the user's chosen
`page` role writer (no silent cross-vendor fallback, no legacy fast/good/visual tiers), the
per-page job meter, explicit `vision` role lookup for LOOK, and the forged-tool opener. Shared
by the writer (`deep.writer`) and the refine service (`wikiapp.refine_service`); touches no
wiki state."""

from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from datetime import datetime
from typing import TYPE_CHECKING, Any

from evowiki.agent.trace import NO_TRACE, TraceSink
from evowiki.contracts.harness_pack import HarnessPack, HarnessSource
from evowiki.deep.agent import ForgeHook, ForgeOpener, RefineInput
from evowiki.llm.budget import JobBudget, JobMeter, PageBudgetExceeded
from evowiki.llm.gateway import Gateway
from evowiki.llm.log import AttemptStore, CallStore, RequestLog
from evowiki.llm.models import GatewayConfig
from evowiki.llm.prices import PriceTable
from evowiki.llm.usage import Account, Area, ModelUnavailableError, UsageMeter
from evowiki.llm.usage_control import ModelPick, UsageControl, with_reasoning

if TYPE_CHECKING:
    from evowiki.forge.run import ForgeRuntime

GROUP = "page"
__all__ = ["GROUP", "DeepLLM", "JobBudget", "JobMeter", "PageBudgetExceeded", "forge_opener"]


class _NonPageRolePicks:
    """Exposes non-`page` role picks (`vision` LOOK, H9/H11 hooks in `background` / `assistant` /
    `planner` / `rsi`) to DeepLLM's gateway UsageControl.
    `page` routing is already resolved by DeepLLM (`_writer_config`), so `page` accounts keep the
    gateway's own configured `config`."""

    def __init__(self, inner: Any) -> None:
        self._inner = inner

    def model_pick(self, account: Account) -> ModelPick:
        if account.group == "page":
            return None, None
        fn = getattr(self._inner, "model_pick", None)
        return fn(account) if fn is not None else (None, None)


@dataclass(frozen=True)
class DeepLLM:
    """What a job's gateway is built from: the deep tier's config (generator writes, verifier
    reviews — another provider when one is configured), its providers, the shared call / attempt
    logs, the price table and the user meter; where the writer's traces and the full inputs of its
    JSON calls go."""

    config: GatewayConfig
    providers: Mapping[str, Any]
    log: CallStore
    prices: PriceTable
    meter: UsageMeter
    attempts: AttemptStore | None = None
    clock: Callable[[], datetime] | None = None
    # the user's prompt guidance (Prompt 设置) and harness values, read through the pack source; None = the
    # default wording
    harness: HarnessSource | None = None
    trace: TraceSink = NO_TRACE
    requests: RequestLog | None = None
    # a harness replay's own salt (`Gateway.salted`): its calls never reuse recorded ones; None = a
    # normal run
    salt: str | None = None
    # the user's `page` role pick (设置 · 模型): user id -> (model_id, reasoning_effort), and each
    # routable model's writer config and single concrete `GatewayConfig` map (`model_tiers`, used
    # for explicit `vision` LOOK and non-`page` H9/H11 hook areas).
    pick: Callable[[str], ModelPick] | None = None
    writers: Mapping[str, GatewayConfig] | None = None
    model_tiers: Mapping[str, GatewayConfig] | None = None
    # optional per-area defaults for non-`page` H9/H11 hooks (`vision` is always omitted)
    area_defaults: Mapping[Area, GatewayConfig] | None = None

    def _picked(self, user_id: str | None) -> ModelPick:
        if user_id is None or self.pick is None:
            return None, None
        return self.pick(user_id)

    def writer_config(self, user_id: str | None = None) -> GatewayConfig:
        """The writer for `user_id`: their model's writer, else `config`."""
        return self._writer_config(*self._picked(user_id))

    def _writer_config(self, m: str | None, effort: str | None) -> GatewayConfig:
        if m is None:
            if self.writers and self.config.generator.provider not in self.providers:
                raise ModelUnavailableError("所选模型已不可用，请重新选择模型")
            return with_reasoning(self.config, effort) if effort is not None else self.config
        if m not in (self.writers or {}):
            raise ModelUnavailableError("所选模型已不可用，请重新选择模型")
        config = self.writers[m]
        return with_reasoning(config, effort) if effort is not None else config

    def _routable_model_configs(self) -> dict[str, GatewayConfig]:
        """Single concrete `GatewayConfig` per routable model for non-`page` roles (`vision` LOOK
        and H9/H11 hooks in `background` / `assistant` / `planner` / `rsi`)."""
        out: dict[str, GatewayConfig] = {}
        for mid, cfg in (self.model_tiers or {}).items():
            if (isinstance(cfg, GatewayConfig)
                    and cfg.generator.provider in self.providers
                    and cfg.verifier.provider in self.providers):
                out[mid] = cfg
        for mid, cfg in (self.writers or {}).items():
            if (mid not in out
                    and cfg.generator.provider in self.providers
                    and cfg.verifier.provider in self.providers):
                out[mid] = cfg
        return out

    def _hook_area_defaults(self) -> dict[Area, GatewayConfig]:
        """Per-area defaults for non-`page` hooks; `page` always uses the resolved writer and
        `vision` never has an implicit default (must fail closed when unconfigured)."""
        return {area: cfg for area, cfg in (self.area_defaults or {}).items()
                if area not in ("page", "vision")}

    def _gateway(self, config: GatewayConfig, meter: JobMeter) -> Gateway:
        kw: dict[str, Any] = {"clock": self.clock} if self.clock is not None else {}
        usage = UsageControl(
            meter,
            self.prices,
            tiers=_NonPageRolePicks(self.meter),
            clock=self.clock,
            model_configs=self._routable_model_configs(),
            area_defaults=self._hook_area_defaults(),
        )
        gw = Gateway(config, self.log, mode="record", providers=self.providers,
                     attempts=self.attempts, record_max_attempts=1,
                     usage=usage, harness=self.harness,
                     requests=self.requests, **kw)
        return gw if self.salt is None else gw.salted(self.salt)

    def gateway(self, limit_usd: float | None) -> tuple[Gateway, JobMeter]:
        meter = JobMeter(self.meter, limit_usd)
        return self._gateway(self.config, meter), meter

    def with_harness(self, source: HarnessSource) -> "DeepLLM":
        """The same writers reading their packs from `source`: every gateway this builds (primary
        and fallback) gets it, as `Gateway.with_harness` would (shared logs, usage and providers)."""
        return replace(self, harness=source)

    def gateways(self, limit_usd: float | None, user_id: str | None = None, *,
                 budget: JobBudget | None = None) -> tuple[list[Gateway], JobMeter]:
        """The single page writer gateway for `user_id` (no silent cross-vendor fallback, R4-05),
        metered by one JobMeter."""
        meter = JobMeter(self.meter, limit_usd, budget=budget)
        return self._gateways(meter, *self._picked(user_id)), meter

    def _gateways(self, meter: JobMeter, m: str | None, effort: str | None) -> list[Gateway]:
        primary = self._writer_config(m, effort)
        return [self._gateway(primary, meter)]

    def roster(self, limit_usd: float | None, user_id: str | None = None, *,
               budget: JobBudget | None = None) -> tuple[dict[str, list[Gateway]], JobMeter]:
        """{"deep": [primary]} sharing one JobMeter (R4-01/R4-04/R4-05/R4-06: single 6-role page
        writer, no legacy fast/good/visual tiers or silent cross-vendor fallback)."""
        meter = JobMeter(self.meter, limit_usd, budget=budget)
        pick = self._picked(user_id)
        return {"deep": self._gateways(meter, *pick)}, meter

    @property
    def model(self) -> str:
        g = self.config.generator
        return f"{g.provider}:{g.model}"

    def model_for(self, user_id: str | None) -> str:
        """`model` for the user's own writer (their pick)."""
        g = self.writer_config(user_id).generator
        return f"{g.provider}:{g.model}"


class ForgeCandidateUnavailable(RuntimeError):
    """A harness replay's forged-tool candidate is not in the run the forge opened (its tool
    switch is off, the pin failed, or the candidate did not load): the replay must not run
    without it (`DeepService.replay_section` turns this into ReplayFailed("forge_unavailable"))."""


FORGE_UNAVAILABLE = "这次重放用不上这个新工具（工具开关关着，或者没能准备好），没有重放"


def forge_opener(runtime: "ForgeRuntime | None", inp: RefineInput,
                 on_cost: Callable[[float | None], None] | None = None, *,
                 candidate: str | None = None,
                 on_missing: Callable[[], None] | None = None) -> ForgeOpener | None:
    """The page writer's forged tools (plan): `refine` calls the
    opener once with its run id and pack; the forge pins the user's opted-in tools for the page
    (ranked by the page's title and goal). None without a runtime: no pin step, no forged tools.
    `on_cost`: what each request_tool build cost (the job meter's `charge`, so the page's
    `cost_usd` includes it). `candidate`: a harness replay's forged-tool candidate (run-scoped
    overlay, never the registry); None passes nothing. With a candidate the opened run must reach
    it, else `on_missing()` and ForgeCandidateUnavailable (before the writer's first call: the
    refine fails)."""
    if runtime is None:
        return None
    extra = {} if candidate is None else {"candidate": candidate}

    def open_(run_id: str, pack: HarnessPack) -> ForgeHook | None:
        run = runtime.for_run(user_id=inp.user_id, agent="deep", run_id=run_id, group=GROUP,
                              pack=pack, query=f"{inp.title} {inp.goal}",
                              on_cost=on_cost, **extra)
        if candidate is not None and (run is None or not any(
                t.candidate_id == candidate for t in run.reachable.values())):
            if on_missing is not None:
                on_missing()
            raise ForgeCandidateUnavailable(f"forged-tool candidate {candidate} not in this run")
        return run.tools if run is not None else None
    return open_
