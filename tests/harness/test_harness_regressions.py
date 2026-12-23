"""Wave 2 regression tests for C13 (harness_defaults), C16 (vendor-agnostic RSI/judge/guard),
and C17 (complete H10 / Hook.tiers removal with historical pack tolerance)."""

import json
from dataclasses import replace
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from evowiki.behavior import apply
from evowiki.contracts import harness_keys as hk
from evowiki.contracts.harness_pack import EMPTY, HarnessInvalid, HarnessPack, validate
from evowiki.contracts.harness_steps import HookStep, parse_steps
from evowiki.deep.agent import SnapshotSeqs
from evowiki.deep.llm import DeepLLM
from evowiki.harness import anchors, change_source, tool_labels
from evowiki.harness.diff import KeyOp, PackDiff, apply_diff, cost_keys, refuse
from evowiki.harness.judge import compare, judge_configs, judge_for, judge_gateway
from evowiki.harness.replay import Case, ReplayResult
from evowiki.llm.chat import ChatResponse, ChatTurn
from evowiki.llm.gateway import Gateway
from evowiki.llm.models import GatewayConfig, ModelRef
from evowiki.llm.prices import PriceTable
from evowiki.llm.scripted import ScriptedProvider
from evowiki.llm.usage import Account
from evowiki.llm.usage_control import UsageControl
from evowiki.rules.guard import harness_guard
from evowiki.service import routes_harness
from evowiki.service.harness_defaults import defaults
from evowiki.service.rsi_runs import _harness
from evowiki.teach.contracts import SpecItem, TeachingSpec
from tests.harness.test_round import NOW, Env, FakeImprover
from tests.runtime.llm_helpers import MemoryCallLog


class _Meter:
    def check(self, account):
        pass

    def record(self, account, purpose, usage, *, replayed):
        pass


class _PickSource:
    def __init__(self, picks: dict[str, tuple[str | None, str | None]]):
        self._picks = picks

    def chosen_tier(self, account):
        return None

    def model_pick(self, account):
        return self._picks.get(account.group, (None, None))


def _case() -> Case:
    return Case(
        case_id="c1",
        run_id="run-1",
        page_id="p1",
        section_id="s1",
        signal_ids=("sig1",),
        anchor=False,
        snapshot=SnapshotSeqs(wiki_seq=1, aspect_seq=1, infer_version=1),
        mode="rewrite",
        instruction="",
        user_id="u1",
    )


# ---- harness_defaults decoupled from dead READ_STUB / WRITE_STUB constants ----------------


def test_c13_harness_defaults_covers_all_keys_without_dead_stubs():
    got = defaults()
    assert set(got) == {k.name for k in hk.KEYS}


# ---- vendor-agnostic RSI, judge, and rule guard (zero Anthropic hardcoding) ---------------


