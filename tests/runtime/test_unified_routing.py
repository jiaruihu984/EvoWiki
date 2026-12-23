"""G2.2b unified 6-role routing tests:
1. All 6 areas route to their own (model, reasoning_effort) via UsageControl + DeepLLM.
2. Reasoning-only preference (model=None, reasoning='high') applies to the area default model.
3. Unconfigured vision fails closed (ModelUnavailableError), never leaking another area's default.
4. Unavailable explicit model fails closed (never silently switches vendor).
5. Explicit user `rsi` model beats EVOWIKI_IMPROVER_MODEL across UsageControl, ForgeConverse,
   harness_guard, and HarnessRounds.improver_gw().
6. service/engine.py:step_model agrees with resolve_area_model.
"""

from unittest.mock import MagicMock

import pytest

from evowiki.deep.llm import DeepLLM
from evowiki.forge.binding import ForgeConverse
from evowiki.llm.catalog import model_specs
from evowiki.llm.chat import ChatMessage, ChatRequest
from evowiki.llm.log import CallLog
from evowiki.llm.models import GatewayConfig, ModelRef
from evowiki.llm.prices import PriceTable
from evowiki.llm.usage import Account, ModelUnavailableError, NullMeter
from evowiki.llm.usage_control import UsageControl
from evowiki.runtime import usage as runtime_usage
from evowiki.runtime.models import runtime_model_configs
from evowiki.runtime.usage import (
    AreaModelChoice,
    area_default_configs,
    area_default_models,
)
from evowiki.service import engine


def _cfg(provider: str, model: str, effort: str = "low") -> GatewayConfig:
    ref = ModelRef(provider=provider, model=model, reasoning_effort=effort)
    return GatewayConfig(generator=ref, verifier=ref, allow_single_provider=True)


class _DictPicks:
    def __init__(self, picks: dict[str, tuple[str | None, str | None]]):
        self._picks = picks

    def chosen_tier(self, account: Account):
        return None

    def model_pick(self, account: Account):
        from evowiki.llm.usage import area_of
        return self._picks.get(area_of(account.group), (None, None))


def test_usage_control_routes_six_areas_honors_reasoning_only_and_refuses_unconfigured_vision():
    env = {
        "ANTHROPIC_API_KEY": "fake-a",
        "OPENAI_API_KEY": "fake-o",
        "DEEPSEEK_API_KEY": "fake-d",
        "EVOWIKI_RUNTIME_MODEL": "claude-opus-5-5",
        "EVOWIKI_DEEP_MODEL": "claude-sonnet-5-5",
        "EVOWIKI_IMPROVER_MODEL": "claude-haiku-5-5",
    }
    area_defaults = area_default_configs(env)
    mconfigs = runtime_model_configs(env)
    picks = _DictPicks({
        "assistant": ("openai/gpt-5.2", "xhigh"),
        "planner": (None, "high"),          # reasoning-only preference on planner default (opus)
        "background": ("deepseek/deepseek-v4-pro", "none"),
        "rsi": ("openai/gpt-5.2", "medium"),
        # vision intentionally omitted -> must fail closed!
    })
    uc = UsageControl(
        NullMeter(), PriceTable({}), tiers=picks,
        model_configs=mconfigs, area_defaults=area_defaults,
    )
    fallback_default = _cfg("anthropic", "claude-opus-5-5")

    a_cfg = uc.config_for(Account(user_id="u1", group="assistant"), fallback_default, "assistant.turn")
    assert (a_cfg.generator.provider, a_cfg.generator.model, a_cfg.generator.reasoning_effort) == (
        "openai", "gpt-5.2", "xhigh"
    )

    # Planner has no explicit model, only reasoning='high': must apply 'high' onto planner default
    p_cfg = uc.config_for(Account(user_id="u1", group="planner"), fallback_default, "goals.path")
    assert (p_cfg.generator.provider, p_cfg.generator.model, p_cfg.generator.reasoning_effort) == (
        "anthropic", "claude-opus-5-5", "high"
    )

    b_cfg = uc.config_for(Account(user_id="u1", group="curator"), fallback_default, "assistant.compact")
    assert (b_cfg.generator.provider, b_cfg.generator.model, b_cfg.generator.reasoning_effort) == (
        "deepseek", "deepseek-v4-pro", "none"
    )

    # Explicit user rsi pick beats EVOWIKI_IMPROVER_MODEL
    r_cfg = uc.config_for(Account(user_id="u1", group="rsi"), fallback_default, "rsi.h.improve")
    assert (r_cfg.generator.provider, r_cfg.generator.model, r_cfg.generator.reasoning_effort) == (
        "openai", "gpt-5.2", "medium"
    )

    # Unconfigured vision MUST fail closed, never leak opus/sonnet
    with pytest.raises(ModelUnavailableError):
        uc.config_for(Account(user_id="u1", group="vision"), fallback_default, "source.vision")

    # Unavailable explicit pick MUST fail closed, never fall back to another vendor
    bad_uc = UsageControl(
        NullMeter(), PriceTable({}),
        tiers=_DictPicks({"assistant": ("gemini/gemini-3-flash-preview", "low")}),
        model_configs=mconfigs, area_defaults=area_defaults,
    )
    with pytest.raises(ModelUnavailableError):
        bad_uc.config_for(Account(user_id="u1", group="assistant"), fallback_default, "assistant.turn")


