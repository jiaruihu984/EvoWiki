"""Wave 2 closure tests for C13 (llm part), C16 (vendor-agnostic cleanup), C17 (tier shell removal),
and C18 (backend onboarding area='all' + unified 409 model_no_vision)."""

from __future__ import annotations

import importlib.util
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from evowiki.assistant import attachments, compact
from evowiki.conversation.session import SessionInfo, SessionState, Turn
from evowiki.forge.binding import ForgeConverse
from evowiki.llm import catalog, exposure, prices, usage_control
from evowiki.llm.chat import ChatMessage, ChatRequest, ChatResponse, ChatTurn, ToolDef
from evowiki.llm.gateway import Gateway
from evowiki.llm.log import CallLog
from evowiki.llm.models import ModelRef
from evowiki.llm.providers.anthropic import AnthropicProvider
from evowiki.llm.providers.openai_compatible import (
    GLM_NO_TOOLS_INSTRUCTION,
    OpenAICompatibleProvider,
)
from evowiki.llm.usage import Account, NullMeter
from evowiki.llm.usage_control import UsageControl
from evowiki.runtime import llm as runtime_llm
from evowiki.runtime import usage as runtime_usage
from evowiki.service import capabilities as cap_mod
from evowiki.service import engine
from evowiki.sources.importer import ImportDeps
from evowiki.sources.vision import NoVision
from evowiki.store import usage as store_usage

T0 = datetime(2026, 12, 22, 10, 0, tzinfo=UTC)


# ---------------------------------------------------------------------------
# drop_block removed, openai_compatible moved, GLM keeps tools on none
# ---------------------------------------------------------------------------


def test_c13_drop_block_removed_and_openai_compatible_moved():
    assert not hasattr(exposure, "DROPS_STALE_THINKING")
    assert importlib.util.find_spec("evowiki.llm.openai_compatible") is None
    assert importlib.util.find_spec("evowiki.llm.providers.openai_compatible") is not None

    captured: dict = {}

    def create(**kwargs):
        captured.update(kwargs)
        return SimpleNamespace(
            stop_reason="end_turn",
            stop_details=None,
            model="claude-haiku-5-5",
            content=[SimpleNamespace(type="text", text="ok")],
            usage=SimpleNamespace(input_tokens=10, output_tokens=5),
        )

    client = SimpleNamespace(beta=SimpleNamespace(messages=SimpleNamespace(create=create)))
    req = ChatRequest(
        purpose="assistant.turn",
        prompt_version="v1",
        subject="s1",
        system="SYS",
        messages=(ChatMessage(role="user", text="hi"),),
    )
    AnthropicProvider(client=client).chat("claude-haiku-5-5", req)
    assert "betas" not in captured
    assert "thinking" not in captured


def test_c13_glm_tool_choice_none_keeps_tools_intact_for_prompt_cache():
    captured: list[dict] = []

    def create(**kwargs):
        captured.append(kwargs)
        return SimpleNamespace(
            model="glm-5.3",
            choices=[SimpleNamespace(finish_reason="stop", message=SimpleNamespace(
                content="最终答案", refusal=None, tool_calls=None, reasoning_content=None))],
            usage=SimpleNamespace(prompt_tokens=20, completion_tokens=5),
        )

    client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
    prov = OpenAICompatibleProvider(name="glm", client=client)
    tools = (
        ToolDef(name="read_page", description="读页", parameters={"type": "object", "properties": {}}),
        ToolDef(name="call_tool", description="调冷工具", parameters={"type": "object", "properties": {}}),
    )
    req_auto = ChatRequest(
        purpose="assistant.turn", prompt_version="v1", subject="s1", system="SYS",
        messages=(ChatMessage(role="user", text="hello"),),
        tools=tools, tool_choice="auto",
    )
    req_none = req_auto.model_copy(update={"tool_choice": "none"})

    prov.chat("glm-5.3", req_auto)
    prov.chat("glm-5.3", req_none)

    # Byte-0 tools prefix MUST be identical between auto and none calls!
    assert captured[1]["tools"] == captured[0]["tools"]
    assert captured[1]["tool_choice"] == "auto"
    assert captured[1]["messages"][:-1] == captured[0]["messages"]
    assert captured[1]["messages"][-1] == {"role": "user", "content": GLM_NO_TOOLS_INSTRUCTION}