@pytest.mark.parametrize(
    "vendor,api_env,model_name,rsi_model",
    [
        ("deepseek", "DEEPSEEK_API_KEY", "deepseek-v4-pro", "deepseek-v4-pro"),
        ("openai", "OPENAI_API_KEY", "gpt-5.2", "gpt-5.4"),
    ],
)
def test_c16_single_vendor_gateway_rsi_and_judge_never_route_to_anthropic(
    pool, monkeypatch, vendor, api_env, model_name, rsi_model
):
    """With a DeepSeek-only or OpenAI-only gateway, RSI runs, judge calls, and rule guard
    route uniformly through the user's configured RSI role (or gateway default) and NEVER
    attempt to route to Anthropic — even if EVOWIKI_IMPROVER_MODEL is set in the environment."""
    monkeypatch.setenv("EVOWIKI_IMPROVER_MODEL", "claude-opus-4-6")

    base_ref = ModelRef(provider=vendor, model=model_name, reasoning_effort="low")
    rsi_ref = ModelRef(provider=vendor, model=rsi_model, reasoning_effort="low")
    base_cfg = GatewayConfig(generator=base_ref, verifier=base_ref, allow_single_provider=True)
    rsi_cfg = GatewayConfig(generator=rsi_ref, verifier=rsi_ref, allow_single_provider=True)

    seen_providers: list[tuple[str, str]] = []

    def respond(model: str, req):
        seen_providers.append((vendor, model))
        if req.purpose == "rsi.h.judge":
            better = "甲" if "直观的例子" in req.prompt.split("【乙】")[0] else "乙"
            return json.dumps({"better": better, "quote": "这里有一个直观的例子。", "reason": "清晰"}, ensure_ascii=False)
        if req.purpose == "teach.rule_conflict":
            return json.dumps({"verdict": "no_conflict", "against": [], "why": "无冲突"}, ensure_ascii=False)
        return json.dumps({"ok": True})

    class _ChatScriptedProvider(ScriptedProvider):
        def chat(self, model: str, request, stream=None) -> ChatResponse:
            seen_providers.append((self.name, model))
            return ChatResponse(turn=ChatTurn(text="ok"), model_version=f"{self.name}-scripted", cost=0.0)

    vendor_prov = _ChatScriptedProvider(vendor, respond)
    anthropic_prov = _ChatScriptedProvider(
        "anthropic", lambda m, r: pytest.fail("must NEVER call Anthropic on single-vendor gateway")
    )
    providers = {vendor: vendor_prov, "anthropic": anthropic_prov}

    # 1. JudgeConfigs from single-vendor env has no vendor-specific fields and stays on that vendor
    cfg = judge_configs({api_env: "test-key"})
    assert not hasattr(cfg, "deepseek") and not hasattr(cfg, "anthropic")
    assert cfg.same_vendor is True
    assert [r.provider for r in cfg.candidates] == [vendor]
    picked = judge_for(vendor, replace(cfg, own=rsi_ref))
    assert picked.provider == vendor and picked.model == rsi_model

    # 2. Judge compare stays strictly on the single configured vendor
    deep_llm = DeepLLM(
        config=base_cfg,
        providers=providers,
        log=MemoryCallLog(),
        prices=PriceTable({}),
        meter=_Meter(),
        clock=lambda: datetime(2026, 12, 22, tzinfo=UTC),
    )
    jgw = judge_gateway(deep_llm, picked, providers=providers)
    a = ReplayResult(case_id="c1", text="这里有一个直观的例子。", writer_provider=vendor, run_id="ra", cost=0.0)
    b = ReplayResult(case_id="c1", text="这里只有抽象公式。", writer_provider=vendor, run_id="rb", cost=0.0)
    cmp_out = compare(_case(), a, b, signals_text="例子不够", asked_for_more=False,
                      gw=jgw, account=Account(user_id="u1", group="rsi"), same_vendor=True)
    assert cmp_out.winner == "a"
    assert anthropic_prov.calls == []

    # 3. Round improver_gw routes through user's gateway (explicit rsi pick, or default when unset)
    env = Env(pool, improver=FakeImprover(None, decision="none"))
    for picks, expected_model in (
        ({"rsi": (f"{vendor}/{rsi_model}", "low")}, rsi_model),
        ({}, model_name),
    ):
        gw = Gateway(
            base_cfg,
            MemoryCallLog(),
            mode="record",
            providers=providers,
            usage=UsageControl(
                meter=_Meter(),
                prices=PriceTable({}),
                tiers=_PickSource(picks),
                model_configs={f"{vendor}/{model_name}": base_cfg, f"{vendor}/{rsi_model}": rsi_cfg},
                area_defaults={"rsi": base_cfg},
            ),
            clock=lambda: datetime(2026, 12, 22, tzinfo=UTC),
        )
        env.improver.seen.clear()
        env.deps = replace(
            env.deps,
            gateway=gw,
            deep=replace(env.deps.deep, llm=deep_llm),
            judges=cfg,
            judge_providers=lambda: providers,
        )
        assert not hasattr(env.deps, "improver")
        r = env.run(manual=True)
        assert r.status == "no_change", r.reason
        # Verify the improver received a gateway routing `rsi` to expected_model (never Anthropic)
        seen_imp_gw = env.improver.seen[0].gateway
        routed = seen_imp_gw.route_ref("generator", Account(user_id="u1", group="rsi"), "rsi.h.improve")
        assert routed.provider == vendor and routed.model == expected_model
        assert anthropic_prov.calls == []

        # 4. Rule guard also routes through the user's gateway without calling Anthropic
        fake_repo = SimpleNamespace(
            load=lambda uid: SimpleNamespace(state=SimpleNamespace(rule_decisions=(), rejected_guidelines=()))
        )
        spec = TeachingSpec(version=1, items=(SpecItem(item_id="s1", text="先给直觉再给公式", authority="user"),))
        guard = harness_guard(fake_repo, gw, lambda _state, _spec=spec: _spec)
        res = guard("u1", PackDiff(ops=(KeyOp("H1.write", "每段开头加一个小总结"),)))
        assert res.outcome == "pass"
        assert anthropic_prov.calls == []

    # 5. _harness production wiring builds RoundDeps without runtime_improver_ref
    svc = SimpleNamespace(
        pool=pool,
        gateway=None,
        actions=None,
        deep=None,
        clock=lambda: NOW,
        new_id=lambda p: f"{p}_1",
    )
    hr = _harness(svc)
    assert not hasattr(hr.deps, "improver")
    assert all(p == vendor for p, _ in seen_providers)


