"""The page writer config: single real provider factory, explicit reasoning_effort."""

import pytest

from evowiki.llm.prices import load_prices
from evowiki.llm.usage_control import check_prices
from evowiki.runtime.llm import runtime_providers
from evowiki.runtime.usage import runtime_deep_config


def test_claude_writes_with_single_provider_when_both_keys_exist():
    c = runtime_deep_config({"ANTHROPIC_API_KEY": "a", "DEEPSEEK_API_KEY": "d"})
    assert (c.generator.provider, c.generator.model) == ("anthropic", "claude-sonnet-5-5")
    assert c.verifier == c.generator
    assert c.single_provider


def test_claude_only_reviews_with_claude():
    c = runtime_deep_config({"ANTHROPIC_API_KEY": "a"})
    assert c.generator == c.verifier and c.generator.provider == "anthropic"


def test_without_anthropic_key_deepseek_writes_with_real_provider():
    c = runtime_deep_config({"DEEPSEEK_API_KEY": "d"})
    assert c.generator == c.verifier and (c.generator.provider, c.generator.model) == (
        "deepseek", "deepseek-v4-pro")
    assert c.generator.reasoning_effort == "low"


@pytest.mark.parametrize("env", [{}, {"ANTHROPIC_API_KEY": "a"},
                                 {"ANTHROPIC_API_KEY": "a", "DEEPSEEK_API_KEY": "d"}])
def test_every_deep_model_is_priced(env):
    check_prices([runtime_deep_config(env)], load_prices())


def test_an_unpriced_deep_model_fails_the_startup_check():
    with pytest.raises(ValueError, match="anthropic:claude-unknown"):
        check_prices([runtime_deep_config({"ANTHROPIC_API_KEY": "a",
                                           "EVOWIKI_DEEP_MODEL": "claude-unknown"})],
                     load_prices())


def test_providers_follow_the_keys_without_fake_aliases():
    assert runtime_providers({}) == {}
    pytest.importorskip("openai")
    got = runtime_providers({"DEEPSEEK_API_KEY": "d"})
    assert set(got) == {"deepseek"}


def test_claude_provider_uses_real_anthropic_key():
    pytest.importorskip("anthropic")
    got = runtime_providers({"ANTHROPIC_API_KEY": "a"})
    assert set(got) == {"anthropic"}
    assert got["anthropic"]._effort == "low"


def test_deepseek_mode_uses_single_real_provider():
    pytest.importorskip("openai")
    got = runtime_providers({"DEEPSEEK_API_KEY": "d", "EVOWIKI_RUNTIME_PROVIDER": "deepseek"})
    assert set(got) == {"deepseek"}
    assert got["deepseek"]._effort_for("assistant.turn") is None
    assert got["deepseek"]._chat_thinking is None


def test_anthropic_mode_uses_single_real_provider():
    pytest.importorskip("anthropic")
    got = runtime_providers({"ANTHROPIC_API_KEY": "a"})
    assert set(got) == {"anthropic"}
    assert got["anthropic"]._effort == "low"
