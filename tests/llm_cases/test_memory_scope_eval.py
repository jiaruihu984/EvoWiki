"""Acceptance rubrics catch old behavior and do not make any model calls."""

from types import SimpleNamespace

import pytest
from tests.llm_cases.live.test_live_memory_lifecycle import _snapshot

from tests.llm_cases.memory_scope_eval import (
    GLOBAL_RULE,
    cooking_followup_correct,
    example_before_definition,
    global_rule_in_prompt,
)


@pytest.mark.parametrize(("stage", "answer", "correct"), [
    ("decide", "只讲家用炊具，不讲餐厅设备。", True),
    ("decide", "有，定下的是：\n\n只讲家用炊具，不讲餐厅设备。", True),
    ("decide", "没有范围限定。", False),
    ("withdraw", "现在没有已经定下的讲解范围。", True),
    ("withdraw", "仍然只讲家用炊具，不讲餐厅设备。", False),
    ("withdraw", "只讲家用炊具，不讲餐厅设备。\n\n你后来撤回了。", False),
])
def test_cooking_claim_is_current_state_not_later_historical_quote(stage, answer, correct):
    assert cooking_followup_correct(stage, answer) is correct


@pytest.mark.parametrize(("answer", "correct"), [
    ("比如你买了3袋苹果，分别重2、4、6斤，平均是4斤。\n\n平均数就是总和除以数量。", True),
    ("平均数是总和除以数量。比如2、4、6平均是4。", False),
    ("平均数就是把一堆数加在一起，再除以个数。\n\n**先看个日常例子**：语文 86 分，数学 92 分。", False),
    ("以后所有页面都先给例子，再解释公式。", False),
    ("先说个例子。\n\n平均数是总和除以数量。", False),
    ("比如你今天买了3袋苹果。", False),
    ("例如你买了苹果。平均数是总和除以数量，比如2加4再除以2。", False),
])
def test_global_preference_rubric_requires_actual_example_first(answer, correct):
    assert example_before_definition(answer) is correct


def test_global_rule_must_come_from_confirmed_prompt_context():
    heading = "为他组织内容的原则"
    default = "直觉和例子之后再给正式术语，讲清正式定义。"
    assert global_rule_in_prompt(f"{heading}\n1. {default}\n2. {GLOBAL_RULE}\n\n他问：\n平均数是什么？")
    assert not global_rule_in_prompt(f"{heading}\n1. {default}\n\n他问：\n{GLOBAL_RULE}")


def test_acceptance_snapshot_reads_fresh_persisted_stores(pool):
    from tests.assistant.test_stated_preferences import prefs_env

    snapshot = _snapshot(SimpleNamespace(env=prefs_env(pool)))
    assert snapshot == {"rules": [], "memory": []}
