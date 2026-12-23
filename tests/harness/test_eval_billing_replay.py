"""Card B4 regression tests: F-07 (rubric cross-family blind judging, billing, multi-sample
red-line aggregation, and final evidence utility), R-06 (production L1 >=2 failures + >=2 anchors
live gate enforcement & actual evaluation accounting), and F-21 (replay_account ModelUnavailableError
resilience across rsi & assistant roles)."""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from evowiki.harness.evidence import evaluate
from evowiki.harness.judge import JudgeConfigs, JudgeUnavailable
from evowiki.harness.replay import ReplayResult
from evowiki.harness.replay_assistant import (
    MODEL_MISMATCH,
    ReplaySourceMissing,
    TracedTurn,
    replay_account,
)
from evowiki.harness.rubric import DEFAULT_BASE_RUBRIC, RubricVerdict
from evowiki.llm.chat import ChatMessage, ChatRequest
from evowiki.llm.gateway import Gateway
from evowiki.llm.models import GatewayConfig, ModelRef, ProviderResponse
from evowiki.llm.prices import Price, PriceTable, load_prices
from evowiki.llm.scripted import ScriptedProvider
from evowiki.llm.usage import Account, ModelUnavailableError, NullMeter
from evowiki.llm.usage_control import UsageControl
from evowiki.service.rsi_runs import _harness
from evowiki.store.harness_rsi_ledger import PgHarnessRsiStore
from tests.harness.test_judge import DS
from tests.harness.test_round import (
    H1,
    H4,
    NOW,
    Env,
    FakeImprover,
    FakeReplay,
    caseset,
    prefer,
)
from tests.runtime.llm_helpers import MemoryCallLog
from tests.teach.fake_approvals import FakeApprovals

AN = ModelRef(provider="anthropic", model="claude-sonnet-4-6")

T0 = datetime(2026, 12, 22, 8, 0, tzinfo=UTC)

QUOTES = (
    "牛顿第二定律写成 F=ma",
    "矩阵方程 Ax = b 演示求解步骤",
    "归并排序 O(n log n) 对照复杂度",
    "检验阈值 p<0.05",
    "最后总结练习清单方便课后巩固",
    "帮助直观理解加速度来源",
    "步骤清晰且例子紧扣概念",
    "先直觉后推导不堆砌术语",
)


class RichFormulaReplay(FakeReplay):
    """Returns formula-rich text with explicit non-zero cost and latency_s for every replay."""

    def __init__(self, *, provider=lambda case, diff: "anthropic", fail=(), broken=(), down=(),
                 cost=(0.01, 0.02), latency=(1.0, 1.5)):
        super().__init__(provider=provider, fail=fail, broken=broken, down=down, cost=cost)
        self.latency = latency

    def __call__(self, case, candidate, *, base_pack, base_spec, deps):
        self.calls.append((case.case_id, candidate))
        n = len(self.calls)
        if case.case_id in self.fail or (
            case.case_id in self.broken and (candidate.ops or candidate.spec_ops)
        ):
            raise __import__("evowiki.wikiapp.refine_service", fromlist=["ReplayFailed"]).ReplayFailed(
                "no_draft", "没有草稿"
            )
        if case.case_id in self.down and (candidate.ops or candidate.spec_ops):
            raise __import__("evowiki.wikiapp.refine_service", fromlist=["ReplayFailed"]).ReplayFailed(
                self.down_as, "ProviderOutputError: empty turn"
            )
        mark = "候选" if candidate.ops or candidate.spec_ops else "现行"
        text = (
            f"{mark}说明（{case.case_id}）：牛顿第二定律写成 F=ma，帮助直观理解加速度来源。"
            f"另外通过矩阵方程 Ax = b 演示求解步骤，并用归并排序 O(n log n) 对照复杂度，"
            f"检验阈值 p<0.05，步骤清晰且例子紧扣概念，先直觉后推导不堆砌术语，"
            f"最后总结练习清单方便课后巩固。"
        )
        return ReplayResult(
            case_id=case.case_id,
            text=text,
            writer_provider=self.provider(case, candidate),
            run_id=f"harness-replay:hr{n}:{case.case_id}",
            cost=self.cost[1] if mark == "候选" else self.cost[0],
            latency_s=self.latency[1] if mark == "候选" else self.latency[0],
        )


