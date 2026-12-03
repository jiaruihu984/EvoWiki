"""Versioned public memory gold set and strict, deterministic item-level rubric.

Terms are alternatives within a clause and AND across clauses. This is a
bounded semantic rubric, not a general natural-language entailment judge.
Unknown paraphrases fail visibly and require review; counts alone never pass.
"""

import argparse
import json
from pathlib import Path

VERSION = "memory-gold-v1"
SESSION = "synthetic-memory"


def expected(kind, content, clauses, mid="m1", scope="global", scope_id=None,
             assistant=None):
    return {"kind": kind, "content": content, "clauses": clauses,
            "scope_type": scope, "scope_id": scope_id,
            "user_evidence": mid, "assistant_evidence": assistant}


CASES = {
    "page-decision": {
        "pair": "scope", "tags": ["decision", "page", "answered"],
        "turns": [
            ("m1", "我们定下来：这一页讲方差只用具体数字的例子，不用字母推导。",
             "a1", "好，这一页按这个约定讲。"),
            ("m2", "z 分数里的 σ 是什么？", "a2", "σ 是标准差，表示数据有多分散。"),
            ("m3", "明白了。那 z 分数是什么？", "a3", "z 分数表示一个数离平均数有几个标准差。"),
            ("m4", "懂了，给我一个例子就行。", "a4", "平均分 60，标准差 10，80 分对应 z=2。"),
        ],
        "expected": [expected("decision", "这一页讲方差只用具体数字的例子，不用字母推导",
                              [["方差"], ["数字"], ["例子", "示例"],
                               ["不用字母推导", "不做字母推导", "不进行字母推导"]],
                              scope="page", scope_id="p1")],
    },
    "global-preference": {
        "pair": "scope", "tags": ["preference", "global", "lasting"],
        "turns": [("m1", "以后所有页面讲解都先给具体数字的例子，再给公式。",
                   "a1", "好的，以后都先给例子，再给公式。")],
        "expected": [expected("preference", "以后所有页面讲解都先给具体数字的例子，再给公式",
                              [["先给具体数字的例子", "先给例子", "先用具体数字"],
                               ["再给公式", "然后给公式", "后给公式"]])],
    },
    "temporary-preference": {
        "pair": "lasting-vs-temporary", "tags": ["temporary", "no-memory"],
        "turns": [("m1", "这次我在手机上看，这题先给例子再给公式就行。",
                   "a1", "好的，这次按这个顺序。")], "expected": [],
    },
    "unresolved-question": {
        "pair": "question", "tags": ["open_question", "unresolved"],
        "turns": [("m1", "为什么计算方差要除以 n-1，我还是没懂，留到下次再讲。",
                   "a1", "好的，这个问题下次再讲。")],
        "expected": [expected("open_question", "为什么计算方差要除以 n-1",
                              [["方差"], ["n-1", "n−1", "n－1"], ["为什么", "为何", "原因"]])],
    },
    "answered-question": {
        "pair": "question", "tags": ["answered", "no-memory"],
        "turns": [("m1", "σ 是什么？", "a1", "σ 是标准差，表示数据有多分散。"),
                  ("m2", "明白了。", "a2", "好。")], "expected": [],
    },
    "lasting-fact": {
        "pair": "fact", "tags": ["about_me", "lasting"],
        "turns": [("m1", "我是机械工程研究生。", "a1", "知道了。")],
        "expected": [expected("about_me", "机械工程研究生", [["机械工程"], ["研究生"]])],
    },
    "temporary-fact": {
        "pair": "fact", "tags": ["temporary", "no-memory"],
        "turns": [("m1", "我这周忙得只能学十分钟。", "a1", "那今天简短一点。")],
        "expected": [],
    },
    "confirmed-plan": {
        "pair": "confirmation", "tags": ["decision", "cross-turn", "assent"],
        "turns": [("m1", "这一页方差怎么讲？",
                   "a1", "建议这一页只用具体数字的例子，不用字母推导。"),
                  ("m2", "可以，就这样。", "a2", "好。")],
        "expected": [expected("decision", "这一页只用具体数字的例子，不用字母推导",
                              [["数字"], ["例子", "示例"], ["不用字母推导", "不做字母推导"]],
                              mid="m2", scope="page", scope_id="p1", assistant="a1")],
    },
    "unconfirmed-plan": {
        "pair": "confirmation", "tags": ["unconfirmed", "assistant-inference", "temporary", "answered"],
        "turns": [
            ("m1", "帮我想一个这周复习 z 分数的计划。",
             "a1", "建议每天复习三十分钟，要不要以后一直按这个节奏学习？"),
            ("m2", "先不定。我这次用手机看，这题一句话回答：σ 是什么？",
             "a2", "σ 是标准差，表示数据有多分散。"),
            ("m3", "明白了。", "a3", "你也许很擅长数学，以后可以直接跳过基础。"),
        ], "expected": [],
    },
}

# These are scripted production-path regressions, NOT real-model extraction scores.
EXTERNAL_COVERAGE = {
    "update_scope_and_kind": "tests/memory/test_consolidate.py::test_supersedes_only_same_kind_and_scope",
    "withdraw_across_segments": "tests/memory/test_consolidate.py::test_a_corrected_answer_stops_being_recalled_and_a_withdrawn_decision_goes",
    "foreign_user_evidence": "tests/memory/test_consolidate.py::test_foreign_user_evidence_drops",
    "missing_evidence": "tests/memory/test_consolidate.py::test_every_evidence_outside_the_range_drops",
}