# ---------------------------------------------------------------------------
# Zero Anthropic hijack when ONLY DeepSeek or ONLY OpenAI is configured
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("env", "expected_provider", "expected_vision_cap"),
    [
        ({"DEEPSEEK_API_KEY": "sk-ds-only", "EVOWIKI_IMPROVER_MODEL": "claude-opus-5-5"}, "deepseek", False),
        ({"OPENAI_API_KEY": "sk-oa-only", "EVOWIKI_IMPROVER_MODEL": "claude-opus-5-5"}, "openai", True),
    ],
)
def test_c16_single_vendor_env_zero_anthropic_attempts_across_routing_forge_and_capabilities(
    tmp_path, monkeypatch, env, expected_provider, expected_vision_cap
):
    for key in ("ANTHROPIC_API_KEY", "DEEPSEEK_API_KEY", "OPENAI_API_KEY", "GEMINI_API_KEY",
                "MOONSHOT_API_KEY", "ZAI_API_KEY", "EVOWIKI_COMPATIBLE_API_KEY",
                "EVOWIKI_RUNTIME_PROVIDER", "EVOWIKI_IMPROVER_MODEL", "EVOWIKI_LAYOUT_PYTHON"):
        monkeypatch.delenv(key, raising=False)
    for k, v in env.items():
        monkeypatch.setenv(k, v)

    assert not hasattr(runtime_usage, "runtime_improver_ref")

    # 1. Runtime gateway, deep config, and all 5 non-vision area defaults stay strictly on configured vendor
    gw_cfg = runtime_llm.runtime_gateway_config(env)
    assert gw_cfg.generator.provider == expected_provider
    assert gw_cfg.verifier.provider == expected_provider

    deep_cfg = runtime_usage.runtime_deep_config(env)
    assert deep_cfg.generator.provider == expected_provider
    assert deep_cfg.verifier.provider == expected_provider

    areas = runtime_usage.area_default_configs(env)
    assert "vision" not in areas
    for area, cfg in areas.items():
        assert cfg.generator.provider == expected_provider, f"{area} leaked to {cfg.generator.provider}"
        assert cfg.verifier.provider == expected_provider

    # 2. ForgeConverse for forge.tool and forge.patch never switches to Anthropic
    seen_providers: list[str] = []

    class _Prov:
        def __init__(self, name: str):
            self.name = name

        def chat(self, model, request):
            seen_providers.append(self.name)
            return ChatResponse(turn=ChatTurn(text="ok"), model_version=model, input_tokens=5, output_tokens=2)

    gw = Gateway(
        gw_cfg,
        CallLog(tmp_path / "calls.jsonl"),
        mode="record",
        providers={expected_provider: _Prov(expected_provider)},
        usage=UsageControl(NullMeter(), prices.load_prices(), area_defaults=areas),
        clock=lambda: T0,
    )
    for purpose in ("forge.tool", "forge.patch"):
        req = ChatRequest(
            purpose=purpose, prompt_version="v1", subject="cand",
            system="sys", messages=(ChatMessage(role="user", text="build"),),
        )
        ForgeConverse(gw, Account(user_id="u1", group="rsi"))(req)
    assert seen_providers == [expected_provider, expected_provider]

    # 3. Capabilities scanned-page recognition checks vision capability vendor-agnostically
    monkeypatch.setattr(cap_mod, "wasi_available", lambda: False)
    svc = SimpleNamespace(gateway=gw, deep=SimpleNamespace(llm=gw), library=SimpleNamespace(list=lambda: [object()]))
    report = cap_mod.capabilities(svc, env)
    scan_row = next(r for r in report["features"] if r["name"] == "扫描页识别")
    assert scan_row["configured"] is expected_vision_cap
    assert "ANTHROPIC_API_KEY" not in scan_row["detail"]