def _rubric_json_for_prompt(prompt: str) -> str:
    """Parse `- [cid] (...) ...` lines from a rubric prompt and return passing verdicts JSON."""
    cids: list[str] = []
    for line in prompt.splitlines():
        line = line.strip()
        if line.startswith("- [") and "]" in line:
            cids.append(line.split("[", 1)[1].split("]", 1)[0])
    verdicts = [
        {"criterion_id": cid, "passed": True, "quote": QUOTES[i % len(QUOTES)]}
        for i, cid in enumerate(cids)
    ]
    return json.dumps({"verdicts": verdicts}, ensure_ascii=False)


# ---- Cross-family blind rubric judging + cost recording via _RecordingLog -------------


def test_f07_production_rubric_judge_enforces_cross_family_and_records_cost(pool):
    """Production rubric judge must route via judge_for(writer_provider, judges) -> self.judge_gw
    (cross-family) and record its LLM spend into round.cost via _RecordingLog, never calling
    svc.gateway directly."""
    svc_gateway_rubric_calls: list = []

    class _SentinelGateway:
        """Wraps a real improver gateway and fails immediately if called for rubric judging."""

        def __init__(self, inner):
            self._inner = inner

        def __getattr__(self, name):
            return getattr(self._inner, name)

        def with_log(self, log):
            return _SentinelGateway(self._inner.with_log(log))

        def call(self, role, req, schema, *, account=None, **kw):
            if req.purpose == "rsi.h.judge":
                svc_gateway_rubric_calls.append((role, req))
                raise AssertionError("production rubric judge bypassed judge_gw and called svc.gateway!")
            return self._inner.call(role, req, schema, account=account, **kw)

    env = Env(
        pool,
        cases=caseset(n=3, anchors=2),
        replay=RichFormulaReplay(provider=lambda _c, _d: "anthropic"),
        improver=FakeImprover(H4),
        approvals=FakeApprovals(ask=False),
        propose_only=True,
        enforce_l1_probe_mix=True,
    )

    # Wire real production rubric_judge obtained from _harness(svc)
    sentinel_gw = _SentinelGateway(env.deps.gateway)
    svc = SimpleNamespace(
        pool=pool,
        gateway=sentinel_gw,
        actions=None,
        deep=env.deps.deep,
        clock=lambda: NOW,
        new_id=env.deps.new_id,
    )
    prod_deps = _harness(svc).deps
    assert prod_deps.rubric_judge is not None
    assert prod_deps.enforce_l1_probe_mix is True

    # Configure multi-vendor judges (deepseek + anthropic) with priced deepseek judge provider
    judge_calls: list[tuple[str, str]] = []

    def ds_respond(model, req):
        judge_calls.append(("deepseek", req.prompt_version))
        if req.prompt_version.startswith("rubric-judge"):
            return _rubric_json_for_prompt(req.prompt)
        return prefer("候选")(model, req)

    def an_respond(model, req):
        judge_calls.append(("anthropic", req.prompt_version))
        raise AssertionError("same-family anthropic judge must NOT be called for anthropic writer!")

    # Give DeepLLM explicit price for deepseek judge so each rubric call has non-zero cost
    judge_price = PriceTable({
        f"{DS.provider}:{DS.model}": Price(input_per_mtok=500.0, output_per_mtok=1000.0),
    })
    priced_llm = replace(env.deps.deep.llm, prices=judge_price)
    priced_deep = replace(env.deps.deep, llm=priced_llm)

    class _PricedScriptedProvider(ScriptedProvider):
        def complete(self, model, request, json_schema):
            self.calls.append(request)
            return ProviderResponse(
                raw_output=self._responder(model, request),
                model_version=f"{self.name}-scripted",
                input_tokens=200,
                output_tokens=100,
                cost=None,
            )

    env.deps = replace(
        env.deps,
        deep=priced_deep,
        gateway=sentinel_gw,
        judges=JudgeConfigs(candidates=(DS, AN), same_vendor=False),
        judge_providers=lambda: {
            "deepseek": _PricedScriptedProvider("deepseek", ds_respond),
            "anthropic": _PricedScriptedProvider("anthropic", an_respond),
        },
        rubric_judge=prod_deps.rubric_judge,
        enforce_l1_probe_mix=prod_deps.enforce_l1_probe_mix,
    )

    # First measure baseline round cost without rubric judge (improver call cost only)
    r = env.run(manual=True)
    assert r.status == "asked", r.reason
    assert not svc_gateway_rubric_calls
    rubric_ds_calls = [c for c in judge_calls if c[0] == "deepseek" and c[1].startswith("rubric-judge")]
    assert len(rubric_ds_calls) == 5  # 3 failures + 2 anchors all judged cross-family

    # Verify rubric judge calls were recorded in the call log and included in round.cost!
    logged_rubric_calls = [
        c for c in priced_llm.log.calls()
        if c.purpose == "rsi.h.judge" and c.prompt_version.startswith("rubric-judge")
    ]
    assert len(logged_rubric_calls) == 5
    rubric_spend = sum(c.cost or 0.0 for c in logged_rubric_calls)
    assert rubric_spend > 0.0
    # Improver spent 0.2 USD (100 in @ $1000/Mtok + 50 out @ $2000/Mtok); round.cost must include rubric_spend
    assert r.cost >= round(0.2 + rubric_spend, 6)
    assert env.rounds()[0].cost == pytest.approx(r.cost)


