import pytest

from evowiki.llm.models import GatewayConfig, ModelRef
from evowiki.llm.prices import Price, PriceTable, load_prices
from evowiki.llm.usage_control import check_prices
from evowiki.runtime.usage import area_default_configs

GOOD = GatewayConfig(generator=ModelRef(provider="gen", model="g-1"),
                     verifier=ModelRef(provider="ver", model="v-1"))
FAST = GatewayConfig(generator=ModelRef(provider="gen", model="g-fast"),
                     verifier=ModelRef(provider="ver", model="v-1"))


def test_all_priced_passes():
    prices = PriceTable({k: Price(1.0, 1.0) for k in ("gen:g-1", "ver:v-1", "gen:g-fast")})
    assert check_prices([GOOD, FAST], prices) is None


def test_missing_models_listed_once_sorted():
    prices = PriceTable({"gen:g-1": Price(1.0, 2.0)})
    with pytest.raises(ValueError, match="no price for") as e:
        check_prices([GOOD, FAST], prices)
    msg = str(e.value)
    assert "gen:g-fast, ver:v-1 in the price table" in msg
    assert msg.count("ver:v-1") == 1
    assert "gen:g-1" not in msg


@pytest.mark.parametrize("env", [{"ANTHROPIC_API_KEY": "k"}, {"EVOWIKI_RUNTIME_PROVIDER": "deepseek"}])
def test_shipped_defaults_are_priced(env):
    check_prices(area_default_configs(env).values(), load_prices())


def test_env_override_to_unpriced_model_refuses():
    env = {"EVOWIKI_RUNTIME_PROVIDER": "deepseek", "EVOWIKI_DEEPSEEK_MODEL": "deepseek-x"}
    with pytest.raises(ValueError, match="deepseek:deepseek-x"):
        check_prices(area_default_configs(env).values(), load_prices())


def test_deepseek_real_provider_resolves_and_retired_alias_does_not():
    areas = area_default_configs({"EVOWIKI_RUNTIME_PROVIDER": "deepseek"})
    prices = load_prices()
    gen = areas["assistant"].generator
    assert gen.provider == "deepseek"
    assert prices.price(gen.provider, gen.model) is not None
    assert prices.price("deepseek-nothink", gen.model) is None
