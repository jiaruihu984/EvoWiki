"""Native writing effort and its budgets can be audited without a model call."""

from copy import deepcopy

import pytest

from tests.llm_cases.evalset.graders import writer_efficiency
from tests.llm_cases.evalset.writer_efficiency import writer_observations


def trail():
    return {"runs": [{"run_id": "writer", "agent": "deep.write", "finished_at": "done", "error": None,
                      "steps": [{"kind": "model", "call_id": "c1", "purpose": "deep.write"},
                                {"kind": "tool", "name": "write_section", "args": {}, "result": {}},
                                {"kind": "model", "call_id": "c2", "purpose": "deep.write"},
                                {"kind": "tool", "name": "finish", "args": {}, "result": {}},
                                {"kind": "model", "call_id": "c4", "purpose": "deep.visual", "via": "gateway"}]},
                     {"run_id": "practice", "agent": "deep.practice", "finished_at": "done", "steps": []}],
            "llm_calls": [{"id": "c1", "purpose": "deep.write", "run_id": "writer", "served_from": None},
                          {"id": "c2", "purpose": "deep.write", "run_id": "writer", "served_from": "old"},
                          {"id": "c3", "purpose": "deep.write", "run_id": "practice"},
                          {"id": "c4", "purpose": "deep.visual", "run_id": "writer"}]}


def record():
    return {"writer_effort": writer_observations(trail()), "steps": [{"organize": "p1"}],
            "before": {"pages": {}}, "after": {"pages": {"p1": {"sections": [{}, {}, {}]}}}}


def check(rec):
    return writer_efficiency(rec, per_section_calls=4, fixed_calls=12, extra_model_rounds=3,
                             rationale="按每节初写、一次修订、图示、检查，加计划及完成预算")


def test_native_writer_rounds_include_replays_and_exclude_practice_and_visual():
    effort = writer_observations(trail())
    assert effort["complete"] and effort["model_rounds"] == 2 and effort["replayed_rounds"] == 1
    assert [tool["name"] for tool in effort["tools"]] == ["write_section", "finish"]
    assert check(record()).ok


@pytest.mark.parametrize("fault", ["missing_runs", "missing_calls", "unfinished", "missing_model",
                                   "missing_result", "missing_tool", "missing_native_step"])
def test_incomplete_native_writer_evidence_is_not_zero_cost_success(fault):
    data = trail()
    if fault == "missing_runs":
        data.pop("runs")
    elif fault == "missing_calls":
        data.pop("llm_calls")
    elif fault == "unfinished":
        data["runs"][0]["finished_at"] = None
    elif fault == "missing_model":
        data["llm_calls"] = data["llm_calls"][1:]
    elif fault == "missing_result":
        data["runs"][0]["steps"][1].pop("result")
    elif fault == "missing_tool":
        data["runs"][0]["steps"] = [s for s in data["runs"][0]["steps"] if s["kind"] != "tool"]
    elif fault == "missing_native_step":
        data["runs"][0]["steps"] = data["runs"][0]["steps"][2:]
    effort = writer_observations(data)
    assert not effort["complete"]
    rec = record()
    rec["writer_effort"] = effort
    assert check(rec).undecided


def test_short_writer_path_can_still_exceed_model_round_budget():
    rec = record()
    rec["writer_effort"]["model_rounds"] = 28  # 3 sections * 4 + 12 + 3 = 27
    assert not check(rec).ok
    rec["writer_effort"]["model_rounds"] = 27
    assert check(rec).ok


def test_writer_call_budget_grows_with_written_sections():
    rec = record()
    rec["writer_effort"]["tools"] += deepcopy(rec["writer_effort"]["tools"][:1]) * 23
    assert not check(rec).ok  # 25 calls, three sections allow 24
    rec["after"]["pages"]["p1"]["sections"].append({})
    assert check(rec).ok


@pytest.mark.parametrize("reference", ["interaction", "write-page/interaction.md", "evoui/quiz"])
def test_writer_reference_names_match_production_contract(reference):
    rec = record()
    rec["writer_effort"]["tools"].insert(0, {"name": "read_ref", "args": {"names": [reference]}})
    assert check(rec).ok


@pytest.mark.parametrize("tool", [{"name": "read_ref", "args": {"path": "edit-wiki/pages"}},
                                  {"name": "read_ref", "args": {"names": ["edit-wiki/graph"]}},
                                  {"name": "unrelated_tool", "args": {}}])
def test_writer_rejects_unrelated_tools_or_assistant_reference_contract(tool):
    rec = record()
    rec["writer_effort"]["tools"].append(tool)
    assert not check(rec).ok


def test_missing_written_page_is_undecided():
    rec = record()
    rec["after"]["pages"] = {}
    assert check(rec).undecided


def test_failed_finish_does_not_count_as_completed_page():
    rec = record()
    rec["writer_effort"]["tools"][-1]["ok"] = False
    assert not check(rec).ok


def test_gateway_visual_subcalls_and_recorded_failures_do_not_inflate_writer_rounds():
    data = trail()
    data["runs"][0]["steps"] += [
        {"kind": "model", "call_id": "c4", "purpose": "deep.visual", "via": "gateway"},
        {"kind": "model", "call_id": None, "purpose": "deep.scene", "via": "gateway", "error": "HTTP 400"}]
    effort = writer_observations(data)
    assert effort["complete"] and effort["model_rounds"] == 2 and effort["subcall_rounds"] == 1
    assert effort["subcall_errors"] == [{"purpose": "deep.scene", "error": "HTTP 400"}]


@pytest.mark.parametrize("fault", ["wrong_purpose", "missing_call", "missing_failure", "missing_purpose"])
def test_subcall_integrity_still_requires_same_purpose_call_or_explicit_failure(fault):
    data = trail()
    step = {"kind": "model", "call_id": "c4", "purpose": "deep.visual", "via": "gateway"}
    if fault == "wrong_purpose":
        step["purpose"] = "deep.scene"
    elif fault == "missing_call":
        step["call_id"] = "missing"
    elif fault == "missing_failure":
        step["call_id"] = None
    elif fault == "missing_purpose":
        step.pop("purpose")
    data["runs"][0]["steps"].append(step)
    assert not writer_observations(data)["complete"]


def test_successful_subcall_without_native_step_is_incomplete():
    data = trail()
    data["runs"][0]["steps"] = data["runs"][0]["steps"][:-1]
    assert not writer_observations(data)["complete"]
