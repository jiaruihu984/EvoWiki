"""R4-03 regression tests: unified 6-role RSI & real-provider judge routing without legacy
virtual providers (`deepseek-nothink`, `anthropic-think`), `_TWO_FAMILIES`, or `runtime_tier_configs`."""

import json
from dataclasses import replace
from datetime import UTC, datetime

import pytest

from evowiki.deep.agent import SnapshotSeqs
from evowiki.deep.llm import DeepLLM
from evowiki.harness import judge as judge_mod
from evowiki.harness.judge import (
    JudgeConfigs,
    JudgeUnavailable,
    compare,
    family,
    judge_configs,
    judge_for,
    judge_gateway,
    judge_providers,
)
from evowiki.harness.replay import Case, ReplayResult
from evowiki.harness.round import _own_judge
from evowiki.llm.catalog import PROVIDERS
from evowiki.llm.gateway import Gateway
from evowiki.llm.models import GatewayConfig, ModelRef
from evowiki.llm.prices import PriceTable
from evowiki.llm.scripted import ScriptedProvider
from evowiki.llm.usage import Account
from evowiki.llm.usage_control import UsageControl
from tests.runtime.llm_helpers import MemoryCallLog

FAKE_PROVIDERS = frozenset({"deepseek-nothink", "anthropic-think"})
REAL_PROVIDERS = frozenset(PROVIDERS)
ACC = Account(user_id="u1", group="rsi")
CASE = Case(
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
A_TEXT = "回忆线索：核心概念\n\n第一句解释。这里有一个直观的例子。"
B_TEXT = "回忆线索：基本定义\n\n第二句解释。这里只有抽象公式。"


class _Meter:
    def __init__(self):
        self.records = []

    def check(self, account):
        pass

    def record(self, account, purpose, usage, *, replayed):
        self.records.append((account, purpose))


class _ExplicitPickSource:
    def __init__(self, model: str | None, effort: str | None):
        self._pick = (model, effort)

    def chosen_tier(self, account):
        return None

    def model_pick(self, account):
        return self._pick


def _deep_llm(writer: ModelRef, providers: dict) -> DeepLLM:
    return DeepLLM(
        config=GatewayConfig(generator=writer, verifier=writer, allow_single_provider=True),
        providers=providers,
        log=MemoryCallLog(),
        prices=PriceTable({}),
        meter=_Meter(),
        clock=lambda: datetime(2026, 12, 21, tzinfo=UTC),
    )


def test_legacy_judge_symbols_deleted_from_module():
    for symbol in ("_TWO_FAMILIES", "_ALL_PROVIDERS", "DEEPSEEK_NOTHINK", "ANTHROPIC_THINK", "runtime_tier_configs"):
        assert not hasattr(judge_mod, symbol), f"legacy symbol {symbol} must not exist on harness.judge"


def test_zero_fake_providers_in_judge_configs_and_judge_for():
    full_env = {
        "ANTHROPIC_API_KEY": "k-an",
        "DEEPSEEK_API_KEY": "k-ds",
        "OPENAI_API_KEY": "k-oa",
        "GEMINI_API_KEY": "k-gm",
        "MOONSHOT_API_KEY": "k-km",
        "ZAI_API_KEY": "k-gl",
        "EVOWIKI_COMPATIBLE_API_KEY": "k-cp",
        "EVOWIKI_COMPATIBLE_BASE_URL": "https://compat.example/v1",
        "EVOWIKI_COMPATIBLE_MODEL": "custom-judge-1",
    }
    cfg = judge_configs(full_env)
    assert not cfg.same_vendor
    all_refs = list(cfg.candidates)
    assert len(all_refs) == len(REAL_PROVIDERS)
    for ref in all_refs:
        assert ref.provider in REAL_PROVIDERS
        assert ref.provider not in FAKE_PROVIDERS
        assert ref.reasoning_effort

    for writer in (*REAL_PROVIDERS, "deepseek-nothink", "anthropic-think"):
        picked = judge_for(writer, cfg)
        assert picked.provider in REAL_PROVIDERS
        assert picked.provider not in FAKE_PROVIDERS
        assert family(picked.provider) != family(writer)


def test_explicit_rsi_role_model_from_other_family_preferred_with_effort():
    cfg = judge_configs({"OPENAI_API_KEY": "k", "GEMINI_API_KEY": "k", "ANTHROPIC_API_KEY": "k"})
    rsi_pick = ModelRef(provider="gemini", model="gemini-3-pro-preview", reasoning_effort="high")
    with_own = replace(cfg, own=rsi_pick)

    picked = judge_for("openai", with_own)
    assert picked == rsi_pick
    assert picked.provider == "gemini"
    assert picked.reasoning_effort == "high"

    # Cross-family blindness still wins if the user's RSI role matches the writer's family.
    same_family_pick = ModelRef(provider="openai", model="gpt-5.4", reasoning_effort="xhigh")
    picked_cross = judge_for("openai", replace(cfg, own=same_family_pick))
    assert family(picked_cross.provider) != "openai"
    assert picked_cross.provider in REAL_PROVIDERS


def test_openai_writer_with_gemini_rsi_judge_end_to_end():
    cfg = judge_configs({"OPENAI_API_KEY": "k", "GEMINI_API_KEY": "k"})
    assert not cfg.same_vendor
    assert {r.provider for r in cfg.candidates} == {"openai", "gemini"}

    rsi_pick = ModelRef(provider="gemini", model="gemini-3-flash-preview", reasoning_effort="medium")
    picked = judge_for("openai", replace(cfg, own=rsi_pick))
    assert picked == rsi_pick

    calls: list[str] = []

    def respond(model, req):
        calls.append(model)
        better = "甲" if "直观的例子" in req.prompt.split("【乙】")[0] else "乙"
        return json.dumps({"better": better, "quote": "这里有一个直观的例子。", "reason": "具体"}, ensure_ascii=False)

    gemini_prov = ScriptedProvider("gemini", respond)
    openai_prov = ScriptedProvider("openai", lambda m, r: pytest.fail("writer provider must not be called as judge"))
    llm = _deep_llm(ModelRef(provider="openai", model="gpt-5.2"), {"openai": openai_prov, "gemini": gemini_prov})
    gw = judge_gateway(llm, picked, providers={"openai": openai_prov, "gemini": gemini_prov})

    a = ReplayResult(case_id="c1", text=A_TEXT, writer_provider="openai", run_id="ra", cost=0.01)
    b = ReplayResult(case_id="c1", text=B_TEXT, writer_provider="openai", run_id="rb", cost=0.01)
    out = compare(CASE, a, b, signals_text="例子不够", asked_for_more=False, gw=gw, account=ACC, same_vendor=False)
    assert out.winner == "a"
    assert calls == ["gemini-3-flash-preview", "gemini-3-flash-preview"]
    assert openai_prov.calls == []


def test_single_vendor_uses_rsi_role_own_or_single_vendor_default_without_other_vendors():
    cfg = judge_configs({"GEMINI_API_KEY": "k"})
    assert cfg.same_vendor
    assert [r.provider for r in cfg.candidates] == ["gemini"]

    # Explicit RSI role model on the single vendor is honored.
    rsi_pick = ModelRef(provider="gemini", model="gemini-3-pro-preview", reasoning_effort="high")
    picked = judge_for("gemini", replace(cfg, own=rsi_pick))
    assert picked == rsi_pick

    # Without an explicit own pick, falls back ONLY to that single configured vendor's default model.
    fallback = judge_for("gemini", cfg)
    assert fallback.provider == "gemini"
    assert fallback == cfg.candidates[0]

    # End-to-end single-vendor compare calls only Gemini and never touches any other vendor.
    gemini_prov = ScriptedProvider(
        "gemini",
        lambda m, r: json.dumps(
            {
                "better": "甲" if "直观的例子" in r.prompt.split("【乙】")[0] else "乙",
                "quote": "这里有一个直观的例子。",
                "reason": "更清楚",
            },
            ensure_ascii=False,
        ),
    )
    llm = _deep_llm(ModelRef(provider="gemini", model="gemini-3-flash-preview"), {"gemini": gemini_prov})
    gw = judge_gateway(llm, picked, providers={"gemini": gemini_prov})
    a = ReplayResult(case_id="c1", text=A_TEXT, writer_provider="gemini", run_id="ra", cost=0.01)
    b = ReplayResult(case_id="c1", text=B_TEXT, writer_provider="gemini", run_id="rb", cost=0.01)
    out = compare(CASE, a, b, signals_text="例子不够", asked_for_more=False, gw=gw, account=ACC, same_vendor=True)
    assert out.winner == "a"
    assert len(gemini_prov.calls) == 2


def test_multivendor_missing_or_unusable_cross_family_judge_fails_closed_with_zero_calls():
    # Multi-vendor flag off (not single-vendor) and no other-family candidate -> actionable Chinese error.
    openai_ref = ModelRef(provider="openai", model="gpt-5.2", reasoning_effort="low")
    cfg = JudgeConfigs(same_vendor=False, own=openai_ref, candidates=(openai_ref,))
    with pytest.raises(JudgeUnavailable) as exc_info:
        judge_for("openai", cfg)
    assert "openai" in exc_info.value.reason
    assert "API key" in exc_info.value.reason or "评审模型" in exc_info.value.reason

    # Unusable / missing provider adapter in judge_gateway -> fails closed with zero calls.
    openai_prov = ScriptedProvider("openai", lambda m, r: pytest.fail("must not call writer provider"))
    llm = _deep_llm(openai_ref, {"openai": openai_prov})
    missing_ref = ModelRef(provider="gemini", model="gemini-3-flash-preview", reasoning_effort="low")
    with pytest.raises(JudgeUnavailable) as gw_exc:
        judge_gateway(llm, missing_ref, providers={"openai": openai_prov})
    assert "gemini" in gw_exc.value.reason
    assert openai_prov.calls == []

    # Same-family gateway in multi-vendor compare -> refused before any provider call.
    gw = judge_gateway(llm, openai_ref, providers={"openai": openai_prov})
    a = ReplayResult(case_id="c1", text=A_TEXT, writer_provider="openai", run_id="ra", cost=0.01)
    b = ReplayResult(case_id="c1", text=B_TEXT, writer_provider="openai", run_id="rb", cost=0.01)
    with pytest.raises(JudgeUnavailable):
        compare(CASE, a, b, signals_text="", asked_for_more=False, gw=gw, account=ACC, same_vendor=False)
    assert openai_prov.calls == []


def test_own_judge_preserves_explicit_rsi_role_provider_and_effort():
    gemini_ref = ModelRef(provider="gemini", model="gemini-3-pro-preview", reasoning_effort="low")
    gemini_cfg = GatewayConfig(generator=gemini_ref, verifier=gemini_ref, allow_single_provider=True)
    openai_ref = ModelRef(provider="openai", model="gpt-5.2", reasoning_effort="low")
    gw = Gateway(
        GatewayConfig(generator=openai_ref, verifier=openai_ref, allow_single_provider=True),
        MemoryCallLog(),
        mode="record",
        providers={},
        usage=UsageControl(
            meter=_Meter(),
            prices=PriceTable({}),
            tiers=_ExplicitPickSource("gemini/gemini-3-pro-preview", "high"),
            model_configs={"gemini/gemini-3-pro-preview": gemini_cfg},
        ),
    )
    resolved = _own_judge(gw, ACC)
    assert resolved == ModelRef(provider="gemini", model="gemini-3-pro-preview", reasoning_effort="high")


def test_judge_providers_delegates_directly_to_runtime_providers(monkeypatch):
    seen = []

    def fake_runtime_providers(env):
        seen.append(dict(env))
        return {"gemini": ScriptedProvider("gemini", lambda m, r: "{}")}

    monkeypatch.setattr(judge_mod, "runtime_providers", fake_runtime_providers)
    env = {"GEMINI_API_KEY": "k"}
    out = judge_providers(env)
    assert list(out) == ["gemini"]
    assert seen == [env]
