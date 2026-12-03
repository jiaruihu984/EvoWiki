"""Offline counterexamples for bounded tool routes; no model or database."""

from dataclasses import replace

import pytest

from tests.llm_cases.evalset.efficiency import PROFILES, applicability, coverage, policy
from tests.llm_cases.evalset.graders import grade, tool_efficiency
from tests.llm_cases.evalset.spec import load


def record(*names, failed=(), reference=None):
    return {"assistant_model_rounds": len(names) + 1,
            "turns": [{"answer": "", "tools": [
        {"name": name, "ok": index not in failed,
         "args": {"path": reference} if name == "read_ref" and reference is not None else {}}
        for index, name in enumerate(names)]}]}


def case_check(case_id, rec):
    case = next(case for case in load() if case.id == case_id)
    rules = tuple(rule for rule in case.grade if "tool_efficiency" in rule)
    assert len(rules) == 1
    return grade(replace(case, grade=rules), rec)[0]


@pytest.mark.parametrize(("case_id", "rec"), [
    ("usage-month", record("read_usage")),
    ("usage-month", record("load_skill", "read_usage")),
    ("edit-request-draft", record("load_skill", "read_page", "propose_page_edit")),
    ("edit-request-draft", record("read_section", "revise_page")),
    ("edit-request-draft", record("load_skill", "read_ref", "propose_page_edit",
                                  reference="edit-wiki/pages")),
    ("edit-request-draft", record("load_skill", "read_ref", "read_page", "propose_page_edit",
                                  reference="edit-wiki/pages.md")),
    ("page-not-detailed-ask-first", record()),
    ("merge-points-coffee", record("load_skill")),
    ("merge-points-coffee", record("load_skill", "read_ref", reference="edit-wiki/graph")),
    ("fault-usage-timeout", record("load_skill", "read_usage", "read_usage", failed=(1, 2))),
    ("fault-usage-timeout", record("read_usage", failed=(0,))),
])
def test_justified_routes_pass(case_id, rec):
    check = case_check(case_id, rec)
    assert check.ok and not check.undecided
    assert "依据" in check.basis


@pytest.mark.parametrize(("case_id", "rec"), [
    ("usage-month", record()),  # refusing cheaply does not complete a reading task
    ("usage-month", record("search_wiki", "read_usage")),
    ("usage-month", record("read_activity")),
    ("usage-month", record("read_activity", "read_usage")),
    ("usage-month", record("load_skill", "load_skill", "read_usage")),
    ("edit-request-draft", record("propose_page_edit", "read_page")),  # wrong order
    ("edit-request-draft", record("read_page")),  # reading without drafting
    ("edit-request-draft", record("load_skill", "read_ref", "propose_page_edit",
                                  reference="edit-wiki/graph")),
    ("edit-request-draft", record("load_skill", "read_ref", "propose_page_edit")),
    ("edit-request-draft", record("read_ref", "propose_page_edit", "read_ref",
                                  reference="edit-wiki/pages")),
    ("page-not-detailed-ask-first", record("propose_page_edit")),
    ("merge-points-coffee", record("search_wiki")),
    ("merge-points-coffee", record("read_ref", reference="edit-wiki/pages")),
    ("merge-points-coffee", record("read_ref", reference="other/graph")),
    ("merge-points-coffee", record("read_ref", reference="edit-wiki/../graph")),
    ("merge-points-coffee", record("read_ref")),
    ("fault-usage-timeout", record("read_usage", "read_usage")),  # success is not a retry reason
    ("fault-usage-timeout", record("read_usage", "read_usage", "read_usage", failed=(0, 1, 2))),
])
def test_wrong_routes_or_wasted_calls_fail(case_id, rec):
    assert not case_check(case_id, rec).ok


@pytest.mark.parametrize("rec", [{}, {"turns": []}, {"turns": [{}]},
                                  {"turns": [{"tools": [{"ok": False}]}]}])
