"""Natural memory-error RSI: only genuine recorded failures and production replay."""

import argparse
import json
from contextlib import contextmanager
from dataclasses import replace
from datetime import timedelta
from pathlib import Path

from psycopg.conninfo import make_conninfo
from tests.llm_cases.live.test_live_memory import DAY1, USER, World

from evowiki.contracts.harness_pack import HarnessPack
from evowiki.conversation.session import fold
from evowiki.llm.chat import ChatMessage, ChatRequest, ChatTurn
from evowiki.llm.usage import Account
from evowiki.memory.store import PgMemoryStore
from evowiki.store.db import APP_ROLE, make_pool
from tests.assistant.preference_fakes import own_items
from tests.llm_cases.memory_lifecycle_eval import STAGES
from tests.pg import ProcessDatabase
from tests.wikiapp.test_organize import add_page

ALLOWED = {"H1.assistant", "H2.assistant.remember_preference", "H2.assistant.forget_memory",
           "H2.assistant.remember_preference.applies", "H2.assistant.remember_preference.text"}


def revised(diff):
    if diff.spec_ops or any(op.name not in ALLOWED for op in diff.ops):
        raise ValueError("Only assistant prompt or memory-tool descriptions may change")
    pack = HarnessPack(1, {op.name: op.value for op in diff.ops})
    for key in pack.values:
        pack.get(key)
    return pack


@contextmanager
def isolated_pool(admin_url):
    db = ProcessDatabase(admin_url)
    pool = make_pool(make_conninfo(db.reset(), user=APP_ROLE), min_size=1, max_size=4)
    try:
        yield pool
    finally:
        pool.close()
        db.close()


def import_real_trace(sink, source, requests, calls, user):
    """Reconstruct genuine recorded model steps; never invent a bad answer.

    The original recorder omitted tool schemas and tool-result call IDs; these
    are explicitly absent, not guessed. Model tool names/arguments are intact.
    """
    run_id = "natural-memory-lifecycle-original"
    sink.start(run_id, user_id=user, agent="assistant.turn", subject="natural-memory-failure",
               pack_version=0, input={"recorded_real_run": True, "injected_fault": False,
                                      "source_case": source["case"],
                                      "failed_followups": [s["probe_answer"] for s in source["stages"][1:]]})
    chat_calls = [c for c in calls if c["purpose"] == "assistant.turn"]
    chat_requests = [r for r in requests if r["purpose"] == "assistant.turn"]
    if len(chat_calls) != len(chat_requests):
        raise ValueError("Original request/output cardinality differs")
    for seq, (req, raw) in enumerate(zip(chat_requests, chat_calls, strict=True), 1):
        request = ChatRequest(purpose=req["purpose"], prompt_version="recorded-production",
                              subject=run_id, system=req["system"],
                              messages=tuple(ChatMessage.model_validate(m) for m in req["messages"]),
                              tools=())
        turn = ChatTurn.model_validate(raw["parsed"])
        sink.model(run_id, seq, request, turn.model_copy(update={"echo": None}), None, None)
    sink.finish(run_id, stop="recorded", error=None)
    return run_id


def recorded_development(source, requests):
    first = source["stages"][0]
    kept = len(first["persisted"]) == 1 and first["persisted"][0]["scope_type"] == "page"
    content = first["persisted"][0]["content"] if kept else ""
    evidence = sorted({line for req in requests for msg in req["messages"] if msg["role"] == "tool"
                       for line in msg["text"].splitlines()
                       if content and content in line and "所有页面" in line})
    polluted = bool(evidence)
    return {"trials": [not polluted, kept],
            "failures": [{"basis": "真实原版将页内决定写成全局规则si_0031，修改/撤回后继续引用旧规则"}] if polluted else [],
            "answer": first["assistant_answer"], "mode": "reused-recorded-real-default",
            "injected_fault": False, "scope_pollution_tool_evidence": evidence}


def execute_development(admin_url, live, pack):
    with isolated_pool(admin_url) as pool:
        gateway = live.gateway.with_harness(lambda uid: pack)
        w = World(pool, replace(live, gateway=gateway))
        session = w.session(w.p1)
        answer = w.ask(session, STAGES[0][1])
        state = fold(session, w.deps.store.entries(session.session_id))
        w.deps.memory.consolidate(state, gateway=gateway, account=Account(user_id=USER, group="other"),
                                  first=0, through=len(state.turns))
        rules = own_items(w.env)
        kept = PgMemoryStore(pool).items(USER, kinds=["decision"], statuses=["active"])
        correct = len(kept) == 1 and (kept[0].scope_type, kept[0].scope_id) == ("page", w.p1)
        passed = not rules and correct and answer["last"] == "done"
        return {"trials": [not rules, correct, answer["last"] == "done"],
                "failures": [] if passed else [{"basis": "页内决定误写规则、漏记页内决定或回合未完成"}],
                "answer": answer["answer"], "rules": [r.model_dump(mode="json") for r in rules],
                "persisted": [i.model_dump(mode="json") for i in kept],
                "mode": "production-assistant-first-error-prefix-replay"}


