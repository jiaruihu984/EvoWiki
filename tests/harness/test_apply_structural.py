import json
from pathlib import Path

import pytest

from evowiki.agent.tools import ToolResult, ToolSpec
from evowiki.behavior import apply
from evowiki.contracts.harness_pack import EMPTY, HarnessInvalid, HarnessPack, validate
from evowiki.deep import pack_apply
from evowiki.deep.agent import RefineFailed, _write_chain
from evowiki.harness.diff import KeyOp, PackDiff, apply_diff
from evowiki.llm.usage import Account
from tests.deep.fakes import component, library
from tests.deep.test_components import CFG, configurable

EXAMPLES = Path(__file__).parents[2] / "src/evowiki/deep/evoui/examples.json"


class _T:
    def __init__(self, name):
        self.spec = ToolSpec(name=name, description=name, effect="read",
                             parameters={"type": "object", "properties": {}})

    def run(self, args, ctx):
        return ToolResult(content="ok")


def P(values):
    return HarnessPack(1, values)


def test_empty_pack_returns_every_input_object():
    tools = [_T("read_k"), _T("finish")]
    acct = Account(user_id="u", group="assistant")
    assert apply.toolset(EMPTY, "deep", tools) is tools
    assert apply.account_for_area(acct, "assistant") is acct
    assert apply.account_for_area(None, "background") is None
    assert apply.hook_steps(EMPTY, "deep.before_write") == ()
    default = ("items",)
    assert apply.spec_parts(EMPTY, default) is default
    assert pack_apply.components(EMPTY, [component()]) == ({}, {})
    assert pack_apply.evoui_examples(EMPTY) == ()


def test_toolset_drops_an_off_tool_and_keeps_order():
    tools = [_T("read_k"), _T("read_page"), _T("finish"), _T("read_spec")]
    out = apply.toolset(P({"H3.deep.read_page": False}), "deep", tools)
    assert [t.spec.name for t in out] == ["read_k", "finish", "read_spec"]
    assert apply.toolset(P({"H3.deep.read_page": True}), "deep", tools) is tools
    assert apply.toolset(P({"H3.deep.place_component": False}), "deep", tools) is tools


def test_chain_picks_tier_and_refuses_a_missing_one():
    """R4-04 retired apply.chain and H10.*.tier: deep.write always uses the page writer chain and
    refuses a missing deep chain; H10 tier diffs are rejected."""
    assert not hasattr(apply, "chain")
    for key in ("H10.deep.write.tier", "H10.deep.plan.tier"):
        with pytest.raises(HarnessInvalid):
            validate(key, "good")
        with pytest.raises(HarnessInvalid):
            apply_diff(EMPTY, PackDiff((KeyOp(key, "good"),)))
    roster = {"deep": ["d"], "good": ["g"]}
    assert _write_chain(roster, "p1") is roster["deep"]
    with pytest.raises(RefineFailed, match="llm_unavailable"):
        _write_chain({"good": ["g"]}, "p1")


def test_account_for_sets_the_pin():
    """R4-04 retired Account.tier_pin / apply.account_for / apply.account_for_tier in favor of
    unified 6-role area mapping via apply.account_for_area."""
    assert not hasattr(apply, "account_for")
    assert not hasattr(apply, "account_for_tier")
    base = Account(user_id="u", group="assistant")
    assert not hasattr(base, "tier_pin")
    assert apply.account_for_area(base, "assistant") is base
    assert apply.account_for_area(base, "background") == Account(user_id="u", group="curator")
    assert apply.account_for_area(base, "page") == Account(user_id="u", group="page")
    assert apply.account_for_area(base, "planner") == Account(user_id="u", group="planner")
    assert apply.account_for_area(base, "vision") == Account(user_id="u", group="vision")
    assert apply.account_for_area(base, "rsi") == Account(user_id="u", group="rsi")
    assert base.group == "assistant"
    assert apply.account_for_area(None, "background") is None


