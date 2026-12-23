
from evowiki.llm import usage_control
from evowiki.llm.models import GatewayConfig, ModelRef
from evowiki.llm.prices import PriceTable
from evowiki.llm.usage import Account, NullMeter
from evowiki.llm.usage_control import UsageControl


def test_legacy_tier_pin_field_is_ignored_on_account():
    acct = Account.model_validate({"user_id": "u", "group": "assistant", "tier_pin": "fast"})
    assert not hasattr(acct, "tier_pin")


def test_fast_good_tier_symbols_retired():
    for symbol in ("DEFAULT_TIERS", "DEFAULT_PURPOSE_TIERS", "TIERS", "TierSource", "DefaultTiers", "tier_for"):
        assert not hasattr(usage_control, symbol)


def test_default_usage_control_returns_default_config():
    default = GatewayConfig(generator=ModelRef(provider="deepseek", model="m"),
                            verifier=ModelRef(provider="anthropic", model="m"))
    control = UsageControl(meter=NullMeter(), prices=PriceTable({}))
    acct = Account(user_id="u", group="assistant")
    assert control.config_for(acct, default, "assistant.turn") is default
