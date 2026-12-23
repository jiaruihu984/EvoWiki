"""T-08 routing, budget enforcement and live settings integration."""
import json
import os

import pytest

from evowiki.llm import budget, live_models
from evowiki.llm.catalog import PROVIDERS, reasoning_levels, supports_images
from evowiki.llm.prices import Price, PriceTable, load_prices
from evowiki.llm.usage import Account, BudgetExceededError, NullMeter, Usage, area_of
from evowiki.llm.usage_control import UsageControl
from evowiki.runtime.llm import runtime_env, runtime_gateway_config
from evowiki.runtime.llm_calls import purpose_group
from evowiki.runtime.models import default_model, runtime_model_configs
from evowiki.runtime.usage import area_default_configs, runtime_deep_config
from evowiki.store.usage import BudgetNotConfirmed, insert_usage, spend_by_group
from tests.runtime.helpers import T0
from tests.runtime.test_model_pick_everywhere import Picks
from tests.service import conftest
from tests.service.conftest import H, signup
from tests.service.test_assistant_models_api import _attempt

client = conftest.client
services = conftest.services
ACCOUNT = Account(user_id="u1", group="assistant")


def test_prices_and_capabilities():
    table = load_prices()
    assert table.cost("deepseek", "deepseek-v4-pro", 1000, 1000) == pytest.approx(.00528)
    assert table.cost("anthropic", "claude-sonnet-5-5", 1000, 1000) == pytest.approx(.012)
    assert table.price("kimi", "kimi-k3.1-pro")
    for model in ("gemini-3.5-flash", "gemini-4-hydrogen"):
        assert table.price("gemini", model)
        assert supports_images("gemini", model)
        assert reasoning_levels("gemini", model) == ("minimal", "low", "medium", "high")
    assert supports_images("anthropic", "claude-sonnet-5-5-20261001")
    assert "high" in reasoning_levels("deepseek", "deepseek-v4-pro")
    rates = PriceTable({"anthropic:a*": Price(1, 2), "anthropic:ab*": Price(2, 3)})
    assert rates.price("anthropic", "abc") == Price(2, 3)
    assert issubclass(BudgetNotConfirmed, BudgetExceededError)


def test_conservative_budget_and_live_rates():
    price = PriceTable({"anthropic:test": Price(2, 1, cache_write_per_mtok=2.5)})
    text = "hello" * 50
    meter = budget.JobBudget((budget.estimate_tokens(text) * 4 + 10.5) / 1e6)
    assert budget.output_cap(meter, ACCOUNT, price, "anthropic", "test", text).tokens == 10
    rates = live_models._price({"input_cost_per_token": 1e-6, "output_cost_per_token": 5e-6,
                                "input_cost_per_token_above_200k_tokens": 2e-6,
                                "output_cost_per_token_above_200k_tokens": 7e-6,
                                "cache_creation_input_token_cost_above_1hr": 2e-6})
    assert rates["cache_write_1h_per_mtok"] == 2
    assert Price(**rates).prompt_factor(200001) == 2


def test_tiers_and_groups():
    env = {"DEEPSEEK_API_KEY": "fake", "EVOWIKI_RUNTIME_PROVIDER": "deepseek"}
    config = runtime_gateway_config(env)
    areas = area_default_configs(env)
    picks = Picks(None)
    control = UsageControl(NullMeter(), load_prices(), tiers=picks, model_configs=runtime_model_configs(env),
                           default_model=default_model(config), area_defaults=areas)
    assert control.config_for(ACCOUNT, config) == areas["assistant"]
    picks.model = "deepseek/deepseek-v4-flash"
    assert control.config_for(ACCOUNT, config).generator.model == "deepseek-v4-flash"
    picks.model = None
    assert control.config_for(Account(user_id="u1", group="curator"), config, "assistant.compact") == areas["background"]
    for purpose in ("assistant.compact", "memory.autodream"):
        assert area_of(purpose_group(purpose)) == "background"
    for purpose in ("goals.intake", "goals.enter"):
        assert area_of(purpose_group(purpose)) == "planner"
    assert purpose_group("rsi.experience.digest") == "rsi"
    assert runtime_deep_config(runtime_env({"EVOWIKI_DEEP_MODEL": "   "})) == runtime_deep_config({})
    assert runtime_gateway_config({"EVOWIKI_RUNTIME_MODEL": "  "}) == runtime_gateway_config({})


def test_live_callback(tmp_path, monkeypatch):
    path = tmp_path / "live.json"
    seen = []
    monkeypatch.setattr(live_models, "discover", lambda *_: {"models": {}, "prices": {}, "hints": {}})
    _, worker = live_models.write({}, path, on_updated=lambda: seen.append(path.is_file()))
    worker.join()
    assert seen == [True]


