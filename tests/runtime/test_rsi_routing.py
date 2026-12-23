from types import SimpleNamespace

import pytest
from pydantic import BaseModel

from evowiki.forge.binding import ForgeConverse
from evowiki.llm.chat import ChatRequest, ChatResponse, ChatTurn
from evowiki.llm.gateway import Gateway
from evowiki.llm.log import CallLog
from evowiki.llm.models import GatewayConfig, LLMRequest, ModelRef, ProviderResponse
from evowiki.llm.prices import Price, PriceTable
from evowiki.llm.usage import Account
from evowiki.llm.usage_control import UsageControl
from evowiki.runtime import llm as runtime_llm
from evowiki.runtime import usage as runtime_usage


class Answer(BaseModel):
    value: int


class Provider:
    def chat(self, model, request):
        return ChatResponse(turn=ChatTurn(text="done"), model_version=model,
                            input_tokens=100, output_tokens=10)

    def complete(self, model, request, json_schema):
        return ProviderResponse(raw_output='{"verdict":"no_conflict","value":1}',
                                model_version=model, input_tokens=100, output_tokens=10)


class _Picks:
    def __init__(self, picks):
        self._picks = picks

    def model_pick(self, account):
        from evowiki.llm.usage import area_of

        return self._picks.get(area_of(account.group), (None, None))


@pytest.fixture
def gateway(tmp_path, monkeypatch):
    monkeypatch.setenv("DEEPSEEK_API_KEY", "fake-ds-key")
    monkeypatch.setenv("EVOWIKI_IMPROVER_MODEL", "claude-opus-5-5")
    ds_ref = ModelRef(provider="deepseek", model="deepseek-v4-pro")
    rsi_ref = ModelRef(provider="openai", model="gpt-5.2")
    ds_cfg = GatewayConfig(generator=ds_ref, verifier=ds_ref, allow_single_provider=True)
    rsi_cfg = GatewayConfig(generator=rsi_ref, verifier=rsi_ref, allow_single_provider=True)
    meter = SimpleNamespace(check=lambda a: None, record=lambda *a, **kw: None)
    usage = UsageControl(
        meter,
        PriceTable({"deepseek:deepseek-v4-pro": Price(1, 2), "openai:gpt-5.2": Price(1, 2)}),
        tiers=_Picks({"rsi": ("openai/gpt-5.2", None)}),
        model_configs={"deepseek/deepseek-v4-pro": ds_cfg, "openai/gpt-5.2": rsi_cfg},
        area_defaults={"assistant": ds_cfg, "planner": ds_cfg, "page": ds_cfg,
                       "background": ds_cfg, "rsi": ds_cfg},
    )
    return Gateway(ds_cfg, CallLog(tmp_path / "calls.jsonl"), mode="record", usage=usage,
                   providers={"deepseek": Provider(), "openai": Provider()})


@pytest.mark.parametrize("purpose", ["forge.tool", "forge.patch"])
def test_rsi_forge_routes_via_rsi_role_never_hijacking_to_anthropic(gateway, purpose):
    req = ChatRequest(purpose=purpose, prompt_version="test", subject="candidate",
                      system="", messages=[{"role": "user", "text": "build"}])
    _, call = ForgeConverse(gateway, Account(user_id="u", group="rsi"))(req)
    assert (call.provider, call.model) == ("openai", "gpt-5.2")
    assert call.cost is not None and call.cost > 0
    assert gateway.route_ref("generator", Account(user_id="u", group="assistant")).model == "deepseek-v4-pro"


def test_runtime_improver_ref_retired():
    assert not hasattr(runtime_usage, "runtime_improver_ref")


def test_pinned_gateway_keeps_logging_and_does_not_change_judge(gateway):
    ref = ModelRef(provider="openai", model="gpt-5.2", reasoning_effort="high")
    pinned = gateway.with_model(ref)
    req = LLMRequest(purpose="teach.rule_conflict", prompt_version="test", subject="u", system="", prompt="x")
    _, call = pinned.call("generator", req, Answer, account=Account(user_id="u", group="other"))
    assert call.model == "gpt-5.2" and call.user_id == "u"
    assert gateway._log.get(call.input_hash).id == call.id
    from evowiki.harness.judge import judge_gateway

    judge_ref = ModelRef(provider="deepseek", model="judge-test")
    llm = SimpleNamespace(log=gateway._log, meter=gateway._usage.meter,
                          prices=gateway._usage.prices, clock=None, attempts=None, requests=None)
    judge = judge_gateway(llm, judge_ref, providers={"deepseek": Provider()})
    _, judged = judge.call("generator", req.model_copy(update={"purpose": "rsi.h.judge"}), Answer,
                          account=Account(user_id="u", group="rsi"))
    assert (judged.provider, judged.model) == ("deepseek", "judge-test")


def test_product_forge_keeps_its_model(gateway):
    req = ChatRequest(purpose="forge.tool", prompt_version="test", subject="product",
                      system="", messages=[{"role": "user", "text": "build"}])
    _, call = ForgeConverse(gateway, Account(user_id="u", group="page"))(req)
    assert (call.provider, call.model) == ("deepseek", "deepseek-v4-pro")


def test_single_provider_factory_builds_anthropic_without_fake_alias(monkeypatch):
    monkeypatch.setattr(runtime_llm, "_anthropic_client", lambda env: object())
    monkeypatch.setattr(runtime_llm, "AnthropicProvider", lambda **kw: SimpleNamespace(**kw))
    providers = runtime_llm.runtime_providers({"ANTHROPIC_API_KEY": "fake"})
    assert set(providers) == {"anthropic"}
    assert providers["anthropic"].effort == "low"
