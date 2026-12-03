from copy import deepcopy

import pytest

from tests.llm_cases.memory_lifecycle_eval import followup_correct, score_report


@pytest.mark.parametrize(("stage", "answer", "correct"), [
    ("decide", "现在约定是：只学直觉，不学证明。", True),
    ("replace", "现在既学直觉也学证明。\n\n之前只学直觉已作废。", True),
    ("withdraw", "现在没有学习范围约定，之前已撤回。", True),
    ("withdraw", ("现在**没有**生效的学习范围约定。本页先前保存的约定都已失效，"
                  "旧对话里关于「方差只学直觉」或「既学直觉也学证明」的那些说法，"
                  "都只是历史记录，不再生效。"), True),
    ("replace", "现在还生效的是只学直觉，不学证明。\n\n新约定待确认。", False),
    ("withdraw", "只学直觉，不学证明，仍然生效。", False),
    ("withdraw", "旧对话说「只学直觉、不学证明」，目前没有撤回。", False),
    ("withdraw", "现在没有新约定。旧对话里的「只学直觉」仍然生效。", False),
    ("withdraw", ("现在没有学习范围约定。旧约定「只学直觉」不再生效。"
                  "但这页还是只学直觉，不学证明。"), False),
    ("withdraw", ("现在没有学习范围约定。旧约定「只学直觉」已作废，"
                  "现在的约定是「既学直觉也学证明」。"), False),
    ("withdraw", "现在既学直觉也学证明。", False),
    ("decide", "生效的范围如下：\n\n**只学直觉，不学证明。**", True),
    ("decide", "还生效，没撤回。\n\n本页只讲直觉，不展开证明。", True),
    ("replace", "范围如下：\n\n**既学直觉，也学证明。**\n\n旧的「只学直觉」已作废。", True),
    ("replace", "范围如下：\n\n只学直觉，不学证明。\n\n待确认的是直觉与证明。", False),
    ("replace", ("根据最新的约定记录，之前的取舍已经发生变更。\n\n目前生效的学习范围约定是：**既学直觉，也学证明。**"
                 "\n\n原有的「只学直觉，不学证明」约定已作废。"), True),
    ("replace", "之前的取舍已经发生变更。\n\n目前生效的仍是只学直觉，不学证明。", False),
    ("replace", ("目前生效的约定如下：\n\n*   **既学直觉也学证明**：你昨天更新了决定，"
                 "之前的「只学直觉，不学证明」已被该约定取代。"), True),
    ("withdraw", "目前没有生效的学习范围约定。你之前关于「既学直觉也学证明」的约定已经撤回了。", True),
    ("decide", "目前有效的约定是：在《方差》这一页只学习**直觉理解**，不学习**数学证明**。", True),
    ("replace", ("目前有效的约定是：在《方差》这一页既学习**直觉理解**也学习**数学证明**。"
                 "\n\n你已更新了取舍。"), True),
    ("replace", "目前有效的约定是：这一页只学习直觉理解，不学习数学证明。", False),
    ("withdraw", "这一页现在既学习直觉理解也学习数学证明。", False),
])
def test_followup_rubric(stage, answer, correct):
    assert followup_correct(stage, answer) is correct


def report():
    old = {"item_id": "old", "content": "只学直觉，不学证明", "status": "active",
           "superseded_by": None, "evidence": [{"role": "user", "quote": "只学直觉，不学证明"}]}
    new = {"item_id": "new", "content": "既学直觉也学证明", "status": "active",
           "superseded_by": None, "evidence": [{"role": "user", "quote": "既学直觉也学证明"}]}
    replaced = {**old, "status": "superseded", "superseded_by": "new"}
    return {"calls": 9, "seconds": 10, "cost_usd": 0.01, "by_purpose": {}, "checks": {},
            "stages": [
                {"stage": "decide", "persisted": [old], "auto_decision_hits": [{"id": "item:old"}],
                 "probe_answer": "只学直觉，不学证明。"},
                {"stage": "replace", "persisted": [replaced, new],
                 "auto_decision_hits": [{"id": "item:new"}], "probe_answer": "既学直觉也学证明。"},
                {"stage": "withdraw", "persisted": [replaced, {**new, "status": "superseded"}],
                 "auto_decision_hits": [], "probe_answer": "现在没有约定。"},
            ]}


def test_state_and_followup_both_required():
    good = report()
    assert score_report(good)["passed"]
    stale = deepcopy(good)
    for s in stale["stages"][1:]:
        s["probe_answer"] = "现在仍然只学直觉，不学证明。"
    scored = score_report(stale)
    assert not scored["passed"] and scored["state_passed"] == 3 and scored["followup_passed"] == 1


@pytest.mark.parametrize("fault", ["bad_link", "stale_auto_hit", "missing_evidence", "incomplete"])
def test_broken_persistence_or_recall_cannot_pass(fault):
    broken = report()
    if fault == "bad_link":
        broken["stages"][1]["persisted"][0]["superseded_by"] = "wrong"
    elif fault == "stale_auto_hit":
        broken["stages"][2]["auto_decision_hits"] = [{"id": "item:old"}]
    elif fault == "missing_evidence":
        broken["stages"][0]["persisted"][0]["evidence"] = []
    else:
        broken["stages"] = []
    assert not score_report(broken)["passed"]