def test_f07_production_rubric_judge_fails_closed_when_no_cross_family_judge(pool):
    """When writer family matches the only configured judge (same_vendor=False), rubric judge
    must fail closed (JudgeUnavailable -> round skipped, never passed)."""
    env = Env(
        pool,
        cases=caseset(n=3, anchors=2),
        # DeepLLM generator is anthropic (so skip_checks passes against deepseek judge),
        # but the actual replay sample was written by deepseek -> no cross-family judge available!
        replay=RichFormulaReplay(provider=lambda _c, _d: "deepseek"),
        improver=FakeImprover(H4),
        approvals=FakeApprovals(ask=False),
        propose_only=True,
        enforce_l1_probe_mix=True,
    )
    svc = SimpleNamespace(
        pool=pool,
        gateway=env.deps.gateway,
        actions=None,
        deep=env.deps.deep,
        clock=lambda: NOW,
        new_id=env.deps.new_id,
    )
    prod_deps = _harness(svc).deps
    env.deps = replace(
        env.deps,
        judges=JudgeConfigs(candidates=(DS,), same_vendor=False),
        rubric_judge=prod_deps.rubric_judge,
        enforce_l1_probe_mix=True,
    )

    r = env.run(manual=True)
    assert r.status == "skipped"
    assert r.status not in ("applied", "asked")

    # Standalone call without deep.llm / cross-family judge must also fail closed (never call svc.gateway)
    svc_no_deep = SimpleNamespace(
        pool=pool,
        gateway=env.deps.gateway,
        actions=None,
        deep=None,
        clock=lambda: NOW,
        new_id=env.deps.new_id,
    )
    standalone_judge = _harness(svc_no_deep).deps.rubric_judge
    assert standalone_judge is not None
    sample_res = ReplayResult(
        case_id="c1", text="内容", writer_provider="anthropic", run_id="r1", cost=0.01, latency_s=1.0
    )
    with pytest.raises(JudgeUnavailable):
        standalone_judge(DEFAULT_BASE_RUBRIC[:1], caseset(n=1, anchors=0).problem[0], sample_res)


# ---- F-07 + R-06: Multi-sample evaluation, red-line fail, and actual ID/call accounting -----


