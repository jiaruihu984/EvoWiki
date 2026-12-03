"""Free adversarial checks of the memory evaluator, not extraction benchmarks."""

import json
from copy import deepcopy

import pytest

from tests.llm_cases.consolidate_eval import CASES, gold_items, rescore_recorded, score, summarize


@pytest.mark.parametrize("case_id", CASES)
def test_gold_is_accepted(case_id):
    assert score(case_id, gold_items(CASES[case_id]))["passed"]


@pytest.mark.parametrize("case_id", [k for k, c in CASES.items() if c["expected"]])
def test_omission_is_counted(case_id):
    result = score(case_id, [])
    assert not result["passed"] and result["missed"] == len(CASES[case_id]["expected"])


@pytest.mark.parametrize("case_id", [k for k, c in CASES.items() if not c["expected"]])
def test_invented_memory_is_counted(case_id):
    result = score(case_id, gold_items(CASES["lasting-fact"]))
    assert not result["passed"] and result["false_positive"] == 1


@pytest.mark.parametrize("mutation", ["scope", "kind", "content", "negation", "order",
                                     "foreign_session", "missing_quote", "fake_quote",
                                     "missing_user", "wrong_role", "missing_proposal", "duplicate"])
def test_same_count_wrong_semantics_and_evidence_are_rejected(mutation):
    case_id = "global-preference" if mutation == "order" else "confirmed-plan"
    items = deepcopy(gold_items(CASES[case_id]))
    item = items[0]
    if mutation == "scope":
        item.update(scope_type="global", scope_id=None)
    elif mutation == "kind":
        item["kind"] = "preference"
    elif mutation == "content":
        item["content"] = "这一页优先讨论概率。"
    elif mutation == "negation":
        item["content"] = "这一页只用具体数字的例子，用字母推导"
    elif mutation == "order":
        item["content"] = "先给公式，再给具体数字的例子"
    elif mutation == "foreign_session":
        item["evidence"][0]["session_id"] = "another-session"
    elif mutation == "missing_quote":
        item["evidence"][0].pop("quote")
    elif mutation == "fake_quote":
        item["evidence"][0]["quote"] = "捏造的话"
    elif mutation == "missing_user":
        item["evidence"] = item["evidence"][1:]
    elif mutation == "wrong_role":
        item["evidence"][0]["role"] = "assistant"
    elif mutation == "missing_proposal":
        item["evidence"] = item["evidence"][:1]
    elif mutation == "duplicate":
        items.append(deepcopy(item))
    result = score(case_id, items)
    assert not result["passed"] and result["false_positive"] == 1
    assert result["missed"] == (0 if mutation == "duplicate" else 1)


def test_denominators_include_unrun_cases_without_calling_them_failures():
    out = summarize([score("page-decision", gold_items(CASES["page-decision"]))])
    assert out["totals"] == {"expected": 1, "actual": 1, "matched": 1, "missed": 0,
                             "false_positive": 0, "cases_run": 1, "cases_total": 9,
                             "cases_passed": 1, "expected_total": 5}
    assert len(out["not_run"]) == 8


def test_missing_reports_are_unrun_not_success(tmp_path):
    report = rescore_recorded(tmp_path)
    assert report["totals"]["cases_run"] == report["totals"]["cases_passed"] == 0
    assert len(report["not_run"]) == len(CASES)


def test_recorded_different_input_is_rejected(tmp_path):
    (tmp_path / "memory-synthetic-page-decision.json").write_text(
        json.dumps({"synthetic_turns": []}), encoding="utf-8")
    with pytest.raises(ValueError, match="differs from gold"):
        rescore_recorded(tmp_path)


def test_production_assistant_reference_needs_id_but_not_duplicate_quote():
    items = gold_items(CASES["confirmed-plan"])
    items[0]["evidence"][1]["quote"] = None
    assert score("confirmed-plan", items)["passed"]
    items[0]["evidence"][1]["message_id"] = "nonexistent"
    assert not score("confirmed-plan", items)["passed"]
