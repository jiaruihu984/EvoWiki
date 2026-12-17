import json
from datetime import date

import pytest

from evowiki.llm import live_models
from evowiki.llm.catalog import model_specs

ENV = {"GEMINI_API_KEY": "synthetic-gemini", "ANTHROPIC_API_KEY": "synthetic-anthropic"}
TABLE = {
    "gemini/gemini-3.1-pro-preview": {"mode": "chat", "input_cost_per_token": 2e-6, "output_cost_per_token": 12e-6,
                                      "cache_read_input_token_cost": 2e-7, "supports_reasoning": True, "supports_vision": True},
    "gemini/gemini-9-flash": {"mode": "chat", "input_cost_per_token": 1e-7, "output_cost_per_token": 4e-7, "supports_reasoning": True},
    "gemini/gemini-2.0-flash": {"mode": "chat", "input_cost_per_token": 1e-7, "output_cost_per_token": 4e-7, "deprecation_date": "2026-02-01"},
    "gemini/gemini-embedding-001": {"mode": "embedding", "input_cost_per_token": 1e-7, "output_cost_per_token": 0},
    "gemini/gemini-2.5-flash-preview-tts": {"mode": "chat", "input_cost_per_token": 1e-7, "output_cost_per_token": 1e-6},
    "gemini/lyria-3": {"mode": "chat", "input_cost_per_token": 1e-7, "output_cost_per_token": 4e-7},
    "gemini/gemini-flash-latest": {"mode": "chat", "input_cost_per_token": 1e-7, "output_cost_per_token": 4e-7},
    "claude-opus-9": {"mode": "chat", "input_cost_per_token": 5e-6, "output_cost_per_token": 25e-6, "supports_reasoning": True},
}
GEMINI = {"data": [{"id": f"models/{m}"} for m in ("gemini-3.1-pro-preview", "gemini-9-flash", "gemini-2.0-flash",
                                                     "gemini-embedding-001", "gemini-2.5-flash-preview-tts", "gemini-unpriced",
                                                     "lyria-3", "gemini-flash-latest")]}


def fake(anthropic_fails=False, table=TABLE):
    calls = []

    def get(url, headers):
        calls.append(url)
        if url == live_models.LITELLM_URL:
            if table is None:
                raise OSError("offline")
            return table
        if "googleapis" in url:
            assert headers["Authorization"] == "Bearer synthetic-gemini"
            return GEMINI
        if anthropic_fails:
            raise OSError("down")
        assert "after_id" not in url or url.endswith("after_id=claude-a")
        if "after_id" not in url:
            return {"data": [{"id": "claude-a"}], "has_more": True, "last_id": "claude-a"}
        return {"data": [{"id": "claude-opus-9"}], "has_more": False}
    return get, calls


def test_discover_keeps_priced_current_chat_models(tmp_path):
    get, _ = fake()
    out = live_models.discover(ENV, tmp_path, get, today=date(2026, 12, 2))
    assert out["models"] == {"anthropic": ["claude-opus-9"], "gemini": ["gemini-3.1-pro-preview", "gemini-9-flash"]}
    assert out["prices"]["gemini:gemini-3.1-pro-preview"] == pytest.approx(
        {"input_per_mtok": 2.0, "output_per_mtok": 12.0, "cache_read_per_mtok": 0.2})
    assert out["hints"]["gemini/gemini-3.1-pro-preview"]["vision"]


def test_a_failing_provider_keeps_its_built_in_models(tmp_path):
    get, _ = fake(anthropic_fails=True)
    assert live_models.refresh(ENV, tmp_path / "live.json", get)
    env = {**ENV, live_models.ENV: str(tmp_path / "live.json")}
    ids = [s.id for s in model_specs(env)]
    assert "gemini/gemini-9-flash" in ids and "anthropic/claude-opus-5-5" in ids
    assert not any(i.startswith("anthropic/claude-opus-9") for i in ids)


def test_catalog_lists_live_models_with_catalog_levels_and_live_prices(tmp_path):
    get, _ = fake()
    assert live_models.refresh(ENV, tmp_path / "live.json", get)
    env = {**ENV, live_models.ENV: str(tmp_path / "live.json")}
    specs = {s.id: s for s in model_specs(env)}
    assert specs["gemini/gemini-9-flash"].levels == ("default",)
    assert specs["gemini/gemini-3.1-pro-preview"].levels == ("low", "medium", "high")
    assert specs["gemini/gemini-3.1-pro-preview"].vision
    assert live_models.live_prices(env).price("anthropic", "claude-opus-9").output_per_mtok == pytest.approx(25.0)


def test_price_list_is_cached_for_a_day_and_its_copy_used_offline(tmp_path):
    get, calls = fake()
    live_models.discover(ENV, tmp_path, get)
    live_models.discover(ENV, tmp_path, get)
    assert calls.count(live_models.LITELLM_URL) == 1
    cache = tmp_path / "litellm-prices.json"
    old = cache.stat().st_mtime - 2 * live_models.PRICE_MAX_AGE_S
    import os
    os.utime(cache, (old, old))
    offline, _ = fake(table=None)
    assert live_models.discover(ENV, tmp_path, offline)["models"]["gemini"] == ["gemini-3.1-pro-preview", "gemini-9-flash"]


def test_no_price_list_at_all_leaves_the_built_in_catalog(tmp_path):
    get, _ = fake(table=None)
    env, worker = live_models.write(ENV, tmp_path / "live.json", get)
    worker.join(10)
    assert live_models.ENV not in env and not (tmp_path / "live.json").exists()
    assert json.dumps([s.id for s in model_specs(env)]) == json.dumps([s.id for s in model_specs(ENV)])


def test_startup_serves_the_last_file_without_waiting_on_the_network(tmp_path):
    import threading

    path = tmp_path / "live.json"
    get, _ = fake()
    assert live_models.refresh(ENV, path, get)
    release = threading.Event()

    def slow(url, headers):
        release.wait(10)
        return get(url, headers)
    env, worker = live_models.write(ENV, path, slow)
    assert env[live_models.ENV] == str(path) and worker.is_alive()
    assert "gemini/gemini-9-flash" in [s.id for s in model_specs(env)]
    release.set()
    worker.join(10)