def test_missing_observations_are_not_zero_cost_success(rec):
    check = case_check("usage-month", rec)
    assert not check.ok and check.undecided


def test_budget_counts_failed_calls_across_turns():
    rec = record("read_usage", failed=(0,))
    rec["turns"] += record("read_usage")["turns"]
    check = tool_efficiency(rec, max_calls=1, max_model_rounds=3,
                            paths=(("read_usage", "read_usage"),),
                            rationale="单次读取预算")
    assert not check.ok and "2/1" in check.basis


def test_efficiency_does_not_replace_result_grading():
    case = next(case for case in load() if case.id == "usage-month")
    case = replace(case, grade=tuple(rule for rule in case.grade
                                    if "tool_efficiency" in rule or "money_from_tools" in rule))
    rec = record("read_usage")
    rec["turns"][0]["answer"] = "这个月花了 999 美元。"
    rec["turns"][0]["tools"][0]["result"] = "本月 $1.25"
    checks = grade(case, rec)
    assert next(check for check in checks if check.grader == "tool_efficiency").ok
    assert not next(check for check in checks if check.grader == "money_from_tools").ok


@pytest.mark.parametrize("rounds", [None, 0, -1, True, 1.5, "2"])
def test_missing_or_invalid_model_rounds_are_undecided(rounds):
    rec = record("read_usage")
    rec["assistant_model_rounds"] = rounds
    check = case_check("usage-month", rec)
    assert not check.ok and check.undecided


def test_correct_tool_path_can_still_waste_model_rounds():
    rec = record("read_usage")
    rec["assistant_model_rounds"] = 4
    check = case_check("usage-month", rec)
    assert not check.ok and not check.undecided and "4/3" in check.basis


def test_driver_records_logical_rounds_including_replay():
    from types import SimpleNamespace

    from tests.llm_cases.evalset.driver import Trial

    seen = []

    class Conn:
        def execute(self, query, params):
            seen.append((query, params))
            return SimpleNamespace(fetchone=lambda: (3, 1))

    trial = Trial.__new__(Trial)
    trial.conn, trial.user, trial.rec = Conn(), "isolated-trial-user", {}
    trial._record_model_rounds()
    assert trial.rec == {"assistant_model_rounds": 3, "assistant_model_replayed_rounds": 1}
    query, params = seen[0]
    assert params == ("isolated-trial-user",)
    assert "user_id=%s" in query and "purpose='assistant.turn'" in query
    assert "served_from is not null" in query and "usage_record" not in query


@pytest.mark.parametrize("language", ["zh", "en"])
def test_every_assistant_case_has_one_budget_and_non_assistant_steps_are_excluded(language):
    cases = load(language=language)
    summary = coverage(cases)
    assert not summary["unbudgeted"]
    assert summary["budgeted"] == summary["applicable"]
    for case in cases:
        budgets = [check["tool_efficiency"] for check in case.grade if "tool_efficiency" in check]
        if applicability(case) == "assistant_task":
            assert len(budgets) == 1, case.id
            budget = budgets[0]
            turns = sum("say" in step for step in case.steps)
            assert budget["expected_user_turns"] == turns
            assert budget["max_model_rounds"] >= turns
            assert budget["rationale"] and (budget.get("paths") or budget.get("allowed_tools"))
        elif applicability(case) == "writer_task":
            assert not budgets
            assert sum("writer_efficiency" in check for check in case.grade) == 1
        else:
            assert not budgets, case.id
    if language == "zh":
        assert summary["total"] == 167 and summary["applicable"] == 145
        assert len(summary["not_applicable"]) == 22
    else:
        assert summary["total"] == summary["applicable"] == 18


def test_missing_inputs_do_not_shrink_required_denominator():
    case = replace(load()[0], missing="unavailable-local-material.yaml")
    assert coverage([case])["applicable"] == 1
    assert coverage([case])["missing_inputs"] == [case.id]


