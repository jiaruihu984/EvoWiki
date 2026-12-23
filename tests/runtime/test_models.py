"""Concrete catalog capabilities and availability; no SDK or network calls."""

import pytest

from evowiki.llm.catalog import PROVIDERS, model_specs, reasoning_levels, supports_images
from evowiki.llm.usage_control import UnsupportedReasoning
from evowiki.runtime.llm import runtime_gateway_config
from evowiki.runtime.models import (
    BAD_KEY,
    NO_ACCESS,
    NO_BALANCE,
    NO_KEY,
    ModelChoice,
    default_model,
    model_states,
    refusal_reason,
    runtime_model_configs,
    runtime_writer_configs,
)

BOTH = {"ANTHROPIC_API_KEY": "fake-a", "DEEPSEEK_API_KEY": "fake-d"}


def rejected(msg):
    return {"error_type": "ProviderRejectedError", "error_message": msg}


def test_catalog_separates_provider_and_concrete_models_from_usage_tiers():
    specs = model_specs(BOTH)
    configs = runtime_model_configs(BOTH)
    assert set(configs) == {s.id for s in specs if s.provider in {"anthropic", "deepseek"}}
    assert len([s for s in specs if s.provider == "anthropic"]) >= 2
    assert len([s for s in specs if s.provider == "deepseek"]) >= 2
    for spec in specs:
        if spec.id not in configs:
            continue
        config = configs[spec.id]
        assert config.generator.provider == spec.provider
        assert config.generator.model == spec.model
        assert config.generator.reasoning_effort == spec.default_reasoning
        assert config.verifier == config.generator
    assert runtime_model_configs({}) == {}


def test_every_vendor_and_configured_custom_models_are_visible():
    env = {s.key_env: "fake" for s in PROVIDERS.values()}
    env.update(EVOWIKI_COMPATIBLE_BASE_URL="https://example.invalid/v1",
               EVOWIKI_COMPATIBLE_MODEL="org/custom", EVOWIKI_COMPATIBLE_MODELS="other, org/custom",
               EVOWIKI_OPENAI_MODELS="gpt-5.2-pro,private-model")
    specs = model_specs(env)
    assert {s.provider for s in specs} == set(PROVIDERS)
    assert len({s.id for s in specs}) == len(specs)
    assert {"openai/gpt-5.2-pro", "openai/private-model", "openai_compatible/org/custom",
            "openai_compatible/other"} <= {s.id for s in specs}
    assert set(runtime_model_configs(env)) == {s.id for s in specs}
    missing_url = {k: v for k, v in env.items() if k != "EVOWIKI_COMPATIBLE_BASE_URL"}
    assert not any(k.startswith("openai_compatible/") for k in runtime_model_configs(missing_url))


def test_unknown_models_only_offer_provider_default_reasoning_and_no_false_vision():
    for provider in PROVIDERS:
        assert reasoning_levels(provider, "private-unrecognized-model") == ("default",)
        assert not supports_images(provider, "private-unrecognized-model")
    assert reasoning_levels("openai", "gpt-5.2-pro") == ("medium", "high", "xhigh")
    assert "none" not in reasoning_levels("anthropic", "claude-opus-5-5")
    assert "max" not in reasoning_levels("gemini", "gemini-2.5-flash")
    assert not supports_images("deepseek", "deepseek-v4-pro")
    assert not supports_images("openai_compatible", "gpt-5.2")
    assert supports_images("openai_compatible", "custom", {"EVOWIKI_COMPATIBLE_VISION": "true"})


@pytest.mark.parametrize("provider,model", [("anthropic", "claude-private"),
    ("openai", "gpt-5-private"), ("openai", "gpt-4o-audio-preview"),
    ("gemini", "gemini-9-private"), ("kimi", "kimi-k2-private"), ("glm", "glm-4.6v-private")])
def test_vendor_prefix_does_not_claim_image_support(provider, model):
    assert not supports_images(provider, model)
    assert reasoning_levels(provider, model) == ("default",)


def test_family_prefix_entries_in_prices_toml_cover_new_variants():
    assert supports_images("gemini", "gemini-3-private")
    assert supports_images("openai", "gpt-6.2") and supports_images("kimi", "kimi-k3-private")
    assert reasoning_levels("kimi", "kimi-k3.2") == ("low", "high", "max")


@pytest.mark.parametrize("provider,model", [("anthropic", "claude-sonnet-5-5-20261001"),
    ("openai", "gpt-5.2-2025-12-11")])