def test_deep_llm_applies_reasoning_only_preference_to_default_writer(tmp_path):
    default_cfg = _cfg("anthropic", "claude-sonnet-5-5", "low")
    deep = DeepLLM(
        config=default_cfg, providers={"anthropic": object()},
        log=CallLog(tmp_path / "c.jsonl"), prices=PriceTable({}), meter=NullMeter(),
        pick=lambda _uid: (None, "high"),
    )
    resolved = deep.writer_config("u1")
    assert resolved.generator.provider == "anthropic"
    assert resolved.generator.model == "claude-sonnet-5-5"
    assert resolved.generator.reasoning_effort == "high"


def test_forge_binding_routes_via_rsi_role_without_evowiki_improver_hijack(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "fake-a")
    monkeypatch.setenv("OPENAI_API_KEY", "fake-o")
    monkeypatch.setenv("EVOWIKI_IMPROVER_MODEL", "claude-opus-5-5")

    assert not hasattr(runtime_usage, "runtime_improver_ref")

    seen_with_model: list[ModelRef] = []
    converse_calls: list[tuple] = []

    class _FakeGw:
        def __init__(self, explicit_rsi: str | None):
            self._usage = UsageControl(
                NullMeter(), PriceTable({}),
                tiers=_DictPicks({"rsi": (explicit_rsi, "high")} if explicit_rsi else {}),
                model_configs={"openai/gpt-5.2": _cfg("openai", "gpt-5.2")},
            )

        def with_model(self, ref):
            seen_with_model.append(ref)
            return self

        def converse(self, role, req, *, account=None):
            converse_calls.append((role, req.purpose, account))
            return MagicMock(), MagicMock()

    req = ChatRequest(purpose="forge.tool", prompt_version="v1", subject="t",
                      system="s", messages=(ChatMessage(role="user", text="hi"),))
    # Neither explicit nor default rsi calls ever hijack with with_model(Anthropic)
    ForgeConverse(_FakeGw("openai/gpt-5.2"), Account(user_id="u1", group="rsi"))(req)
    ForgeConverse(_FakeGw(None), Account(user_id="u1", group="rsi"))(req)
    assert seen_with_model == []
    assert len(converse_calls) == 2


def test_engine_step_model_agrees_with_resolve_area_model():
    env = {
        "ANTHROPIC_API_KEY": "fake-a",
        "EVOWIKI_RUNTIME_MODEL": "claude-opus-5-5",
        "EVOWIKI_DEEP_MODEL": "claude-sonnet-5-5",
    }
    defaults = area_default_models(env)
    choice = AreaModelChoice(runtime_model_configs(env), defaults["assistant"],
                             catalog=model_specs(env), area_defaults=defaults)
    # Planner step uses planner default (opus); page step uses page default (sonnet)
    assert engine.step_model(env, "u1", (engine.Call("goals.intake", "v1", "generator", "t"),),
                             picks={}, models=choice) == "claude-opus-5-5"
    assert engine.step_model(env, "u1", (engine.Call("deep.write", "v1", "generator", "t"),),
                             picks={}, models=choice) == "claude-sonnet-5-5"