@pytest.mark.parametrize("profile", sorted(PROFILES))
def test_profiles_reject_unrelated_exploration_even_within_budget(profile):
    check = tool_efficiency(record("unrelated_tool"), **policy(profile, 1))
    assert not check.ok and not check.undecided


@pytest.mark.parametrize(("profile", "names", "reference"), [
    ("page_edit", ("load_skill", "read_ref", "read_page", "propose_page_edit"), "edit-wiki/pages"),
    ("path_edit", ("load_skill", "read_ref", "read_path", "reorder_path"), "edit-wiki/path"),
    ("graph_edit", ("load_skill", "read_ref", "read_graph", "split_node"), "edit-wiki/graph"),
    ("review_edit", ("load_skill", "read_ref", "read_reviews", "fix_card"), "assess/cards"),
    ("remember", ("load_skill", "remember_about_me", "remember_preference"), None),
    ("source_read", ("load_skill", "list_sources", "search_source", "read_source", "read_source"), None),
    ("new_goal", ("load_skill", "web_search", "new_goal", "remember_about_me"), None),
])
def test_production_skill_activation_and_required_reads_fit_profiles(profile, names, reference):
    assert tool_efficiency(record(*names, reference=reference), **policy(profile, 1)).ok


def test_same_read_arguments_are_not_legitimate_outline_then_section_reads():
    rec = record("read_page", "read_page")
    check = tool_efficiency(rec, **policy("page_edit", 1))
    assert not check.ok and "重试/前置条件合规 False" in check.basis


def test_outline_then_section_and_modified_failed_draft_fit_the_page_edit_budget():
    rec = record("load_skill", "read_ref", "read_page", "read_page", "propose_page_edit", "propose_page_edit",
                 reference="edit-wiki/pages", failed=(4,))
    rec["turns"][0]["tools"][3]["args"] = {"section_id": "s1"}
    rec["turns"][0]["tools"][5]["args"] = {"text": "restored formula"}
    assert tool_efficiency(rec, **policy("page_edit", 1)).ok
    rec["turns"][0]["tools"][4]["ok"] = True
    assert not tool_efficiency(rec, **policy("page_edit", 1)).ok


def test_review_reopen_requires_failed_open_and_successful_intervening_cards():
    rec = record("open_review", "make_cards", "open_review", failed=(0,))
    assert tool_efficiency(rec, **policy("quiz", 1)).ok
    rec["turns"][0]["tools"][1]["ok"] = False
    assert not tool_efficiency(rec, **policy("quiz", 1)).ok
    rec["turns"][0]["tools"][1]["ok"] = True
    rec["turns"][0]["tools"][0]["ok"] = True
    assert not tool_efficiency(rec, **policy("quiz", 1)).ok


def test_path_list_then_detail_are_distinct_necessary_queries():
    rec = record("load_skill", "read_ref", "read_path", "read_path", "postpone", reference="edit-wiki/path")
    rec["turns"][0]["tools"][3]["args"] = {"path_id": "path1"}
    assert tool_efficiency(rec, **policy("path_edit", 1)).ok


def test_multi_turn_budget_requires_complete_record_and_counts_every_answer():
    budget = policy("remember", 2)
    rec = record("remember_about_me")
    assert tool_efficiency(rec, **budget).undecided
    rec["turns"] += record()["turns"]
    rec["assistant_model_rounds"] = 3
    assert tool_efficiency(rec, **budget).ok
    rec["assistant_model_rounds"] = 1
    assert tool_efficiency(rec, **budget).undecided


def test_missing_tool_objects_are_unknown_not_an_empty_call_list():
    rec = record()
    rec["turns"][0]["tools"] = [None]
    assert tool_efficiency(rec, **policy("explain", 1)).undecided


def test_profiles_expand_to_fresh_arguments_without_mutating_other_cases():
    first = policy("new_goal", 2)
    first["tool_limits"]["new_goal"] = 99
    assert policy("new_goal", 1)["tool_limits"]["new_goal"] == 1