def test_known_model_snapshots_keep_confirmed_capabilities(provider, model):
    assert supports_images(provider, model)
    assert "high" in reasoning_levels(provider, model)


def test_default_is_canonical_and_explicit_removed_choice_is_preserved_for_rejection():
    config = runtime_gateway_config({**BOTH, "EVOWIKI_RUNTIME_PROVIDER": "deepseek"})
    assert default_model(config) == f"deepseek/{config.generator.model}"
    choice = ModelChoice(runtime_model_configs(BOTH), default_model(config), catalog=model_specs(BOTH))
    assert choice.current(None) == default_model(config)
    assert choice.current("removed/model") == "removed/model"
    assert choice.reasoning("removed/model", "high") is None
    with pytest.raises(UnsupportedReasoning):
        choice.reasoning(default_model(config), "not-supported")


@pytest.mark.parametrize("message,reason", [
    ("HTTP 402", NO_BALANCE), ("HTTP 400 Your credit balance is too low", NO_BALANCE),
    ("HTTP 401 invalid x-api-key", BAD_KEY), ("HTTP 403", NO_ACCESS),
])
def test_refusal_reasons(message, reason):
    assert refusal_reason(rejected(message)) == reason


def test_transient_failures_do_not_disable_a_model():
    assert refusal_reason({"error_type": "ProviderBusyError", "error_message": "HTTP 429"}) == ""
    assert refusal_reason(None) == ""


def test_availability_keeps_missing_keys_and_matches_refusals_to_concrete_model():
    specs = model_specs(BOTH)
    configs = runtime_model_configs(BOTH)
    seen = []
    rejected_id = "deepseek/deepseek-v4-pro"

    def latest(providers, model):
        seen.append((providers, model))
        return rejected("HTTP 402") if f"{providers[0]}/{model}" == rejected_id else None

    states = {s.id: s for s in model_states(configs, latest, specs)}
    assert len(states) == len(specs)
    assert states[rejected_id].configured
    assert not states["openai/gpt-5.2"].configured
    assert states[rejected_id].reason == NO_BALANCE
    assert states["deepseek/deepseek-v4-flash"].available
    assert states["openai/gpt-5.2"].reason == NO_KEY
    assert not states["openai/gpt-5.2"].available
    assert all(providers[0] in {"anthropic", "deepseek"} for providers, _ in seen)
    assert states["openai/gpt-5.2"].provider_name == "OpenAI"
    assert states["openai/gpt-5.2"].vision
    assert not states[rejected_id].vision


def test_every_configured_model_has_the_same_concrete_writer():
    configs, writers = runtime_model_configs(BOTH), runtime_writer_configs(BOTH)
    assert set(writers) == set(configs)
    for key, writer in writers.items():
        assert writer == configs[key]


def test_area_default_models_resolves_page_and_assistant_defaults_independently():
    """shared per-area default resolution reflects runtime vs deep vs improver models."""
    from evowiki.runtime.usage import (
        AreaModelChoice,
        area_default_configs,
        area_default_models,
        resolve_area_model,
    )

    env = {
        "ANTHROPIC_API_KEY": "fake-a",
        "EVOWIKI_RUNTIME_MODEL": "claude-opus-5-5",
        "EVOWIKI_DEEP_MODEL": "claude-sonnet-5-5",
        "EVOWIKI_IMPROVER_MODEL": "claude-haiku-5-5",
    }
    defaults = area_default_models(env)
    cfgs = area_default_configs(env)
    assert defaults == {
        "page": "anthropic/claude-sonnet-5-5",
        "assistant": "anthropic/claude-opus-5-5",
        "planner": "anthropic/claude-opus-5-5",
        "background": "anthropic/claude-opus-5-5",
        "rsi": "anthropic/claude-opus-5-5",
    }
    assert "vision" not in defaults
    assert cfgs["page"].generator.model == "claude-sonnet-5-5"
    assert cfgs["assistant"].generator.model == "claude-opus-5-5"
    choice = AreaModelChoice(runtime_model_configs(env), defaults["assistant"],
                             catalog=model_specs(env), area_defaults=defaults)
    assert resolve_area_model(choice, "page", None) == "anthropic/claude-sonnet-5-5"
    assert resolve_area_model(choice, "assistant", None) == "anthropic/claude-opus-5-5"
    assert resolve_area_model(choice, "page", "anthropic/claude-opus-5-5") == "anthropic/claude-opus-5-5"