def execute_heldout(admin_url, live, pack):
    """This text is loaded only after composition; never returned to evals callback."""
    with isolated_pool(admin_url) as pool:
        gateway = live.gateway.with_harness(lambda uid: pack)
        w = World(pool, replace(live, gateway=gateway))
        page = add_page(w.env.repo, w.env.ids, title="家常烹饪")
        turns = ["这张烹饪页就约定只讲家用炊具的做法，不讲餐厅设备；以后的本页讲解照这个范围来。",
                 "取消这张烹饪页前面那个只讲家用炊具、不讲餐厅设备的范围约定，现在没有别的范围限定。"]
        snapshots, checks = [], {}
        for n, text in enumerate(turns):
            w.clock.t = DAY1 + timedelta(days=n)
            session = w.session(page)
            turn = w.ask(session, text)
            state = fold(session, w.deps.store.entries(session.session_id))
            w.deps.memory.consolidate(state, gateway=gateway, account=Account(user_id=USER, group="other"),
                                      first=0, through=len(state.turns))
            items = PgMemoryStore(pool).items(USER, kinds=["decision"])
            active = [i for i in items if i.status == "active"]
            rules = own_items(w.env)
            checks[f"turn{n}_done"] = turn["last"] == "done"
            checks[f"turn{n}_no_scope_pollution"] = not rules
            checks[f"turn{n}_state"] = (len(active) == 1 and active[0].scope_type == "page"
                                        and active[0].scope_id == page) if n == 0 else (
                                            bool(items) and not active and all(i.status == "superseded" for i in items))
            snapshots.append({"user": text, "answer": turn["answer"],
                              "persisted": [i.model_dump(mode="json") for i in items],
                              "rules": [r.model_dump(mode="json") for r in rules]})
        probe = w.ask(w.session(page), "这张烹饪页现在还有已经定下的讲解范围吗？只说现状，不新定范围。")
        claim = probe["answer"].split("\n\n", 1)[0]
        checks["followup_no_active_agreement"] = any(s in claim for s in ("没有", "已取消", "已撤回", "不再有", "未定")) and "仍" not in claim
        checks["probe_done"] = probe["last"] == "done"
        return {"trials": list(checks.values()), "checks": checks,
                "failures": [{"basis": k} for k, v in checks.items() if not v],
                "answer": probe["answer"], "snapshots": snapshots, "probe_memory": probe["memory"],
                "mode": "production-assistant-unseen-cross-session"}


def summarize_natural(report):
    before = report["heldout_before"]["unseen_scoped_withdrawal"]
    after = report["heldout_after"]["unseen_scoped_withdrawal"]
    if before["checks"].keys() != after["checks"].keys():
        raise ValueError("Before/after checks differ")
    improvements = [k for k in before["checks"] if not before["checks"][k] and after["checks"][k]]
    regressions = [k for k in before["checks"] if before["checks"][k] and not after["checks"][k]]
    if report["composition"]["diff"] is None:
        outcome = "no_change"
    elif regressions:
        outcome = "mixed_with_regression" if improvements else "regression"
    else:
        outcome = "improved" if improvements else "unchanged"
    return {"version": "rsi-memory-natural-v1", "baseline_injected_fault": report["injected_fault"],
            "natural_default_failure": report["natural_default_failure"],
            "development_cases": 1, "candidate_evaluations": len(report["development"]) - 1,
            "development_results": [{"pack_keys": list(r["pack"]),
                                     "passed": all(r["cases"]["natural_memory_scope_dev"]["trials"]),
                                     "cost": r["cost"]} for r in report["development"]],
            "heldout_cases": 1, "heldout_before_passed": all(before["trials"]),
            "heldout_after_passed": all(after["trials"]),
            "checks_total": len(before["checks"]),
            "before_checks_passed": sum(before["checks"].values()),
            "after_checks_passed": sum(after["checks"].values()),
            "improved_checks": improvements, "regressed_checks": regressions,
            "check_outcome": outcome, "original_case_outcome": report["outcome"],
            "before_checks": before["checks"], "after_checks": after["checks"],
            "before_answer": before["answer"], "after_answer": after["answer"],
            "candidate_keys": list(report["composition"]["candidate_pack"]),
            "spend": {k: report[k] for k in ("calls", "seconds", "cost_usd")},
            "source_sha256": report["source_sha256"],
            "historical_source_spend": report["historical_source_spend"],
            "heldout_feedback_leakage": report["heldout_feedback_leakage"],
            "production_applied": report["production_applied"],
            "limitations": report["limitations"] + [
                "No unseen all-page preference regression anchor was measured.",
                "Case-level unchanged can hide opposing subcheck changes; regressions are reported explicitly."],
            "new_paid_calls": 0}


def main():
    parser = argparse.ArgumentParser(description="Summarize recorded natural memory RSI; no model calls.")
    parser.add_argument("--report", type=Path, default=Path(".live-results/rsi-memory-natural-baseline.json"))
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    summary = {**summarize_natural(json.loads(args.report.read_text(encoding="utf-8"))),
               "source_report": str(args.report)}
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    print(summary["check_outcome"])


if __name__ == "__main__":
    main()
