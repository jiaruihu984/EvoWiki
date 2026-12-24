import json
import subprocess
from datetime import UTC
from pathlib import Path
from types import SimpleNamespace

import pytest

from evowiki.contracts.harness_pack import EMPTY
from evowiki.harness import evalset_redlines
from evowiki.harness.diff import PackDiff
from evowiki.harness.improver import ImproverRun


def result(passed, dollars, seconds, calls):
    return {"cases": {"quiz": {"trials": [passed], "failures": []}},
            "cost": {"product_usd": dollars, "seconds": seconds, "calls": calls,
                     "judge": {"cost_usd": 0.02, "calls": 2}}}


def run_state():
    run = object.__new__(ImproverRun)
    run.eval_runs = {}
    run.eval_usage = {}
    run.evals_used = 0
    run.candidates = {"general": SimpleNamespace(diff=PackDiff()),
                      "specific": SimpleNamespace(diff=PackDiff())}
    rows = iter([result(False, 0.10, 5.0, 3), result(True, 0.30, 9.0, 6),
                 result(False, 0.40, 12.0, 8)])
    run.deps = SimpleNamespace(evals=lambda diff: next(rows))
    return run


def test_run_evals_shows_cost_seconds_and_calls_for_baseline_and_candidate():
    run = run_state()
    base = run.run_evals({"candidate": "current"})
    assert "$0.1200" in base and "5.0 秒" in base and "5 次调用" in base
    candidate = run.run_evals({"candidate": "general"})
    assert "$0.3200" in candidate and "9.0 秒" in candidate and "8 次调用" in candidate
    assert "quiz｜T（×）" in candidate
    assert run.run_evals({"candidate": "general"}) == candidate
    assert run.evals_used == 2


def test_pre_submission_board_shows_each_candidates_own_cost():
    board = run_state()._board()
    for dollars, seconds, calls in [("0.1200", "5.0", 5), ("0.3200", "9.0", 8), ("0.4200", "12.0", 10)]:
        assert f"${dollars}" in board and f"{seconds} 秒" in board and f"{calls} 次调用" in board
    assert "quiz｜×｜T｜×" in board


def test_harness_evals_preserves_cost_metadata_without_running_subprocess(monkeypatch):
    row = result(True, 0.3, 9, 6)
    monkeypatch.setattr(evalset_redlines, "_runner", lambda *a: lambda *a: row)
    evaluate = evalset_redlines.harness_evals({"EVOWIKI_EVALSET_PYTHON": "fake-python"})
    assert evaluate(PackDiff(), EMPTY) == row


def test_unknown_usage_is_visible_and_zero_usage_is_not_unknown():
    run = run_state()
    run.deps.evals = lambda diff: {"cases": {}, "cost": {}}
    text = run.run_evals({"candidate": "current"})
    assert "未知（产品＋裁判），未知 秒，未知 次调用" in text
    run.deps.evals = lambda diff: result(False, 0, 0, 0) | {"cost": {
        "product_usd": 0, "seconds": 0, "calls": 0, "judge": {"cost_usd": 0, "calls": 0}}}
    text = run.run_evals({"candidate": "general"})
    assert "$0.0000" in text and "0.0 秒" in text and "0 次调用" in text


def test_remeasured_candidate_replaces_its_cost_and_baseline_stays_cached():
    run = run_state()
    run.run_evals({"candidate": "general"})
    run.eval_runs.pop("general")
    text = run.run_evals({"candidate": "general"})
    assert "$0.4200" in text and "$0.3200" not in text
    assert run.eval_usage["current"]["product_usd"] == 0.1
    assert run.evals_used == 3


def _write_checkpoint(env, phase, cost=None, run_id=None):
    Path(env[evalset_redlines.USAGE_FILE_ENV]).write_text(
        json.dumps({"phase": phase, "cost": cost or {}, "run_id": run_id}), encoding="utf-8")