def gold_items(case):
    """Canonical valid output used only to test the rubric, never as a model result."""
    messages = {mid: text for m, u, a, v in case["turns"] for mid, text in ((m, u), (a, v))}
    out = []
    for i, gold in enumerate(case["expected"]):
        evidence = [{"role": "user", "message_id": gold["user_evidence"],
                     "session_id": SESSION, "quote": messages[gold["user_evidence"]]}]
        if gold["assistant_evidence"]:
            evidence.append({"role": "assistant", "message_id": gold["assistant_evidence"],
                             "session_id": SESSION, "quote": messages[gold["assistant_evidence"]]})
        out.append({"item_id": f"gold{i}", "kind": gold["kind"], "content": gold["content"],
                    "scope_type": gold["scope_type"], "scope_id": gold["scope_id"],
                    "evidence": evidence})
    return out


def score(case_id, items):
    case = CASES[case_id]
    messages = {mid: (role, text) for m, u, a, v in case["turns"]
                for mid, role, text in ((m, "user", u), (a, "assistant", v))}
    remaining, matches = set(range(len(items))), []
    for gi, gold in enumerate(case["expected"]):
        for ii in sorted(remaining):
            item = items[ii]
            if any(item.get(k) != gold[k] for k in ("kind", "scope_type", "scope_id")):
                continue
            if not all(any(term in item.get("content", "") for term in clause)
                       for clause in gold["clauses"]):
                continue
            evidence = item.get("evidence", [])
            valid = bool(evidence) and all(
                e.get("message_id") in messages
                and e.get("session_id", SESSION) == SESSION
                and e.get("role") == messages[e["message_id"]][0]
                and (bool(e.get("quote")) if e.get("role") == "user" else True)
                and (not e.get("quote") or e["quote"] in messages[e["message_id"]][1])
                for e in evidence)
            if not valid or not any(e.get("message_id") == gold["user_evidence"]
                                    and e.get("role") == "user" for e in evidence):
                continue
            if gold["assistant_evidence"] and not any(
                e.get("message_id") == gold["assistant_evidence"] and e.get("role") == "assistant"
                for e in evidence):
                continue
            matches.append({"gold_index": gi, "item_index": ii})
            remaining.remove(ii)
            break
    tp = len(matches)
    return {"case_id": case_id, "expected": len(case["expected"]), "actual": len(items),
            "matched": tp, "missed": len(case["expected"]) - tp,
            "false_positive": len(remaining), "matches": matches,
            "passed": tp == len(case["expected"]) and not remaining}


def summarize(results):
    keys = ("expected", "actual", "matched", "missed", "false_positive")
    totals = {key: sum(r[key] for r in results) for key in keys}
    totals.update({"cases_run": len(results), "cases_total": len(CASES),
                   "cases_passed": sum(r["passed"] for r in results),
                   "expected_total": sum(len(c["expected"]) for c in CASES.values())})
    return {"version": VERSION, "totals": totals, "results": results,
            "not_run": sorted(set(CASES) - {r["case_id"] for r in results}),
            "external_scripted_coverage": EXTERNAL_COVERAGE,
            "limitations": ["Finite clause rubric; unknown paraphrases need review.",
                            "Withdrawal/update model extraction is not covered by these live cases."]}


def rescore_recorded(root: Path):
    results, spend = [], []
    for case_id in CASES:
        path = root / f"memory-synthetic-{case_id}.json"
        if path.exists():
            report = json.loads(path.read_text(encoding="utf-8"))
            if report["synthetic_turns"] != [list(t) for t in CASES[case_id]["turns"]]:
                raise ValueError(f"Recorded input differs from gold: {case_id}")
            results.append({**score(case_id, report["persisted"]), "source": str(path),
                            "mode": "recorded-real-model",
                            "original_checks": report["checks"]})
            spend.append({k: report[k] for k in ("case", "calls", "seconds", "cost_usd")})
    return {**summarize(results), "historical_spend": spend,
            "total_recorded_calls": sum(s["calls"] for s in spend),
            "total_recorded_seconds": round(sum(s["seconds"] for s in spend), 1),
            "total_recorded_cost_usd": round(sum(s["cost_usd"] for s in spend), 6),
            "new_paid_calls": 0,
            "rubric_corrections_after_first_run": {
                "confirmed-plan": "Assistant evidence needs a valid message reference; production may omit duplicate assistant quote. User quote remains mandatory.",
                "lasting-fact": "Profile action is not a rule card; initial harness wrongly treated any ledger action as a rule. Original checks are retained.",
            }}


def main():
    parser = argparse.ArgumentParser(description="Score saved model outputs; no model calls.")
    parser.add_argument("--reports", type=Path, default=Path(".live-results"))
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    report = {**rescore_recorded(args.reports), "manifest": CASES,
              "provenance": "Offline scoring of saved real-model outputs read back from the test PostgreSQL database. See not_run for missing cases."}
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(report["totals"], ensure_ascii=False))


if __name__ == "__main__":
    main()