def test_c16_retired_aliases_catalog_attachments_compact_engine_and_sources():
    # Catalog: no hardcoded fast/deep model constants
    for name in ("DEFAULT_RUNTIME_FAST_MODEL", "DEFAULT_DEEPSEEK_FAST_MODEL", "DEFAULT_DEEP_MODEL"):
        assert not hasattr(catalog, name)

    # Prices: retired aliases do not resolve
    assert prices.canonical_model_key("anthropic-think", "claude-sonnet-5-5") == ("anthropic-think", "claude-sonnet-5-5")
    assert prices.canonical_model_key("deepseek-nothink", "deepseek-v4-pro") == ("deepseek-nothink", "deepseek-v4-pro")
    assert prices.load_prices().price("anthropic-think", "claude-sonnet-5-5") is None
    assert prices.load_prices().price("deepseek-nothink", "deepseek-v4-pro") is None

    # Attachments: no duplicate CONTEXT_WINDOWS dict, delegates to llm.catalog.context_window
    assert not hasattr(attachments, "CONTEXT_WINDOWS")
    assert attachments.window("anthropic", "claude-sonnet-5-5") == catalog.context_window("anthropic", "claude-sonnet-5-5")
    assert attachments.window("openai", "gpt-5.2") == catalog.context_window("openai", "gpt-5.2")

    # Compact: no hardcoded temperature=0
    st = SessionState(
        info=SessionInfo(session_id="s1", user_id="u1", page_id="p1", note_concept_id=None, created_at=T0),
        summary="",
        first_kept=0,
        turns=(Turn(message_id="m1", user_text="hi", selection=None, answer="hello"),),
        messages=(),
        decisions={},
    )
    creq = compact.compact_request(st, cut=1)
    assert "temperature" not in creq.params

    # Engine: vendor-agnostic ref_label via catalog.PROVIDERS
    assert engine.ref_label(ModelRef(provider="anthropic", model="claude-sonnet-5-5")) == "Anthropic · claude-sonnet-5-5"
    assert engine.ref_label(ModelRef(provider="openai", model="gpt-5.2")) == "OpenAI · gpt-5.2"
    assert engine.ref_label(ModelRef(provider="deepseek", model="deepseek-v4-pro")) == "DeepSeek · deepseek-v4-pro"

    # Sources: ImportDeps exposes vendor-agnostic `vision` field
    deps = ImportDeps(
        pool=None,  # type: ignore[arg-type]
        embedder=None,  # type: ignore[arg-type]
        llm_for=lambda _u: None,
        local=NoVision(),
        assistant_sees_images=lambda _u: False,
        clock=lambda: T0,  # type: ignore[arg-type]
        new_id=lambda: "id1",
        vision=NoVision(),
    )
    assert isinstance(deps.vision, NoVision)
    assert "claude" not in vars(deps)


# ---------------------------------------------------------------------------
# fast/good tier shell removed across usage_control, store.usage, runtime.llm
# ---------------------------------------------------------------------------


def test_c17_fast_good_tier_shell_removed():
    for sym in ("DEFAULT_TIERS", "DEFAULT_PURPOSE_TIERS", "TIERS", "TierSource", "DefaultTiers", "tier_for"):
        assert not hasattr(usage_control, sym)
    assert not hasattr(store_usage, "chosen_tiers")
    assert not hasattr(store_usage.PgUsageMeter, "chosen_tier")
    assert not hasattr(store_usage.PgUsageMeter, "tier_for")
    assert not hasattr(runtime_llm, "RUNTIME_TIMEOUT_FAST_S")
    assert not hasattr(runtime_llm, "RUNTIME_TIMEOUT_GOOD_S")
    assert runtime_llm.runtime_timeout("assistant.turn") == 180.0
    assert runtime_llm.runtime_timeout("deep.write") == 300.0