def test_thinking_params_sets_the_key_on_a_copy():
    """R4-04 retired apply.thinking_params and H10.*.thinking: rejected by validate/apply_diff,
    and historical packs containing H10 keys still allow valid keys to be read."""
    assert not hasattr(apply, "thinking_params")
    for key in ("H10.deep.write.thinking", "H10.assistant.turn.thinking"):
        with pytest.raises(HarnessInvalid):
            validate(key, False)
        with pytest.raises(HarnessInvalid):
            apply_diff(EMPTY, PackDiff((KeyOp(key, True),)))
    legacy = P({"H10.deep.write.thinking": False, "H3.deep.read_page": False})
    with pytest.raises(KeyError):
        legacy.get("H10.deep.write.thinking")
    assert [t.spec.name for t in apply.toolset(legacy, "deep", [_T("read_k"), _T("read_page")])] == [
        "read_k"
    ]


def test_hook_steps_and_spec_parts():
    # Legacy persisted step with retired `tier` key (and no `area`) is tolerated on read without crashing.
    legacy_step = {"at": "deep.before_write", "kind": "delegate", "tier": "fast", "tools": ["read_k"],
                   "instruction": "先查一下", "output_to": "context.notes", "max_tool_calls": 3}
    got = apply.hook_steps(P({"H9.deep.before_write": [legacy_step]}), "deep.before_write")
    assert len(got) == 1 and got[0].instruction == "先查一下" and got[0].area == "page"
    area_step = {"at": "deep.before_write", "kind": "delegate", "area": "background", "tools": ["read_k"],
                 "instruction": "再查一下", "output_to": "context.notes", "max_tool_calls": 2}
    got_area = apply.hook_steps(P({"H9.deep.before_write": [area_step]}), "deep.before_write")
    assert len(got_area) == 1 and got_area[0].area == "background"
    assert apply.hook_steps(P({"H9.deep.before_write": [area_step]}), "deep.after_write") == ()
    assert apply.spec_parts(P({"H8.deep.spec.write": ["exemplar"]}), ("items",)) == ("exemplar",)


def test_components_notes_and_presets():
    comps = [component("fixed-one"), configurable()]
    preset = {"name": "复制", "use": "讲复制", "config": CFG}
    notes, presets = pack_apply.components(P({
        "H8.component.fixed-one.note": "点按钮看计数",
        "H8.component.steps-demo.presets": [preset]}), comps)
    assert notes == {"fixed-one": "点按钮看计数"}
    assert presets["steps-demo"][0].name == "复制"


def test_components_refuse_the_three_bad_cases():
    comps = [component("fixed-one"), configurable()]
    preset = {"name": "复制", "use": "讲复制", "config": CFG}
    with pytest.raises(HarnessInvalid, match="ghost"):
        pack_apply.components(P({"H8.component.ghost.note": "x"}), comps)
    with pytest.raises(HarnessInvalid, match="ghost"):
        pack_apply.components(P({"H8.component.ghost.presets": [preset]}), comps)
    with pytest.raises(HarnessInvalid, match="固定内容"):
        pack_apply.components(P({"H8.component.fixed-one.presets": [preset]}), comps)
    bad = {**preset, "config": {**CFG, "steps": 1}}
    with pytest.raises(HarnessInvalid, match="^组件 steps-demo 的预设「复制」配置不合法$"):
        pack_apply.components(P({"H8.component.steps-demo.presets": [bad]}), comps)
    assert library("pair-demo").get("pair-demo")


def test_evoui_examples_returns_valid_and_refuses_invalid():
    ex = json.loads(EXAMPLES.read_text(encoding="utf-8"))[0]
    got = pack_apply.evoui_examples(P({"H8.deep.evoui_examples": [ex]}))
    assert got == ({"name": ex["name"], "use": ex["use"], "block": ex["block"], "group": ex["group"]},)
    bad = {**ex, "block": {"nonsense": True}}
    with pytest.raises(HarnessInvalid, match="块不合法"):
        pack_apply.evoui_examples(P({"H8.deep.evoui_examples": [bad]}))