def test_f07_rubric_evaluates_all_smoke_samples_and_fails_on_any_redline_violation(pool):
    """Rubric gate must evaluate ALL smoke samples (not just smoke_samples[0]) and fail
    immediately if ANY later sample (e.g. an anchor) has a red-line failure or violation."""
    ledger = PgHarnessRsiStore(pool)
    seen_case_ids: list[str] = []

    def judge_with_last_anchor_redline_fail(items, case_item, cand_res):
        seen_case_ids.append(case_item.case_id)
        if case_item.case_id == "anchor:run-11:s2":
            # Only 1 criterion fails (base_accurate red-line), 4/5 pass -> mean rate would be > 0.9
            # across 5 samples if not failing on any sample red-line!
            return [
                RubricVerdict(
                    criterion_id=it.criterion_id,
                    passed=(it.criterion_id != "base_accurate"),
                    quote="" if it.criterion_id == "base_accurate" else QUOTES[i % len(QUOTES)],
                )
                for i, it in enumerate(items)
            ]
        return [
            RubricVerdict(criterion_id=it.criterion_id, passed=True, quote=QUOTES[i % len(QUOTES)])
            for i, it in enumerate(items)
        ]

    env = Env(
        pool,
        cases=caseset(n=3, anchors=2),
        replay=RichFormulaReplay(),
        improver=FakeImprover(H4),
        rsi_ledger=ledger,
        rubric_judge=judge_with_last_anchor_redline_fail,
        enforce_l1_probe_mix=True,
        propose_only=True,
        approvals=FakeApprovals(ask=False),
    )
    r = env.run(manual=True)
    assert r.status == "failed"
    assert len(seen_case_ids) == 5
    assert set(seen_case_ids) == {
        "case:run-1:s2", "case:run-2:s2", "case:run-3:s2",
        "anchor:run-10:s2", "anchor:run-11:s2",
    }
    gate_data = env.rounds()[0].decision["gate"]
    assert gate_data["rubric_gate"]["verdict"] == "fail"
    assert gate_data["rubric_gate"]["judge_calls"] == 5
    assert gate_data["rubric_gate"]["evaluated_ids"] == seen_case_ids
    assert any("anchor:run-11:s2" in x for x in gate_data["rubric_gate"]["redline_failures"])

    # Also test a quote violation on smoke_samples[1] (non-zero index) fails the gate!
    seen_case_ids_v2: list[str] = []

    def judge_with_second_sample_quote_violation(items, case_item, cand_res):
        seen_case_ids_v2.append(case_item.case_id)
        if case_item.case_id == "case:run-2:s2":
            return [
                RubricVerdict(
                    criterion_id=it.criterion_id,
                    passed=True,
                    quote="完全编造的不存在的引文" if i == 0 else QUOTES[i % len(QUOTES)],
                )
                for i, it in enumerate(items)
            ]
        return [
            RubricVerdict(criterion_id=it.criterion_id, passed=True, quote=QUOTES[i % len(QUOTES)])
            for i, it in enumerate(items)
        ]

    env.deps = replace(env.deps, rubric_judge=judge_with_second_sample_quote_violation)
    r2 = env.run(manual=True, now=NOW + timedelta(minutes=5))
    assert r2.status == "failed"
    assert len(seen_case_ids_v2) == 5
    gate_data2 = env.rounds()[0].decision["gate"]
    assert gate_data2["rubric_gate"]["verdict"] == "fail"
    assert any("case:run-2:s2:ungrounded_quote" in v for v in gate_data2["rubric_gate"]["violations"])


# ---- Non-comparable smoke utility must NOT block final evidence utility ---------------


