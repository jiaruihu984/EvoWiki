import pytest

from evowiki.llm import usage_control
from evowiki.llm.models import GatewayConfig, ModelRef
from evowiki.llm.prices import Price, PriceTable
from evowiki.llm.usage import Account, ModelUnavailableError, NullMeter, Usage
from evowiki.llm.usage_control import GROUPS, UsageControl

GOOD = GatewayConfig(generator=ModelRef(provider="gen", model="g-1"),
                     verifier=ModelRef(provider="ver", model="v-1"))
BG = GatewayConfig(generator=ModelRef(provider="gen", model="g-bg"),
                   verifier=ModelRef(provider="ver", model="v-bg"))
PRICES = PriceTable({"gen:g-1": Price(1.0, 2.0), "gen:g-1-0901": Price(3.0, 3.0),
                     "gen:c-1": Price(1.0, 2.0, 0.1, 1.25)})


def test_groups_cover_all_purpose_groups_and_tier_shell_retired():
    assert {"page", "assistant", "planner", "vision", "curator", "diagnostic", "review", "other", "proactive", "rsi"} == set(GROUPS)
    for retired in ("DEFAULT_TIERS", "DEFAULT_PURPOSE_TIERS", "TierSource", "DefaultTiers", "tier_for"):
        assert not hasattr(usage_control, retired)


def test_without_area_defaults_or_picks_every_account_uses_the_gateway_config():
    uc = UsageControl(NullMeter(), PRICES)
    assert uc.config_for(Account(user_id="u", group="curator"), GOOD) is GOOD


def test_usage_of_prices_served_model_version_first_then_configured_model():
    uc = UsageControl(NullMeter(), PRICES)
    served = uc.usage_of("gen", "g-1", "g-1-0901", 1000, 1000)
    assert served.model_copy(update={"cost_usd": None}) == Usage(
        provider="gen", model="g-1", input_tokens=1000, output_tokens=1000)
    assert served.cost_usd == pytest.approx(0.006)
    assert uc.usage_of("gen", "g-1", "unknown", 1000, 200).cost_usd == pytest.approx(0.0014)
    assert uc.usage_of("gen", "g-1", None, 1000, 200).cost_usd == pytest.approx(0.0014)


def test_usage_of_unpriced_or_unreported_has_no_cost():
    uc = UsageControl(NullMeter(), PRICES)
    assert uc.usage_of("ver", "v-1", None, 5, 6) == Usage(
        provider="ver", model="v-1", input_tokens=5, output_tokens=6, cost_usd=None)
    assert uc.usage_of("gen", "g-1", None, None, 7) == Usage(
        provider="gen", model="g-1", input_tokens=0, output_tokens=7, cost_usd=None)


def test_area_defaults_route_strictly_by_account_group_without_magic_regrouping():
    roled = UsageControl(NullMeter(), PRICES,
                         area_defaults={"page": GOOD, "assistant": GOOD, "background": BG})
    assert roled.config_for(Account(user_id="u", group="other"), GOOD, "sources.toc") == BG
    assert roled.config_for(Account(user_id="u", group="curator"), GOOD, "assistant.compact") == BG
    # no magic purpose == "assistant.compact" -> curator regrouping; group decides the area.
    assert roled.config_for(Account(user_id="u", group="assistant"), GOOD, "assistant.compact") == GOOD
    assert roled.config_for(Account(user_id="u", group="page"), GOOD, "sources.toc") == GOOD
    with pytest.raises(ModelUnavailableError):
        roled.config_for(Account(user_id="u", group="vision"), GOOD, "source.vision")


def test_usage_of_prices_and_keeps_cache_tokens():
    uc = UsageControl(NullMeter(), PRICES)
    u = uc.usage_of("gen", "c-1", None, 1000, 200, 10_000, 2000)
    assert (u.input_tokens, u.output_tokens, u.cache_read_tokens, u.cache_write_tokens) == (
        1000, 200, 10_000, 2000)
    assert u.cost_usd == pytest.approx((1000 * 1 + 200 * 2 + 10_000 * 0.1 + 2000 * 1.25) / 1e6)
    # a model without cache rates: cache tokens at its input rate
    assert uc.usage_of("gen", "g-1", None, 1000, 200, 10_000, 2000).cost_usd == pytest.approx(
        (13_000 * 1 + 200 * 2) / 1e6)


