"""What Gateway needs to meter a call: the meter, the price table, and
unified 6-role area routing. Pure: no database, no provider SDK."""

from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Protocol, get_args

from evowiki.llm.models import GatewayConfig
from evowiki.llm.offpeak import off_peak_through
from evowiki.llm.prices import PriceTable
from evowiki.llm.usage import (
    Account,
    Area,
    ModelUnavailableError,
    PurposeGroup,
    Usage,
    UsageMeter,
    area_of,
)

ModelPick = tuple[str | None, str | None]  # model and reasoning from one settings row
GROUPS: tuple[PurposeGroup, ...] = get_args(PurposeGroup)


def check_prices(configs: Iterable[GatewayConfig], prices: PriceTable) -> None:
    """Startup guard: every model any role can route to (generator and
    verifier of each config) must have a price, or spending limits could not hold for it.
    Raises ValueError naming each missing provider:model, sorted, deduplicated."""
    missing = sorted({f"{ref.provider}:{ref.model}"
                      for config in configs for ref in (config.generator, config.verifier)
                      if prices.price(ref.provider, ref.model) is None})
    if missing:
        raise ValueError(f"no price for {', '.join(missing)} in the price table; add them to the "
                         "price file (spending limits cannot hold for unpriced models)")


class UnsupportedReasoning(ValueError):
    """The selected model cannot use the saved reasoning level."""


def with_reasoning(config: GatewayConfig, effort: str) -> GatewayConfig:
    from evowiki.llm.catalog import reasoning_levels

    refs = {}
    for role in ("generator", "verifier"):
        ref = config.ref(role)
        if effort not in reasoning_levels(ref.provider, ref.model):
            raise UnsupportedReasoning("所选模型不支持这个思考强度，请重新选择")
        refs[role] = ref.model_copy(update={"reasoning_effort": effort})
    return config.model_copy(update=refs)


class ModelSource(Protocol):
    def model_pick(self, account: Account) -> ModelPick:
        """The user's model and reasoning for the account's area."""
        ...


def has_explicit_pick(gateway: object, account: Account) -> bool:
    """True when `gateway`'s UsageControl sees an explicit user model pick for `account`'s area."""
    usage = getattr(gateway, "_usage", None)
    tiers = getattr(usage, "tiers", None)
    read = getattr(tiers, "model_pick", None)
    if read is None:
        return False
    model, _ = read(account)
    return bool(model)


@dataclass(frozen=True)
class UsageControl:
    """Unified 6-role usage metering and model routing.
    clock: when a provider call is sent and answered, for models with an off-peak rate; None =
    every call at the peak rate (an upper bound).
    model_configs: model id -> its concrete `GatewayConfig`. Every account whose user picked a
    model listed here routes to that model's config; a missing explicit pick fails closed.
    `tiers`: a `ModelSource` queried via `model_pick(account)`.
    area_defaults: per-Area default `GatewayConfig` when the user has not explicitly picked a model
    for that area (omitting 'vision' causes unconfigured vision calls to fail closed)."""

    meter: UsageMeter
    prices: PriceTable
    tiers: ModelSource | None = None
    clock: Callable[[], datetime] | None = None
    model_configs: Mapping[str, GatewayConfig] | None = None
    default_model: str | None = None
    area_defaults: Mapping[Area, GatewayConfig] | None = None

    def config_for(self, account: Account, default: GatewayConfig,
                   purpose: str | None = None) -> GatewayConfig:
        del purpose
        picked, effort = self.model_pick(account)
        if picked is not None:
            assert self.model_configs is not None
            config = self.model_configs[picked]
            return with_reasoning(config, effort) if effort is not None else config
        area = area_of(account.group)
        if self.area_defaults is not None:
            if area == "vision" and "vision" not in self.area_defaults:
                raise ModelUnavailableError("未配置图片查看模型")
            if area in self.area_defaults:
                base = self.area_defaults[area]
                if self.model_configs is not None:
                    from evowiki.llm.prices import canonical_model_key

                    prov, mod = canonical_model_key(base.generator.provider, base.generator.model)
                    if f"{prov}/{mod}" not in self.model_configs:
                        raise ModelUnavailableError("默认模型未配置完整，请选择可用模型")
                return with_reasoning(base, effort) if effort is not None else base
        return with_reasoning(default, effort) if effort is not None else default

    def model_pick(self, account: Account) -> ModelPick:
        """Resolve the chosen model against the available configs, keeping its reasoning level."""
        if self.model_configs is None:
            return None, None
        read = getattr(self.tiers, "model_pick", None)
        model, effort = read(account) if read is not None else (None, None)
        if model is not None:
            if model not in self.model_configs:
                raise ModelUnavailableError("所选模型已不可用，请重新选择模型")
            return model, effort
        if self.area_defaults is not None:
            return None, effort
        if self.default_model is not None and self.default_model not in self.model_configs:
            raise ModelUnavailableError("默认模型未配置完整，请选择可用模型")
        return self.default_model, effort

    def usage_of(self, provider: str, model: str, model_version: str | None,
                 input_tokens: int | None, output_tokens: int | None,
                 cache_read_tokens: int | None = 0,
                 cache_write_tokens: int | None = 0,
                 cache_write_1h_tokens: int | None = 0, *,
                 reported_cost: float | None = None,
                 started_at: datetime | None = None,
                 ended_at: datetime | None = None) -> Usage:
        """Price by the model that actually served (model_version), else the configured model.
        If token pricing is unavailable, keep the cost supplied by the provider adapter.
        Missing costs stay unknown. Unreported token counts are recorded as 0.
        cache_write_1h_tokens: the part of the writes made with the 1-hour TTL (priced higher);
        Usage.cache_write_tokens stays the total. started_at / ended_at: when the call was sent
        and answered; the off-peak rate applies only when both are given and the whole call is
        in the off-peak window."""
        read, write = cache_read_tokens or 0, cache_write_tokens or 0
        long = cache_write_1h_tokens or 0
        off = (started_at is not None and ended_at is not None
               and off_peak_through(started_at, max(started_at, ended_at)))
        cost = None
        if input_tokens is not None and output_tokens is not None:
            if model_version:
                cost = self.prices.cost(provider, model_version, input_tokens, output_tokens,
                                        read, write, long, off_peak=off)
            if cost is None:
                cost = self.prices.cost(provider, model, input_tokens, output_tokens,
                                        read, write, long, off_peak=off)
        return Usage(provider=provider, model=model, input_tokens=input_tokens or 0,
                     output_tokens=output_tokens or 0, cache_read_tokens=read,
                     cache_write_tokens=write, cost_usd=reported_cost if cost is None else cost)

    def now(self) -> datetime | None:
        return None if self.clock is None else self.clock()