def test_f07_incomparable_smoke_utility_does_not_block_final_evidence_utility(pool):
    """For a non-cost_keys diff (H1.write), C23 populates baseline telemetry so smoke rubric utility
    is comparable, and the subsequent evidence stage writes the final comparable utility into
    rec['utility'] while preserving rec['rubric_utility']."""
    seen_case_ids: list[str] = []

    def good_rubric_judge(items, case_item, cand_res):
        seen_case_ids.append(case_item.case_id)
        return [
            RubricVerdict(criterion_id=it.criterion_id, passed=True, quote=QUOTES[i % len(QUOTES)])
            for i, it in enumerate(items)
        ]

    env = Env(
        pool,
        cases=caseset(n=5, anchors=2),
        replay=RichFormulaReplay(cost=(0.01, 0.015), latency=(1.0, 1.2)),
        improver=FakeImprover(H1),
        evidence=evaluate,
        rubric_judge=good_rubric_judge,
        enforce_l1_probe_mix=True,
        propose_only=True,
        approvals=FakeApprovals(ask=False),
    )
    r = env.run(manual=True)
    assert r.status == "asked", r.reason
    gate_data = env.rounds()[0].decision["gate"]
    assert gate_data["rubric_gate"]["verdict"] == "pass"
    # H1 now collects baseline telemetry for L1 rubric utility -> comparable!
    assert gate_data["rubric_utility"]["status"] == "comparable"
    assert gate_data["rubric_utility"]["cost_penalty"] > 0.0
    assert gate_data["rubric_utility"]["latency_penalty"] > 0.0
    # Final evidence utility MUST be comparable and reflect real cost/latency/win-rate!
    assert gate_data["utility"]["status"] == "comparable"
    assert gate_data["utility"]["utility"] is not None
    assert gate_data["utility"]["cost_penalty"] > 0.0
    assert gate_data["utility"]["latency_penalty"] > 0.0
    # And all >=2 failures + >=2 anchors were evaluated by rubric_judge
    assert len(seen_case_ids) >= 4
    assert len(gate_data["l1_probes"]["evaluated_failure_ids"]) >= 2
    assert len(gate_data["l1_probes"]["evaluated_anchor_ids"]) >= 2
    assert gate_data["l1_probes"]["judge_calls"] == len(seen_case_ids)


# ---- R-06: Production L1 live gate probe mix enforcement & actual evaluation ----------------


def test_r06_production_harness_enforces_l1_probe_mix_and_fails_closed_when_anchor_unusable(pool):
    """Production _harness(svc) sets enforce_l1_probe_mix=True. Missing anchors (<2) or an anchor
    becoming unusable during smoke replay must fail closed to thin (never pass)."""
    env = Env(
        pool,
        cases=caseset(n=3, anchors=0),
        replay=RichFormulaReplay(),
        improver=FakeImprover(H4),
        approvals=FakeApprovals(ask=False),
        propose_only=True,
    )
    svc = SimpleNamespace(
        pool=pool,
        gateway=env.deps.gateway,
        actions=None,
        deep=env.deps.deep,
        clock=lambda: NOW,
        new_id=env.deps.new_id,
    )
    prod_deps = _harness(svc).deps
    assert prod_deps.enforce_l1_probe_mix is True

    # 1. 0 anchors with production enforce_l1_probe_mix -> thin, zero rubric calls
    judge_calls: list[str] = []

    def spy_judge(items, case_item, cand_res):
        judge_calls.append(case_item.case_id)
        return [
            RubricVerdict(criterion_id=it.criterion_id, passed=True, quote=QUOTES[i % len(QUOTES)])
            for i, it in enumerate(items)
        ]

    env.deps = replace(
        env.deps,
        enforce_l1_probe_mix=prod_deps.enforce_l1_probe_mix,
        rubric_judge=spy_judge,
    )
    r_zero = env.run(manual=True)
    assert r_zero.status == "thin"
    assert judge_calls == []
    assert env.rounds()[0].decision["gate"]["l1_probes"]["status"] == "insufficient_evidence"

    # 2. 2 anchors in plan, but 1 anchor fails replay as unusable (both candidate & baseline fail)
    #    -> actual evaluated anchors = 1 (< 2) -> must STILL fail closed to thin!
    env.cases = caseset(n=3, anchors=2)
    env.deps = replace(
        env.deps,
        replay=RichFormulaReplay(fail={"anchor:run-11:s2"}),
        rubric_judge=spy_judge,
    )
    r_unusable = env.run(manual=True, now=NOW + timedelta(minutes=5))
    assert r_unusable.status == "thin"
    assert env.rounds()[0].decision["gate"]["l1_probes"]["status"] == "insufficient_evidence"
    assert judge_calls == []