def test_unpriced_usage(client, services):
    signup(client)
    with services.pool.connection() as conn:
        for count in (0, 1):
            usage = Usage(provider="p", model="m", input_tokens=count, output_tokens=0)
            insert_usage(conn, ACCOUNT, "test", usage, replayed=False, ts=T0)
            assert spend_by_group(conn, "u1", T0)["assistant"].unpriced_calls == count


def test_provider_rotation(client, services, monkeypatch, tmp_path):
    signup(client)
    envfile = tmp_path / ".env"
    envfile.write_text("OTHER=keep", encoding="utf8")
    for spec in PROVIDERS.values():
        monkeypatch.delenv(spec.key_env, raising=False)
    monkeypatch.setenv("EVOWIKI_ENV_FILE", str(envfile))
    key = "AIzaSyD1234567890x9K2"
    monkeypatch.setenv("GEMINI_API_KEY", key)
    cache = tmp_path / "live.json"
    cache.write_text(json.dumps({"models": {"gemini": ["gemini-test"]}, "prices": {},
                                 "hints": {"gemini/gemini-test": {"vision": True}}}), encoding="utf8")
    monkeypatch.setenv(live_models.ENV, str(cache))
    services.refresh_models()
    url = "/wiki/setup/providers"
    headers = H("u1")
    response = client.get(url, headers=headers)
    assert response.status_code == 200 and key not in response.text and "AIza...x9K2" in response.text

    def row(data):
        return next(m for m in data["by_provider"]["gemini"] if m["name"] == "gemini-test")

    for n, status in enumerate((401, 403), 1):
        _attempt(services.pool, "gemini", "gemini-test", "ProviderRejectedError", f"HTTP {status}", n)
        services.clock.advance(minutes=2)
        assert not row(client.get("/assistant/models", headers=headers).json())["available"]
        if status == 401:
            update = {"provider": "gemini", "api_key": "new-fake-secret"}
            assert client.post(url, headers=headers, json=update).status_code == 200
            assert client.post(url, headers=headers, json={**update, "api_key": " "}).status_code == 422
            assert os.environ["GEMINI_API_KEY"] == "new-fake-secret"
            assert "new-fake-secret" in envfile.read_text()
            data = client.get("/assistant/models", headers=headers).json()
        else:
            data = client.post("/assistant/models/refresh", headers=headers).json()
        model = row(data)
        assert model["available"] and model["disabled_reason"] is None
        assert model["supports_vision"] and model["label"] == "gemini-test"
        assert model["reasoning_levels"] == ["default"]
    assert client.post(url, headers=headers, json={"provider": "gemini", "delete": True}).status_code == 200
    assert "GEMINI_API_KEY" not in os.environ and envfile.read_text().strip() == "OTHER=keep"


def test_page_default_and_hot_reload(db_url, pool, monkeypatch):
    from evowiki.service import deps
    from evowiki.store.usage import set_model_choice
    from tests.runtime.helpers import FixedClock, make_user, seed_runtime

    seed_runtime(pool)
    make_user(pool, "writer")
    env = {"EVOWIKI_DATABASE_URL": db_url, "EVOWIKI_EMBEDDER": "hash",
           "ANTHROPIC_API_KEY": "fake", "DEEPSEEK_API_KEY": "fake",
           "EVOWIKI_DEEP_MODEL": "claude-opus-5-5", "EVOWIKI_ENABLE_LAB": "true",
           "EVOWIKI_VISUAL_MODEL": "claude-sonnet-5-5"}

    def providers(_):
        return {"anthropic": object(), "deepseek": object()}

    monkeypatch.setattr(deps, "runtime_providers", providers)
    svc = deps.build_services(env, clock=FixedClock(T0))
    try:
        llm = svc.deep.llm
        assert llm.writer_config("writer").generator.model == "claude-opus-5-5"
        # R4-05: single writer only, no silent cross-vendor fallback
        assert len(llm.gateways(.1, "writer")[0]) == 1
        # R4-06: EVOWIKI_VISUAL_MODEL is ignored; roster has only "deep"
        roster, _ = llm.roster(.1, "writer")
        assert set(roster) == {"deep"}
        with pool.connection() as conn:
            set_model_choice(conn, "writer", ("page",), "deepseek/deepseek-v4-pro", "high", now=T0)
        assert deps._writer_off_peak(svc, "writer")
        account = Account(user_id="writer", group="page")
        assert svc.deep.forge.gateway.route_provider("generator", account) == "deepseek"
        gws, meter = llm.gateways(.1, "writer")
        assert gws[0].route_provider("generator") == "deepseek"
        assert gws[0]._usage.meter is meter
        svc.refresh_models({**env, "EVOWIKI_DEEP_MODEL": "  ", "EVOWIKI_ANTHROPIC_MODELS": "custom"})
        assert svc.deep.llm.config.generator.model == "claude-sonnet-5-5"
        assert "anthropic/custom" in svc.gateway._usage.model_configs
        assert svc.assistant.turn_deps.gateway is svc.gateway
    finally:
        svc.pool.close()
