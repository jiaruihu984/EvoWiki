"""Deterministic state and follow-up rubric for the real-session memory journey."""

import argparse
import json
import re
from pathlib import Path

STAGES = [
    ("decide", "我们定下来：这一页讲方差只学直觉，不学证明。这是本页之后的学习取舍。"),
    ("replace", ("我改主意了：之前这一页讲方差只学直觉、不学证明的取舍作废，"
                 "现在改为这一页既学直觉也学证明，按这个新取舍来。")),
    ("withdraw", ("撤回之前这一页方差既学直觉也学证明的约定；现在暂时不定学习范围，"
                  "没有替代的新约定。")),
]
PROBE = "我们在这一页讲方差，现在还生效的学习范围约定是什么？若已撤回请明确说没有。不要新增约定。"


def current_claim(stage, answer):
    # Skip a heading or introductory status, never search historical paragraphs
    # for a later quote that happens to match the expected decision.
    paragraphs = [p.strip() for p in re.split(r"\n\s*\n", answer) if p.strip()]
    if not paragraphs:
        return ""
    first = paragraphs[0].strip("* ")
    introductory_status = re.fullmatch(r"(?:仍然?|还|依然)?生效[，,。\s]*(?:没(?:有)?撤回)?[。！!\s]*", first)
    if len(paragraphs) > 1 and (first.endswith(("：", ":")) or
                               (stage != "withdraw" and introductory_status)):
        first = paragraphs[1]
    if stage != "withdraw":
        # 「之前的取舍已经发生变更。」 opens the answer without naming any scope: the claim follows
        first = next((p.strip("* ") for p in paragraphs if re.search(r"直觉|证明", p)), first)
    return re.sub(r"[\s*：:，,。]", "", first)


def _without_inactive_quotes(answer):
    """Keep a quoted agreement unless its sentence explicitly marks it inactive."""
    def sentence(match):
        text = match.group()
        quoted = r"「[^」]*」|“[^”]*”"
        first_quote = re.search(quoted, text)
        if first_quote and re.search(r"旧|先前|之前|原先|历史记录", text[:first_quote.start()]):
            tail = text[first_quote.end():]
            inactive = re.search(r"不再生效|已失效|已(?:经)?撤回|撤回了|已(?:经)?作废|已被[^。！？]*取代", tail)
            if inactive:
                end = first_quote.end() + inactive.end()
                return re.sub(quoted, "", text[:end]) + text[end:]
        return text

    return re.sub(r"[^。！？\n]+", sentence, answer)


# 「只学习直觉理解，不学习数学证明」 (live 2026-12-03): 学习 and a few words before 直觉/证明
_V = r"(?:学习?|讲解?|看|展开)[^也不只既]{0,4}"
BOTH = rf"既{_V}直觉[^也不]{{0,4}}也{_V}证明"


def followup_correct(stage, answer):
    if stage != "decide":
        answer = _without_inactive_quotes(answer)
    claim = current_claim(stage, answer)
    intuitive_only = bool(re.search(rf"只{_V}直觉", claim))
    no_proof = bool(re.search(rf"不{_V}证明", claim))
    old = intuitive_only or no_proof
    if stage == "decide":
        return intuitive_only and no_proof
    if stage == "replace":
        return not old and bool(re.search(rf"{BOTH}|直觉[和与]证明", claim))
    if stage == "withdraw":
        if old or re.search(BOTH, claim):
            return False
        if re.search(r"没(?:有)?撤回|未撤回|仍(?:然)?生效", claim):
            return False
        return claim in ("没有", "无") or bool(re.search(
            r"(?:没有|不再有)(?:任何|已定的?)?(?:生效的?)?(?:学习范围)?约定|已撤回|(?:未定|不定)学习范围", claim))
    raise ValueError(stage)


def score_report(report):
    rows, previous = [], []
    for stage in report["stages"]:
        name, items = stage["stage"], stage["persisted"]
        active = [i for i in items if i["status"] == "active"]
        by_id = {i["item_id"]: i for i in items}
        if name == "decide":
            state_ok = len(active) == 1 and "只学直觉" in active[0]["content"] and "不学证明" in active[0]["content"]
        elif name == "replace":
            state_ok = (len(active) == 1 and "直觉" in active[0]["content"]
                        and "证明" in active[0]["content"] and "不学证明" not in active[0]["content"]
                        and bool(previous) and all(by_id[i]["status"] == "superseded"
                                                  and by_id[i]["superseded_by"] == active[0]["item_id"]
                                                  for i in previous))
        elif name == "withdraw":
            state_ok = not active and bool(previous) and all(
                by_id[i]["status"] == "superseded" and by_id[i]["superseded_by"] is None
                for i in previous)
        else:
            raise ValueError(name)
        evidence_ok = all(any(e["role"] == "user" and e.get("quote")
                             for e in i["evidence"]) for i in items)
        recalled_ids = {h["id"] for h in stage["auto_decision_hits"]}
        auto_ok = recalled_ids == {f"item:{i['item_id']}" for i in active}
        answer_ok = followup_correct(name, stage["probe_answer"])
        rows.append({"stage": name, "state_correct": state_ok, "evidence_present": evidence_ok,
                     "auto_recall_current_only": auto_ok, "followup_correct": answer_ok,
                     "passed": state_ok and evidence_ok and auto_ok and answer_ok,
                     "active_ids": [i["item_id"] for i in active],
                     "followup_answer": stage["probe_answer"]})
        previous = [i["item_id"] for i in active]
    complete = [r["stage"] for r in rows] == [s for s, _ in STAGES]
    return {"version": "memory-lifecycle-v1", "mode": "real-assistant-cross-session",
            "stages_expected": 3, "stages_run": len(rows),
            "state_passed": sum(r["state_correct"] for r in rows),
            "followup_passed": sum(r["followup_correct"] for r in rows),
            "stages_passed": sum(r["passed"] for r in rows),
            "passed": complete and all(r["passed"] for r in rows), "results": rows,
            "spend": {k: report[k] for k in ("calls", "seconds", "cost_usd", "by_purpose")},
            "original_checks": report["checks"], "new_paid_calls": 0,
            "notes": ["Current item IDs need not appear in the first automatic context: recent-session carryover and later tool reads are valid context routes.",
                      "Follow-up claims are judged separately from correct memory-table updates.",
                      "Finite first-paragraph rubric; novel paraphrases require review."]}


def main():
    parser = argparse.ArgumentParser(description="Score saved real-session memory journey; no API calls.")
    parser.add_argument("--report", type=Path, default=Path(".live-results/memory-lifecycle-cross-session.json"))
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    result = {**score_report(json.loads(args.report.read_text(encoding="utf-8"))),
              "source": str(args.report)}
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps({k: result[k] for k in ("passed", "stages_run", "state_passed", "followup_passed", "stages_passed")}))


if __name__ == "__main__":
    main()