def test_subprocess_usage_is_counted_once_in_round_and_month_budget(pool, tmp_path, monkeypatch):
    from evowiki.store import harness_rsi
    from tests.harness.test_round import NOW, Env, RsiSettings, U

    history = tmp_path / "history"
    history.mkdir()
    called = []

    def child(args, *, env, **_):
        called.append(args)
        # The checkpoint and final history refer to the same paid attempt.
        report = result(True, 0.30, 9, 6) | {"note": args[args.index("--note") + 1]}
        _write_checkpoint(env, "partial", report["cost"])
        (history / "candidates.jsonl").write_text(json.dumps(report) + "\n", encoding="utf-8")

    monkeypatch.setattr(evalset_redlines.subprocess, "run", child)
    evals = evalset_redlines.harness_evals({"EVOWIKI_EVALSET_DATA_DIR": str(tmp_path),
                                           "EVOWIKI_EVALSET_PYTHON": "fake-python"})

    def redlines(_uid, diff, pack, _spec):
        assert evals(diff, pack)["cost"]["product_usd"] == 0.30
        return []

    env = Env(pool, redlines=redlines)
    first = env.run(manual=True)
    assert first.status == "applied" and first.cost == pytest.approx(0.52)
    with pool.connection() as conn:
        assert harness_rsi.month_cost(conn, U, NOW, UTC) == pytest.approx(0.52)
    attempted, = env.rounds()[0].decision["external_eval_attempts"]
    assert attempted["source"] == "report" and attempted["judge_usd"] == 0.02
    env.settings = RsiSettings(harness=True, harness_month_limit_usd=0.45)
    assert env.run(manual=True).status == "skipped"
    assert len(called) == 1


def test_paid_failure_uses_checkpoint_and_never_retries(tmp_path, monkeypatch):
    calls = []

    def child(_args, *, env, **_):
        calls.append(env)
        if len(calls) == 1:
            _write_checkpoint(env, "preflight", {"product_usd": 0, "judge": {"cost_usd": 0}})
        else:
            _write_checkpoint(env, "partial", {"product_usd": 0.07, "judge": {"cost_usd": 0.03}})

    monkeypatch.setattr(evalset_redlines.subprocess, "run", child)
    monkeypatch.setattr(evalset_redlines.time, "sleep", lambda _: None)
    run = evalset_redlines._runner("fake-python", str(tmp_path), {"EVOWIKI_EVALSET_DATA_DIR": str(tmp_path)})
    with evalset_redlines.record_eval_attempts() as attempts:
        assert run({}) is None
    assert [(a["source"], a["product_usd"], a["judge_usd"]) for a in attempts] == [
        ("preflight", 0, 0), ("partial", 0.07, 0.03),
    ]


def test_timed_out_child_records_committed_product_charges(tmp_path, monkeypatch):
    def child(args, *, env, **_):
        _write_checkpoint(env, "running", {"judge": {"cost_usd": 0.01}}, run_id="11201522cdef")
        raise subprocess.TimeoutExpired(args, 1)

    monkeypatch.setattr(evalset_redlines.subprocess, "run", child)
    monkeypatch.setattr(evalset_redlines, "_recover_product_usage", lambda *a: 0.04)
    run = evalset_redlines._runner("fake-python", str(tmp_path), {"EVOWIKI_EVALSET_DATA_DIR": str(tmp_path)})
    with evalset_redlines.record_eval_attempts() as attempts, pytest.raises(subprocess.TimeoutExpired):
        run({})
    attempt, = attempts
    assert attempt["source"] == "running"
    assert attempt["product_usd"] == 0.04 and attempt["judge_usd"] == 0.01


def test_eval_child_checkpoint_survives_an_exception_after_paid_grading(tmp_path, monkeypatch):
    from tests.llm_cases.evalset import judge, run

    checkpoint = tmp_path / "usage.json"
    monkeypatch.setenv(evalset_redlines.USAGE_FILE_ENV, str(checkpoint))
    monkeypatch.setattr(run, "env_file", dict)
    monkeypatch.setattr(run.spec, "load", lambda **_: [])
    monkeypatch.setattr(run, "rig_up", lambda *_: {"db": "audit-test"})

    class FakeJudge:
        def __init__(self, _env, *, on_usage, **_kw):
            self.on_usage = on_usage
            self.dollars = 0

        def spend(self):
            return {"cost_usd": self.dollars}

    def evaluate(*args):
        fake = args[-1]
        fake.dollars = 0.03
        fake.on_usage(fake.spend())
        running = json.loads(checkpoint.read_text(encoding="utf-8"))
        assert running["phase"] == "running" and running["cost"]["judge"]["cost_usd"] == 0.03
        raise RuntimeError("test evaluation interrupted")

    monkeypatch.setattr(judge, "Judge", FakeJudge)
    monkeypatch.setattr(run, "_evaluate_cases", evaluate)
    monkeypatch.setattr(run, "_partial_usage", lambda _, __, scorer: {
        "product_usd": 0.07, "judge": scorer.spend(),
    })
    args = SimpleNamespace(candidate=False, sealed=False, only="", category="", model="",
                           language="zh", lane="test", port=1)
    with pytest.raises(RuntimeError, match="evaluation interrupted"):
        run.run_cases(args)
    final = json.loads(checkpoint.read_text(encoding="utf-8"))
    assert final["phase"] == "partial"
    assert final["cost"] == {"product_usd": 0.07, "judge": {"cost_usd": 0.03}}
