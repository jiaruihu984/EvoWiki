from evowiki.llm.models import ModelRef
from evowiki.runtime.llm import runtime_gateway_config
from evowiki.runtime.usage import area_default_configs


def test_anthropic_mode_area_defaults_use_real_provider_and_explicit_effort():
    areas = area_default_configs({"ANTHROPIC_API_KEY": "fake"})
    assert "vision" not in areas
    assert set(areas) == {"assistant", "planner", "page", "background", "rsi"}
    for cfg in areas.values():
        assert cfg.generator.provider == "anthropic"
        assert cfg.generator.reasoning_effort == "low"


def test_deepseek_mode_area_defaults_use_single_real_provider():
    env = {"EVOWIKI_RUNTIME_PROVIDER": "deepseek"}
    areas = area_default_configs(env)
    assert areas["assistant"].generator.provider == "deepseek"
    assert areas["background"].generator == ModelRef(
        provider="deepseek", model="deepseek-v4-pro", reasoning_effort="low"
    )
    assert areas["background"].allow_single_provider
    assert runtime_gateway_config(env).generator.provider == "deepseek"


def test_deepseek_mode_area_defaults_follow_deepseek_model_env():
    env = {"EVOWIKI_RUNTIME_PROVIDER": "deepseek", "EVOWIKI_DEEPSEEK_MODEL": "ds-m"}
    areas = area_default_configs(env)
    assert areas["background"].generator == ModelRef(
        provider="deepseek", model="ds-m", reasoning_effort="default"
    )
    assert areas["assistant"].generator == ModelRef(
        provider="deepseek", model="ds-m", reasoning_effort="default"
    )


def test_runtime_models_are_env_overridable():
    areas = area_default_configs(
        {"ANTHROPIC_API_KEY": "fake", "EVOWIKI_RUNTIME_MODEL": "claude-x"}
    )
    assert areas["assistant"].generator.model == "claude-x"
    ds = area_default_configs(
        {"EVOWIKI_RUNTIME_PROVIDER": "deepseek", "EVOWIKI_DEEPSEEK_MODEL": "ds-y"}
    )
    assert ds["assistant"].generator == ModelRef(
        provider="deepseek", model="ds-y", reasoning_effort="default"
    )
