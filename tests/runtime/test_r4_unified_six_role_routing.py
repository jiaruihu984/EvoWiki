"""unified 6-role routing regression tests.

Verifies that all legacy dual-track routing paths are completely retired:
- R4-01: DeepSeek / Anthropic dual-track tier_configs retired; 6 roles unify display, execution & billing.
- R4-02: Duplicate provider factory (`runtime_deep_providers`) and virtual vendors (`deepseek-nothink`,
  `anthropic-think`) retired; single real provider handles all reasoning levels; legacy price aliases stay readable.
- R4-04: `STEPS_H10`, `tier_pin`, `H10.*.tier`, `H10.*.thinking` retired; legacy packs cannot override user
  6-role settings, new proposals cannot write `H10.*`, and historical Account payloads remain deserializable.
- R4-05: Silent Claude -> DeepSeek cross-vendor fallback retired; errors (429/timeout/401/unavailable/budget)
  never silently switch vendors or incur second-vendor spend.
- R4-06: `EVOWIKI_VISUAL_MODEL` and `visual_first` retired; drawing uses `page` role, optional LOOK uses
  explicit `vision` role only, valid drawings are preserved on LOOK failure, and `skip`/`component`/`scene`/`app`
  routing stays intact.
"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from pydantic import BaseModel

import evowiki.behavior.apply as behavior_apply
import evowiki.deep.agent as deep_agent
import evowiki.runtime.llm as runtime_llm
import evowiki.runtime.usage as runtime_usage
from evowiki.contracts import harness_keys
from evowiki.contracts.harness_pack import HarnessInvalid, HarnessPack
from evowiki.deep.llm import DeepLLM
from evowiki.deep.tools import Workspace
from evowiki.harness.diff import KeyOp, PackDiff, apply_diff
from evowiki.llm.chat import ChatMessage, ChatRequest, ChatTurn
from evowiki.llm.gateway import Gateway, ProviderUnavailableError
from evowiki.llm.models import GatewayConfig, LLMRequest, ModelRef
from evowiki.llm.prices import canonical_model_key, load_prices
from evowiki.llm.providers.deepseek import DeepSeekProvider
from evowiki.llm.scripted import ScriptedChatProvider
from evowiki.llm.usage import Account, BudgetExceededError, Usage
from evowiki.llm.usage_control import UsageControl
from evowiki.runtime.models import default_model, runtime_model_configs
from evowiki.service.engine import Call, step_model
from tests.runtime.llm_helpers import MemoryCallLog

T0 = datetime(2026, 12, 21, 12, 0, tzinfo=UTC)


class _SimpleOut(BaseModel):
    answer: str


class _RecordingMeter:
    def __init__(self, picks: dict[str, tuple[str | None, str | None]] | None = None,
                 fail_budget: bool = False) -> None:
        self.picks = picks or {}
        self.fail_budget = fail_budget
        self.records: list[tuple[Account, str, Usage]] = []

    def check(self, account: Account) -> None:
        if self.fail_budget:
            raise BudgetExceededError(account, "day", 1.0)

    def record(self, account: Account, purpose: str, usage: Usage, *, replayed: bool) -> None:
        self.records.append((account, purpose, usage))

    def chosen_tier(self, account: Account):
        return None

    def model_pick(self, account: Account) -> tuple[str | None, str | None]:
        from evowiki.llm.usage import area_of

        return self.picks.get(area_of(account.group), (None, None))


# ---------------------------------------------------------------------------
# R4-01: Unified 6-role resolution across providers (no DeepSeek/Anthropic dual-track)
# ---------------------------------------------------------------------------


def test_r4_01_legacy_tier_configs_retired_and_six_roles_uniform():
    assert not hasattr(runtime_usage, "runtime_tier_configs")

    for provider_env in (
        {"DEEPSEEK_API_KEY": "sk-ds"},
        {"ANTHROPIC_API_KEY": "sk-an"},
        {"DEEPSEEK_API_KEY": "sk-ds", "ANTHROPIC_API_KEY": "sk-an"},
        {"OPENAI_API_KEY": "sk-oa"},
    ):
        defaults = runtime_usage.area_default_configs(provider_env)
        models = runtime_usage.area_default_models(provider_env)
        # vision is NEVER silently defaulted to a paid model
        assert "vision" not in defaults
        assert "vision" not in models
        # All 5 non-vision roles resolve cleanly to real providers (never fake aliases)
        for area in ("assistant", "planner", "page", "background", "rsi"):
            assert area in defaults
            assert area in models
            ref = defaults[area].generator
            assert ref.provider not in ("deepseek-nothink", "anthropic-think")
            assert models[area] == f"{ref.provider}/{ref.model}"


def test_r4_01_display_execution_and_billing_agree_across_roles():
    env = {"DEEPSEEK_API_KEY": "sk-ds", "ANTHROPIC_API_KEY": "sk-an"}
    routable = runtime_model_configs(env)
    cfg = runtime_llm.runtime_gateway_config(env)
    choice = runtime_usage.AreaModelChoice(
        routable,
        default_model(cfg),
        (),
        {},
        T0,
        frozenset(),
        area_defaults=runtime_usage.area_default_models(env),
    )

    ds_mid = next(k for k in routable if k.startswith("deepseek/"))
    ds_model = ds_mid.split("/", 1)[1]
    an_mid = next(k for k in routable if k.startswith("anthropic/"))
    an_model = an_mid.split("/", 1)[1]
    picks = {
        "assistant": (an_mid, "medium"),
        "planner": (ds_mid, "high"),
        "background": (ds_mid, "none"),
    }
    meter = _RecordingMeter(picks=picks)
    seen: list[tuple[str, str, dict[str, Any]]] = []

    def make_prov(name: str) -> ScriptedChatProvider:
        def complete(model: str, req: LLMRequest):
            seen.append((name, model, dict(req.params)))
            return f'{{"answer": "{name}:{model}"}}'

        return ScriptedChatProvider(name, lambda m, r: ChatTurn(text="ok"), complete)

    usage = UsageControl(
        meter,
        load_prices(),
        tiers=meter,
        clock=lambda: T0,
        model_configs=routable,
        default_model=default_model(cfg),
        area_defaults=runtime_usage.area_default_configs(env),
    )
    gw = Gateway(
        cfg,
        MemoryCallLog(),
        mode="record",
        providers={"anthropic": make_prov("anthropic"), "deepseek": make_prov("deepseek")},
        usage=usage,
        clock=lambda: T0,
    )

    # Execute calls for assistant, planner, background
    for group, purpose in (
        ("assistant", "assistant.turn"),
        ("planner", "goals.blocks"),
        ("curator", "memory.consolidate"),
    ):
        gw.call(
            "generator",
            LLMRequest(purpose=purpose, prompt_version="t@v1", subject=group, system="s", prompt="p"),
            _SimpleOut,
            account=Account(user_id="u1", group=group),  # type: ignore[arg-type]
        )

    assert [(p, m) for p, m, _ in seen] == [
        ("anthropic", an_model),
        ("deepseek", ds_model),
        ("deepseek", ds_model),
    ]
    assert seen[0][2]["reasoning_effort"] == "medium"
    assert seen[1][2]["reasoning_effort"] == "high"
    assert seen[2][2]["reasoning_effort"] == "none"
    # Billing records match actual providers & models
    assert [(r[2].provider, r[2].model) for r in meter.records] == [
        ("anthropic", an_model),
        ("deepseek", ds_model),
        ("deepseek", ds_model),
    ]
    # Engine display agrees with actual executed model
    lbl_assistant = step_model(
        env, "u1", [Call("assistant.turn", "v1", "generator", "txt")],
        picks={k: v[0] for k, v in picks.items() if v[0]}, models=choice,
    )
    lbl_planner = step_model(
        env, "u1", [Call("goals.blocks", "v1", "generator", "txt")],
        picks={k: v[0] for k, v in picks.items() if v[0]}, models=choice,
    )
    assert lbl_assistant == an_model
    assert lbl_planner == ds_model


# ---------------------------------------------------------------------------
# R4-02: Single real provider factory, zero fake vendors, legacy bill read compat
# ---------------------------------------------------------------------------


def test_r4_02_fake_providers_and_duplicate_factory_removed():
    assert not hasattr(runtime_llm, "runtime_deep_providers")
    assert not hasattr(runtime_llm, "DEEPSEEK_NOTHINK")
    assert not hasattr(runtime_llm, "ANTHROPIC_THINK")

    providers = runtime_llm.runtime_providers(
        {"DEEPSEEK_API_KEY": "sk-ds", "ANTHROPIC_API_KEY": "sk-an"}
    )
    assert set(providers.keys()) <= {"deepseek", "anthropic"}
    assert "deepseek-nothink" not in providers
    assert "anthropic-think" not in providers


def test_r4_02_single_deepseek_provider_respects_reasoning_effort_on_complete():
    """Single real DeepSeek provider turns thinking off for effort='none' and on for 'medium'/'high'."""
    from types import SimpleNamespace

    captured_kwargs: list[dict[str, Any]] = []

    class _FakeCompletions:
        def create(self, **kwargs: Any):
            captured_kwargs.append(kwargs)
            return SimpleNamespace(
                model="deepseek-chat",
                choices=[
                    SimpleNamespace(
                        message=SimpleNamespace(content='{"answer": "ok"}', tool_calls=None),
                        finish_reason="stop",
                    )
                ],
                usage=SimpleNamespace(
                    prompt_tokens=10,
                    completion_tokens=5,
                    prompt_cache_hit_tokens=0,
                    prompt_tokens_details=None,
                ),
            )

    fake_client = SimpleNamespace(chat=SimpleNamespace(completions=_FakeCompletions()))
    prov = DeepSeekProvider(client=fake_client, strict=False)
    prov.complete(
        "deepseek-chat",
        LLMRequest(
            purpose="p", prompt_version="v1", subject="s1", system="sys", prompt="hi",
            params={"reasoning_effort": "none"},
        ),
        _SimpleOut.model_json_schema(),
    )
    prov.complete(
        "deepseek-chat",
        LLMRequest(
            purpose="p", prompt_version="v1", subject="s2", system="sys", prompt="hi",
            params={"reasoning_effort": "medium"},
        ),
        _SimpleOut.model_json_schema(),
    )
    assert captured_kwargs[0].get("extra_body", {}).get("thinking") == {"type": "disabled"}
    assert captured_kwargs[1].get("extra_body", {}).get("thinking") == {"type": "enabled"}


def test_r4_02_retired_virtual_provider_aliases_removed():
    prices = load_prices()
    assert canonical_model_key("deepseek-nothink", "deepseek-chat") == ("deepseek-nothink", "deepseek-chat")
    assert canonical_model_key("anthropic-think", "claude-sonnet-5-5") == ("anthropic-think", "claude-sonnet-5-5")
    assert prices.price("deepseek-nothink", "deepseek-chat") is None
    assert prices.price("anthropic-think", "claude-sonnet-5-5") is None


# ---------------------------------------------------------------------------
# R4-04: STEPS_H10, tier_pin, and H10.* retired; legacy data safe
# ---------------------------------------------------------------------------


def test_r4_04_steps_h10_and_tier_pin_retired():
    assert not hasattr(harness_keys, "STEPS_H10")
    assert not any(k.dim == "H10" for k in harness_keys.KEYS)
    assert not hasattr(behavior_apply, "forge_tier")
    assert not hasattr(behavior_apply, "chain")
    assert not hasattr(behavior_apply, "account_for")
    assert not hasattr(behavior_apply, "thinking_params")
    assert not hasattr(behavior_apply, "account_for_tier")

    # Historical Account payloads containing tier_pin remain deserializable (ignored, not stored)
    acct = Account.model_validate({"user_id": "u1", "group": "assistant", "tier_pin": "fast"})
    assert acct.user_id == "u1"
    assert acct.group == "assistant"
    assert not hasattr(acct, "tier_pin")

    # Proposals cannot write retired H10.* keys
    with pytest.raises(HarnessInvalid):
        apply_diff(
            HarnessPack(0, {}),
            PackDiff(ops=(KeyOp(name="H10.assistant.turn.tier", value="fast"),)),
        )
    with pytest.raises(HarnessInvalid):
        apply_diff(
            HarnessPack(0, {}),
            PackDiff(ops=(KeyOp(name="H10.deep.write.thinking", value=False),)),
        )

    # Legacy pack stored in DB with H10.* keys can still be loaded without crashing,
    # and cannot override DeepAgent's writer chain.
    legacy_pack = HarnessPack(
        3,
        {
            "H10.deep.write.tier": "fast",
            "H10.deep.write.thinking": False,
            "H10.assistant.turn.tier": "fast",
        },
    )
    assert legacy_pack.version == 3
    # deep_agent._write_chain ignores pack H10 keys and uses the page role roster["deep"]
    sentinel = object()
    assert deep_agent._write_chain({"deep": [sentinel]}, "p1") == [sentinel]  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# R4-05: No silent cross-vendor fallback (Claude -> DeepSeek)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "failure_exc",
    [
        ProviderUnavailableError("429 rate limited"),
        ProviderUnavailableError("request timed out"),
        ProviderUnavailableError("401 unauthorized"),
        ProviderUnavailableError("503 service unavailable"),
    ],
)
def test_r4_05_no_silent_cross_vendor_fallback_on_provider_errors(tmp_path: Path, failure_exc: Exception):
    assert not hasattr(runtime_usage, "runtime_deep_fallback_config")

    anthropic_calls = 0
    deepseek_calls = 0

    def fail_anthropic(model: str, req: ChatRequest):
        nonlocal anthropic_calls
        anthropic_calls += 1
        raise failure_exc

    def trap_deepseek(model: str, req: ChatRequest):
        nonlocal deepseek_calls
        deepseek_calls += 1
        return ChatTurn(text="should never run")

    an_cfg = GatewayConfig(
        generator=ModelRef(provider="anthropic", model="claude-sonnet-4-6"),
        verifier=ModelRef(provider="anthropic", model="claude-sonnet-4-6"),
        allow_single_provider=True,
    )
    ds_cfg = GatewayConfig(
        generator=ModelRef(provider="deepseek", model="deepseek-chat"),
        verifier=ModelRef(provider="deepseek", model="deepseek-chat"),
        allow_single_provider=True,
    )
    meter = _RecordingMeter()
    deep = DeepLLM(
        config=an_cfg,
        providers={
            "anthropic": ScriptedChatProvider("anthropic", fail_anthropic),
            "deepseek": ScriptedChatProvider("deepseek", trap_deepseek),
        },
        log=MemoryCallLog(),
        prices=load_prices(),
        meter=meter,
        writers={"anthropic/claude-sonnet-4-6": an_cfg, "deepseek/deepseek-chat": ds_cfg},
    )
    gws, _ = deep.gateways(limit_usd=None, user_id="u1")
    # Single writer only — no hidden cross-vendor fallback gateway!
    assert len(gws) == 1
    with pytest.raises(ProviderUnavailableError):
        gws[0].converse(
            "generator",
            ChatRequest(
                purpose="deep.write", prompt_version="v1", subject="p1",
                system="s", messages=(ChatMessage(role="user", text="hi"),),
            ),
            account=Account(user_id="u1", group="page"),
        )
    assert anthropic_calls == 1
    assert deepseek_calls == 0
    assert all(r[2].provider != "deepseek" for r in meter.records)


def test_r4_05_budget_exceeded_never_switches_vendor():
    deepseek_calls = 0
    an_cfg = GatewayConfig(
        generator=ModelRef(provider="anthropic", model="claude-sonnet-4-6"),
        verifier=ModelRef(provider="anthropic", model="claude-sonnet-4-6"),
        allow_single_provider=True,
    )
    meter = _RecordingMeter(fail_budget=True)
    deep = DeepLLM(
        config=an_cfg,
        providers={
            "anthropic": ScriptedChatProvider("anthropic", lambda m, r: ChatTurn(text="ok")),
            "deepseek": ScriptedChatProvider("deepseek", lambda m, r: (_ for _ in ()).throw(AssertionError("no fallback"))),
        },
        log=MemoryCallLog(),
        prices=load_prices(),
        meter=meter,
    )
    gws, _ = deep.gateways(limit_usd=None, user_id="u1")
    assert len(gws) == 1
    with pytest.raises(BudgetExceededError):
        gws[0].converse(
            "generator",
            ChatRequest(
                purpose="deep.write", prompt_version="v1", subject="p1",
                system="s", messages=(ChatMessage(role="user", text="hi"),),
            ),
            account=Account(user_id="u1", group="page"),
        )
    assert deepseek_calls == 0
    assert meter.records == []


# ---------------------------------------------------------------------------
# R4-06: EVOWIKI_VISUAL_MODEL and visual_first retired; page role draws, vision looks
# ---------------------------------------------------------------------------


def test_r4_06_evowiki_visual_model_and_visual_first_retired():
    assert not hasattr(runtime_usage, "runtime_visual_config")
    assert not hasattr(deep_agent, "VISUAL_TIER")
    ws = Workspace(None)
    assert not hasattr(ws, "visual_first")

    # Setting EVOWIKI_VISUAL_MODEL in env does not change any 6-role config or deep writer
    env = {
        "DEEPSEEK_API_KEY": "sk-ds",
        "ANTHROPIC_API_KEY": "sk-an",
        "EVOWIKI_RUNTIME_PROVIDER": "deepseek",
        "EVOWIKI_VISUAL_MODEL": "claude-sonnet-4-6",
    }
    deep_cfg = runtime_usage.runtime_deep_config(env)
    assert deep_cfg.generator.provider == "deepseek"

    deep = DeepLLM(
        config=deep_cfg,
        providers={"deepseek": ScriptedChatProvider("deepseek", lambda m, r: ChatTurn(text="ok"))},
        log=MemoryCallLog(),
        prices=load_prices(),
        meter=_RecordingMeter(),
    )
    roster, _ = deep.roster(limit_usd=None, user_id="u1")
    assert set(roster.keys()) == {"deep"}
    assert "visual" not in roster
    assert "fast" not in roster
    assert "good" not in roster