# ---- complete H10 / Hook.tiers removal + historical pack tolerance ------------------------


def test_c17_h10_and_hook_tiers_completely_removed():
    # Dim and anchors contain no H10
    assert "H10" not in anchors.IMPROVER_DIMS
    assert not any(k.dim == "H10" or k.name.startswith("H10.") for k in hk.KEYS)
    assert not hasattr(hk, "_H10_DOC")
    assert not hasattr(hk, "STEPS_H10")

    # Hook has no tiers field; HookStep has no tier field
    for at, hook in hk.HOOKS.items():
        assert not hasattr(hook, "tiers"), at
        assert hook.areas, at
    assert "tier" not in HookStep.model_fields

    # tool_labels has no TIERS or tier()
    assert not hasattr(tool_labels, "TIERS")
    assert not hasattr(tool_labels, "tier")

    # routes_harness has no StepTierOut and HookOut has areas (not tiers)
    assert not hasattr(routes_harness, "StepTierOut")
    assert "tiers" not in routes_harness.HookOut.model_fields
    assert "areas" in routes_harness.HookOut.model_fields
    assert "steps" not in routes_harness.HarnessStructureOut.model_fields

    # cost_keys / costed only cover H4
    assert cost_keys(PackDiff((KeyOp("H4.deep.max_tool_calls", 50),)))
    assert not cost_keys(PackDiff((KeyOp("H10.deep.write.tier", "good"),)))
    assert change_source.costed("H4.deep.max_tool_calls")
    assert not change_source.costed("H10.deep.write.tier")

    # Writing H10 or tier-bearing HookStep fails closed
    with pytest.raises(HarnessInvalid):
        validate("H10.deep.write.tier", "good")
    with pytest.raises(HarnessInvalid):
        parse_steps(
            "H9.deep.before_write",
            [{"at": "deep.before_write", "kind": "delegate", "tier": "fast", "tools": ["read_k"],
              "instruction": "读 K", "output_to": "context.notes", "max_tool_calls": 2}],
        )
    assert refuse(PackDiff((KeyOp("H10.deep.write.tier", "good"),)), EMPTY, {}, defaults=defaults()) is not None


def test_c17_historical_persisted_pack_with_legacy_h10_and_tier_step_tolerated_on_read():
    """Reading historical HarnessPack JSON from disk/DB with legacy H10.* keys and a legacy
    tier-only H9 step must NOT crash, and must ignore legacy H10 / tier values."""
    legacy_step = {
        "at": "deep.before_write",
        "kind": "delegate",
        "tier": "fast",
        "tools": ["read_k"],
        "instruction": "先检查前置概念",
        "output_to": "context.notes",
        "max_tool_calls": 2,
    }
    pack = HarnessPack(
        5,
        {
            "H1.write": "多用具体例子",
            "H10.deep.write.tier": "good",
            "H10.deep.write.thinking": False,
            "H9.deep.before_write": [legacy_step],
        },
    )
    assert pack.guidance() == {"write": "多用具体例子"}
    steps = apply.hook_steps(pack, "deep.before_write")
    assert len(steps) == 1
    assert steps[0].area == "page"
    assert steps[0].instruction == "先检查前置概念"
    # Active diff application still rejects retired H10 writes
    with pytest.raises(HarnessInvalid):
        apply_diff(pack, PackDiff((KeyOp("H10.deep.write.tier", "fast"),)))
