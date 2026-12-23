"""Unified 6-role default model resolution for runtime gateways.

Every role (`assistant`, `planner`, `page`, `vision`, `background`, `rsi`) resolves to a real
provider `GatewayConfig` with explicit `reasoning_effort`. No vendor hardcoding, no silent
cross-vendor fallback, and no `EVOWIKI_IMPROVER_MODEL` Anthropic hijack."""

import os
from collections.abc import Mapping
from dataclasses import dataclass, field

from evowiki.llm.catalog import ModelSpec, reasoning_levels
from evowiki.llm.models import GatewayConfig, ModelRef
from evowiki.llm.usage import Area
from evowiki.runtime.llm import runtime_gateway_config
from evowiki.runtime.models import ModelChoice, default_model


def _concrete_config(ref: ModelRef, *, reasoning: str | None = None) -> GatewayConfig:
    spec = ModelSpec(ref.provider, ref.model, reasoning_levels(ref.provider, ref.model))
    chosen = reasoning if (reasoning and reasoning in spec.levels) else spec.default_reasoning
    selected = ref.model_copy(update={"reasoning_effort": chosen})
    return GatewayConfig(generator=selected, verifier=selected, allow_single_provider=True)


def runtime_deep_config(env: Mapping[str, str] = os.environ) -> GatewayConfig:
    """Default `page` role config on the resolved real provider (vendor-agnostic)."""
    resolved = runtime_gateway_config(env).generator
    model = env.get("EVOWIKI_DEEP_MODEL", "").strip() or resolved.model
    effort = env.get("EVOWIKI_DEEP_EFFORT", "").strip() or None
    return _concrete_config(
        ModelRef(provider=resolved.provider, model=model),
        reasoning=effort,
    )


def area_default_configs(env: Mapping[str, str] = os.environ) -> dict[Area, GatewayConfig]:
    """Shared per-area default resolution: the concrete real-provider GatewayConfig each area uses
    when the user has not explicitly picked a model for that area (`vision` has no default)."""
    base_ref = runtime_gateway_config(env).generator
    runtime_cfg = _concrete_config(base_ref)
    deep_cfg = runtime_deep_config(env)
    return {
        "assistant": runtime_cfg,
        "planner": runtime_cfg,
        "page": deep_cfg,
        "background": runtime_cfg,
        "rsi": runtime_cfg,
    }


def area_default_models(env: Mapping[str, str] = os.environ) -> dict[Area, str]:
    """Canonical default model id (`provider/model`) for each area."""
    return {area: default_model(cfg) for area, cfg in area_default_configs(env).items()}


@dataclass(frozen=True)
class AreaModelChoice(ModelChoice):
    """ModelChoice carrying per-area concrete defaults so page/assistant/rsi display and
    reasoning-only updates always match the actual backend config for that area."""

    area_defaults: Mapping[Area, str] = field(default_factory=dict)

    def default_for(self, area: Area) -> str | None:
        if area == "vision":
            return None
        return self.area_defaults.get(area, self.default)

def resolve_area_model(choice: ModelChoice | None, area: Area, picked: str | None) -> str | None:
    """Resolve the effective model id for `area`: explicit user pick wins; `vision` has no
    implicit default (None means not configured); otherwise the area's concrete default."""
    if choice is None:
        return picked
    if picked:
        return picked
    if area == "vision":
        return None
    default_for = getattr(choice, "default_for", None)
    return default_for(area) if default_for is not None else choice.current(picked)
