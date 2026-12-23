import pytest

from evowiki.behavior import apply
from evowiki.contracts.harness_keys import key_of
from evowiki.contracts.harness_pack import EMPTY, HarnessInvalid, HarnessPack, validate
from evowiki.harness.diff import KeyOp, PackDiff, apply_diff
from evowiki.llm.usage import Account


def test_forge_limits_default_and_lowered():
    assert apply.forge_limits(HarnessPack(0, {}), "tool", 60) == 60
    assert apply.forge_limits(HarnessPack(1, {"H4.forge.max_tool_calls": 20}), "tool", 60) == 20
    assert apply.forge_limits(HarnessPack(1, {"H4.forge.patch.max_tool_calls": 30}), "patch", 80) == 30


def test_forge_tier():
    """R4-04 retired apply.forge_tier and H10.forge.code.tier: forge routes via unified RSI area."""
    assert not hasattr(apply, "forge_tier")
    assert key_of("H10.forge.code.tier") is None
    with pytest.raises(HarnessInvalid):
        validate("H10.forge.code.tier", "deep")
    with pytest.raises(HarnessInvalid):
        apply_diff(EMPTY, PackDiff((KeyOp("H10.forge.code.tier", "deep"),)))
    base = Account(user_id="u", group="assistant")
    assert apply.account_for_area(base, "rsi") == Account(user_id="u", group="rsi")