def test_usage_of_unreported_cache_counts_are_zero():
    uc = UsageControl(NullMeter(), PRICES)
    u = uc.usage_of("gen", "c-1", None, 1000, 200, None, None)
    assert (u.cache_read_tokens, u.cache_write_tokens) == (0, 0)
    assert u.cost_usd == pytest.approx(0.0014)
    assert uc.usage_of("gen", "c-1", None, 1000, 200) == u          # defaults: 0 / 0
    # unreported input/output: cost None, cache counts still recorded
    v = uc.usage_of("gen", "c-1", None, None, 200, 500, 0)
    assert (v.input_tokens, v.cache_read_tokens, v.cost_usd) == (0, 500, None)


class Picks:
    """A ModelSource returning a fixed model pick for every account."""

    def __init__(self, model):
        self.model = model

    def model_pick(self, account):
        return self.model, None


CLAUDE = GatewayConfig(generator=ModelRef(provider="anthropic", model="claude-sonnet-5-5"),
                       verifier=ModelRef(provider="ver", model="v-1"))


def test_a_picked_model_uses_single_config():
    models = {"claude": CLAUDE}
    uc = UsageControl(NullMeter(), PRICES, tiers=Picks("claude"), model_configs=models)
    assistant = Account(user_id="u", group="assistant")
    assert uc.config_for(assistant, GOOD) == CLAUDE
    assert uc.model_pick(assistant) == ("claude", None)
    for group in ("page", "diagnostic", "review", "proactive", "rsi", "other", "curator"):
        acct = Account(user_id="u", group=group)
        assert uc.model_pick(acct) == ("claude", None)
        assert uc.config_for(acct, GOOD) == CLAUDE


def test_a_removed_explicit_pick_fails_closed():
    ds = {"deepseek": GOOD}
    a = Account(user_id="u", group="assistant")
    uc = UsageControl(NullMeter(), PRICES, tiers=Picks("claude"), model_configs=ds)
    with pytest.raises(ValueError, match="重新选择模型"):
        uc.config_for(a, GOOD)
    assert UsageControl(NullMeter(), PRICES, tiers=Picks("deepseek"),
                        model_configs=ds).config_for(a, CLAUDE) == GOOD
    assert UsageControl(NullMeter(), PRICES, tiers=Picks(None),
                        model_configs=ds).config_for(a, CLAUDE) is CLAUDE
    assert UsageControl(NullMeter(), PRICES, model_configs=ds).config_for(a, CLAUDE) is CLAUDE


def test_without_a_pick_the_default_model_uses_single_config():
    models = {"claude": CLAUDE}
    a = Account(user_id="u", group="assistant")
    uc = UsageControl(NullMeter(), PRICES, tiers=Picks(None), model_configs=models,
                      default_model="claude")
    assert uc.model_pick(a) == ("claude", None) and uc.config_for(a, GOOD) == CLAUDE
    with pytest.raises(ValueError, match="默认模型"):
        UsageControl(NullMeter(), PRICES, tiers=Picks(None), model_configs=models,
                     default_model="deepseek").config_for(a, GOOD)


def test_planning_purposes_use_picked_single_config():
    uc = UsageControl(NullMeter(), PRICES, tiers=Picks("claude"), model_configs={"claude": CLAUDE})
    a = Account(user_id="u", group="assistant")
    assert uc.config_for(a, GOOD, "assistant.turn") == CLAUDE
    for purpose in ("goals.intake", "goals.enter", "goals.reading.unit",
                    "goals.path", "graph.group_naming"):
        assert uc.config_for(a, GOOD, purpose) == CLAUDE