# ---- replay_account ModelUnavailableError protection ----------------------------------


def _traced_turn(ref: ModelRef, *, user_id: str = "u1") -> TracedTurn:
    return TracedTurn(
        run_id="run1",
        user_id=user_id,
        pack_version=1,
        request=ChatRequest(
            purpose="assistant.turn",
            prompt_version="v1",
            subject="s1",
            system="sys",
            messages=(ChatMessage(role="user", text="hi"),),
        ),
        tool_lists=(),
        cassette=(),
        models=(ref,),
        page_id=None,
        recorded_at=T0,
        sources=frozenset(),
    )


def _gateway_with_picks(picks: dict[tuple[str, str], str], model_configs: dict[str, GatewayConfig],
                        default_cfg: GatewayConfig, providers: dict[str, object]) -> Gateway:
    class _PickStore:
        def chosen_tier(self, account: Account):
            return None

        def model_pick(self, account: Account):
            return picks.get((account.user_id, account.group)), None

    usage = UsageControl(
        NullMeter(),
        load_prices(),
        tiers=_PickStore(),
        model_configs=model_configs,
    )
    return Gateway(default_cfg, MemoryCallLog(), mode="record", providers=providers, usage=usage)


def test_f21_replay_account_checks_assistant_when_rsi_route_unavailable():
    """When rsi role raises ModelUnavailableError, replay_account must still check assistant role
    and succeed if assistant matches the traced turn's model."""
    asst_ref = ModelRef(provider="deepseek", model="deepseek-v4-pro")
    asst_cfg = GatewayConfig(generator=asst_ref, verifier=asst_ref, allow_single_provider=True)

    # User pinned rsi to an unconfigured/unavailable model id, while assistant uses valid model_ok
    gw = _gateway_with_picks(
        picks={("u1", "rsi"): "removed-rsi-model", ("u1", "assistant"): "asst-ok"},
        model_configs={"asst-ok": asst_cfg},
        default_cfg=asst_cfg,
        providers={"deepseek": object()},
    )
    # Sanity check: rsi lookup really raises ModelUnavailableError
    with pytest.raises(ModelUnavailableError):
        gw.route_ref("generator", Account(user_id="u1", group="rsi"), "assistant.turn")

    acct = replay_account(gw, _traced_turn(asst_ref))
    assert acct == Account(user_id="u1", group="rsi")


def test_f21_replay_account_raises_model_mismatch_when_both_roles_unavailable_or_mismatch():
    """When both rsi and assistant raise ModelUnavailableError (or one is unavailable and the other
    mismatches), replay_account raises ReplaySourceMissing(MODEL_MISMATCH) instead of leaking
    ModelUnavailableError."""
    want_ref = ModelRef(provider="deepseek", model="deepseek-v4-pro")
    other_ref = ModelRef(provider="anthropic", model="claude-sonnet-5-5")
    want_cfg = GatewayConfig(generator=want_ref, verifier=want_ref, allow_single_provider=True)
    other_cfg = GatewayConfig(generator=other_ref, verifier=other_ref, allow_single_provider=True)

    # 1. Both rsi and assistant unavailable
    gw_both = _gateway_with_picks(
        picks={("u1", "rsi"): "missing-rsi", ("u1", "assistant"): "missing-asst"},
        model_configs={},
        default_cfg=want_cfg,
        providers={"deepseek": object()},
    )
    with pytest.raises(ReplaySourceMissing) as e1:
        replay_account(gw_both, _traced_turn(want_ref))
    assert e1.value.reason == MODEL_MISMATCH

    # 2. rsi mismatches, assistant unavailable
    gw_asst_down = _gateway_with_picks(
        picks={("u1", "rsi"): "other-ok", ("u1", "assistant"): "missing-asst"},
        model_configs={"other-ok": other_cfg},
        default_cfg=want_cfg,
        providers={"deepseek": object(), "anthropic": object()},
    )
    with pytest.raises(ReplaySourceMissing) as e2:
        replay_account(gw_asst_down, _traced_turn(want_ref))
    assert e2.value.reason == MODEL_MISMATCH
