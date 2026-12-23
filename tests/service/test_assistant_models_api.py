"""Concrete model/reasoning selection over disposable PostgreSQL; never calls an API."""
from datetime import UTC

import pytest
from fastapi.testclient import TestClient
from psycopg.types.json import Jsonb

from evowiki.llm.catalog import model_specs
from evowiki.llm.usage import Account
from evowiki.runtime.models import NO_BALANCE, ModelChoice
from evowiki.service.app import create_app
from evowiki.store.usage import PgUsageMeter, chosen_models, set_model_choice
from tests.runtime.helpers import T0, FixedClock
from tests.service.conftest import H, signup

DS = "deepseek/deepseek-v4-pro"
CLAUDE = "anthropic/claude-sonnet-5-5"
OPENAI = "openai/gpt-5.2"
CUSTOM = "openai_compatible/test-model"
GLM = "glm/glm-5.3"


@pytest.fixture
def unregistered_api(services):
    catalog = model_specs({"EVOWIKI_COMPATIBLE_MODEL": "test-model"})
    services.models = ModelChoice({DS: {}, CLAUDE: {}, OPENAI: {}, CUSTOM: {}, GLM: {}}, DS, catalog)
    return TestClient(create_app(services), base_url="http://127.0.0.1")


@pytest.fixture
def api(unregistered_api):
    signup(unregistered_api, "u1")
    return unregistered_api


def _attempt(pool, provider, model, error_type, message, n):
    with pool.connection() as conn:
        conn.execute(
            "insert into llm_attempt (id, input_hash, purpose, prompt_version, subject, provider, "
            "model, params, status, error_type, error_message, latency, ts) values "
            "(%s, 'h', 'assistant.turn', 'v', 's', %s, %s, %s, %s, %s, %s, 1, %s)",
            (f"att{n}", provider, model, Jsonb({}), "provider_error" if error_type else "accepted",
             error_type, message, T0.replace(minute=n)))


def _by_id(body):
    return {m["id"]: m for m in body["models"]}


def test_unregistered_user_cannot_pick_model(unregistered_api, services):
    response = unregistered_api.post("/assistant/model", json={"model": OPENAI}, headers=H("u1"))
    assert response.status_code == 404, response.text
    with services.pool.connection() as conn:
        assert chosen_models(conn, "u1") == {}


def test_catalog_has_separate_provider_model_and_reasoning(unregistered_api):
    response = unregistered_api.get("/assistant/models", headers=H("u1"))
    assert response.status_code == 200, response.text
    body = response.json()
    assert (body["current"], body["reasoning"]) == (DS, "low")
    rows = _by_id(body)
    assert {m["provider"] for m in rows.values()} == {
        "anthropic", "deepseek", "openai", "gemini", "kimi", "glm", "openai_compatible"}
    assert rows[OPENAI] == {
        "label": "gpt-5.2", "supports_vision": True, "disabled_reason": None,
        "reasoning_levels": ["none", "low", "medium", "high", "xhigh"],
        "id": OPENAI, "name": "gpt-5.2", "provider": "openai", "provider_name": "OpenAI",
        "available": True, "configured": True, "reason": "", "vision": True, "priced": True, "levels": [
            {"reasoning": "none", "name": "关闭"}, {"reasoning": "low", "name": "低"},
            {"reasoning": "medium", "name": "中"}, {"reasoning": "high", "name": "高"},
            {"reasoning": "xhigh", "name": "很高"}]}
    assert rows[CUSTOM]["levels"] == [{"reasoning": "default", "name": "默认"}]
    assert [level["reasoning"] for level in rows[GLM]["levels"]] == ["low", "high", "max"]
    assert rows[GLM]["available"]
    assert "tier" not in body


def test_pick_persists_model_and_reasoning_for_only_this_user(api, services):
    response = api.post("/assistant/model", json={"model": OPENAI, "reasoning": "xhigh"}, headers=H("u1"))
    assert response.status_code == 200, response.text
    assert (response.json()["current"], response.json()["reasoning"]) == (OPENAI, "xhigh")
    assert api.get("/assistant/models", headers=H("u1")).json()["reasoning"] == "xhigh"
    other = api.get("/assistant/models", headers=H("u2")).json()
    assert (other["current"], other["reasoning"]) == (DS, "low")
    meter = PgUsageMeter(services.pool, clock=FixedClock(T0), tz=UTC)
    account = Account(user_id="u1", group="assistant")
    assert meter.model_pick(account) == (OPENAI, "xhigh")
    assert meter.model_pick(Account(user_id="u2", group="assistant")) == (None, None)
    with services.pool.connection() as conn:
        assert chosen_models(conn, "u1") == {"assistant": OPENAI, "assistant.reasoning": "xhigh"}


def test_each_area_routes_its_own_pick(api, services):
    assert api.post("/assistant/model", json={"area": "page", "model": OPENAI, "reasoning": "high"},
                    headers=H("u1")).status_code == 200
    assert api.post("/assistant/model", json={"area": "rsi", "model": CLAUDE}, headers=H("u1")).status_code == 200
    body = api.get("/assistant/models", headers=H("u1")).json()
    assert (body["current"], body["reasoning"]) == (DS, "low")
    assert {a["area"]: (a["current"], a["reasoning"]) for a in body["areas"]} == {
        "page": (OPENAI, "high"), "assistant": (DS, "low"), "planner": (DS, "low"),
        "vision": (None, None), "background": (DS, "low"), "rsi": (CLAUDE, "low")}
    page = api.get("/assistant/models", params={"area": "page"}, headers=H("u1")).json()
    assert (page["current"], page["reasoning"]) == (OPENAI, "high")
    meter = PgUsageMeter(services.pool, clock=FixedClock(T0), tz=UTC)
    routed = {group: meter.model_pick(Account(user_id="u1", group=group))
              for group in ("page", "assistant", "diagnostic", "proactive", "rsi")}
    assert routed == {"page": (OPENAI, "high"), "assistant": (None, None),
                      "diagnostic": (None, None), "proactive": (None, None), "rsi": (CLAUDE, "low")}


def test_all_sets_every_area_from_the_assistant_pick(api):
    assert api.post("/assistant/model", json={"area": "page", "model": CLAUDE}, headers=H("u1")).status_code == 200
    # Non-vision model (DS): sets assistant, planner, page, background, rsi; leaves vision unset with hint.
    body = api.post("/assistant/model", json={"area": "all", "reasoning": "high"}, headers=H("u1")).json()
    assert {a["area"]: (a["current"], a["reasoning"]) for a in body["areas"]} == {
        **dict.fromkeys(("assistant", "planner", "page", "background", "rsi"), (DS, "high")),
        "vision": (None, None),
    }
    assert body["vision_needs_configuration"] is True
    assert body["vision_hint"]
    # Vision-capable model (OPENAI): configures all 6 roles including planner and vision.
    body_vis = api.post("/assistant/model", json={"area": "all", "model": OPENAI, "reasoning": "high"},
                        headers=H("u1")).json()
    assert {a["area"]: (a["current"], a["reasoning"]) for a in body_vis["areas"]} == {
        **dict.fromkeys(("assistant", "planner", "page", "vision", "background", "rsi"), (OPENAI, "high")),
    }
    assert body_vis["vision_needs_configuration"] is False
    assert body_vis["vision_hint"] is None


def test_migration_gives_every_area_the_former_single_pick(services):
    from pathlib import Path

    import evowiki.store
    sql = (Path(evowiki.store.__file__).parent / "migrations" / "0122_model_areas.sql").read_text(encoding="utf-8")
    with services.pool.connection() as conn:
        conn.execute("insert into usage_settings (user_id, updated_at, models) values (%s, %s, %s)",
                     ("old", T0, Jsonb({"assistant": OPENAI, "reasoning": "high"})))
        conn.execute(sql)
        assert chosen_models(conn, "old") == {
            **dict.fromkeys(("page", "assistant", "background", "rsi"), OPENAI),
            **dict.fromkeys(("page.reasoning", "assistant.reasoning", "background.reasoning",
                             "rsi.reasoning"), "high")}


def test_reasoning_only_validates_current_and_model_switch_resets_unsupported_level(api, services):
    assert api.post("/assistant/model", json={"reasoning": "max"}, headers=H("u1")).status_code == 200
    response = api.post("/assistant/model", json={"model": OPENAI}, headers=H("u1"))
    assert (response.json()["current"], response.json()["reasoning"]) == (OPENAI, "low")
    response = api.post("/assistant/model", json={"model": CUSTOM}, headers=H("u1"))
    assert (response.json()["current"], response.json()["reasoning"]) == (CUSTOM, "default")
    with services.pool.connection() as conn:
        assert chosen_models(conn, "u1") == {"assistant": CUSTOM, "assistant.reasoning": "default"}


def test_old_unsupported_level_can_be_reselected_for_the_same_model(api, services):
    with services.pool.connection() as conn:
        set_model_choice(conn, "u1", ("assistant",), CUSTOM, "low", now=T0)
    body = api.get("/assistant/models", headers=H("u1")).json()
    assert (body["current"], body["reasoning"]) == (CUSTOM, None)
    response = api.post("/assistant/model", json={"reasoning": "default"}, headers=H("u1"))
    assert response.status_code == 200, response.text
    with services.pool.connection() as conn:
        assert chosen_models(conn, "u1") == {"assistant": CUSTOM, "assistant.reasoning": "default"}


@pytest.mark.parametrize("body,status", [({}, 422), ({"tier": "fast"}, 422),
    ({"model": "gpt"}, 404), ({"model": OPENAI, "reasoning": "max"}, 409),
    ({"reasoning": "invalid"}, 409)])
def test_invalid_request_never_half_writes_choice(api, services, body, status):
    assert api.post("/assistant/model", json={"model": CLAUDE, "reasoning": "high"}, headers=H("u1")).status_code == 200
    response = api.post("/assistant/model", json=body, headers=H("u1"))
    assert response.status_code == status, response.text
    with services.pool.connection() as conn:
        assert chosen_models(conn, "u1") == {"assistant": CLAUDE, "assistant.reasoning": "high"}


def test_refusal_is_scoped_to_concrete_model_and_later_success_clears_it(api, services):
    _attempt(services.pool, "anthropic", "claude-sonnet-5-5", "ProviderRejectedError", "HTTP 402", 1)
    rows = _by_id(api.get("/assistant/models", headers=H("u1")).json())
    assert rows[CLAUDE]["configured"]
    assert (rows[CLAUDE]["available"], rows[CLAUDE]["reason"]) == (False, NO_BALANCE)
    response = api.post("/assistant/model", json={"model": CLAUDE}, headers=H("u1"))
    assert response.status_code == 409 and response.json()["detail"] == NO_BALANCE
    _attempt(services.pool, "openai", "different-model", "ProviderRejectedError", "HTTP 403", 2)
    assert _by_id(api.get("/assistant/models", headers=H("u1")).json())[OPENAI]["available"]
    _attempt(services.pool, "anthropic", "claude-sonnet-5-5", None, None, 3)
    assert _by_id(api.get("/assistant/models", headers=H("u1")).json())[CLAUDE]["available"]


def test_unconfigured_and_unpriced_models_are_disabled_with_reasons(api, services):
    old = services.models
    services.models = ModelChoice({DS: {}, OPENAI: {}}, DS, old.catalog, {OPENAI: "未配置价格"})
    rows = _by_id(api.get("/assistant/models", headers=H("u1")).json())
    assert not rows[CLAUDE]["configured"]
    assert (rows[CLAUDE]["available"], rows[CLAUDE]["reason"]) == (False, "未配置密钥")
    assert (rows[OPENAI]["available"], rows[OPENAI]["reason"]) == (False, "未配置价格")
    for model in (CLAUDE, OPENAI):
        assert api.post("/assistant/model", json={"model": model}, headers=H("u1")).status_code == 409


def test_removed_explicit_choice_never_silently_switches_provider(api, services):
    with services.pool.connection() as conn:
        set_model_choice(conn, "u1", ("assistant",), "claude", "high", now=T0)
    body = api.get("/assistant/models", headers=H("u1")).json()
    assert body["current"] == "claude" and body["reasoning"] is None
    assert api.post("/assistant/model", json={"reasoning": "low"}, headers=H("u1")).status_code == 409
    assert api.post("/assistant/model", json={"model": OPENAI}, headers=H("u1")).status_code == 200


def test_reasoning_only_rejects_disabled_current_model_without_writing(api, services):
    assert api.post("/assistant/model", json={"model": CLAUDE}, headers=H("u1")).status_code == 200
    _attempt(services.pool, "anthropic", "claude-sonnet-5-5", "ProviderRejectedError", "HTTP 403", 1)
    response = api.post("/assistant/model", json={"reasoning": "high"}, headers=H("u1"))
    assert response.status_code == 409
    with services.pool.connection() as conn:
        assert chosen_models(conn, "u1") == {"assistant": CLAUDE, "assistant.reasoning": "low"}


def test_configuration_restart_releases_old_bad_key_but_new_refusal_still_blocks(api, services):
    from dataclasses import replace


    services.models = replace(services.models, health_since=T0)
    _attempt(services.pool, "anthropic", "claude-sonnet-5-5", "ProviderRejectedError", "HTTP 401", 1)
    assert not _by_id(api.get("/assistant/models", headers=H("u1")).json())[CLAUDE]["available"]
    assert api.post("/assistant/model", json={"model": CLAUDE}, headers=H("u1")).status_code == 409

    # Native key save restarts build_services, capturing a new health epoch. Audit rows stay intact.
    services.models = replace(services.models, health_since=T0.replace(minute=2))
    restarted = TestClient(create_app(services), base_url="http://127.0.0.1")
    assert _by_id(restarted.get("/assistant/models", headers=H("u1")).json())[CLAUDE]["available"]
    picked = restarted.post("/assistant/model", json={"model": CLAUDE}, headers=H("u1"))
    assert picked.status_code == 200 and picked.json()["current"] == CLAUDE
    with services.pool.connection() as conn:
        assert conn.execute("select count(*) as n from llm_attempt where id='att1'").fetchone()["n"] == 1

    _attempt(services.pool, "anthropic", "claude-sonnet-5-5", "ProviderRejectedError", "HTTP 401", 3)
    rows = _by_id(restarted.get("/assistant/models", headers=H("u1")).json())
    assert not rows[CLAUDE]["available"] and rows[CLAUDE]["reason"] == "密钥无效，请更换密钥后重试"
    assert rows[DS]["available"]
    assert restarted.post("/assistant/model", json={"model": CLAUDE}, headers=H("u1")).status_code == 409
    assert restarted.get("/assistant/models", headers=H("u1")).json()["current"] == CLAUDE


def test_page_area_display_reasoning_only_post_and_writer_config_agree(pool):
    """when runtime default (Opus) != deep default (Sonnet) and user has no explicit
    page model pick, GET display, reasoning-only POST, and actual writer_config must agree."""
    from types import SimpleNamespace
    from unittest.mock import patch

    from evowiki.assistant.contracts import ModelIn
    from evowiki.runtime.models import runtime_writer_configs
    from evowiki.runtime.usage import runtime_deep_config
    from evowiki.service.routes_assistant import _models, pick_model
    from evowiki.service.wiring.llm_wiring import _model_gateway, build_deep, user_model
    from tests.runtime.helpers import make_user

    make_user(pool, "u1")
    env = {
        "ANTHROPIC_API_KEY": "fake-local",
        "EVOWIKI_RUNTIME_MODEL": "claude-opus-5-5",
        "EVOWIKI_DEEP_MODEL": "claude-sonnet-5-5",
    }
    providers = {"anthropic": object()}
    clock = FixedClock(T0)
    with patch("evowiki.service.deps.runtime_providers", return_value=providers):
        _, choice, _, (_config, _, prices, meter) = _model_gateway(env, pool, clock, None, False)
    deep = build_deep(
        pool, runtime_deep_config(env), providers, meter, prices, clock,
        pick=user_model(pool, choice.configs, choice.default, "page"),
        writers=runtime_writer_configs(env), model_tiers=choice.configs,
    )
    svc = SimpleNamespace(pool=pool, models=choice, clock=clock)

    # 1. GET display matches actual writer_config before any explicit selection
    shown_page = _models(svc, "u1", "page")
    shown_assistant = _models(svc, "u1", "assistant")
    before = deep.llm.writer_config("u1").generator
    assert shown_assistant.current == "anthropic/claude-opus-5-5"
    assert shown_page.current == "anthropic/claude-sonnet-5-5"
    assert f"{before.provider}/{before.model}" == shown_page.current

    # 2. Reasoning-only POST keeps the page writer's Sonnet model and applies reasoning="high"
    picked = pick_model(ModelIn(area="page", reasoning="high"), svc, "u1")
    after = deep.llm.writer_config("u1").generator
    assert picked.current == "anthropic/claude-sonnet-5-5"
    assert picked.reasoning == "high"
    assert f"{after.provider}/{after.model}" == "anthropic/claude-sonnet-5-5"
    assert after.reasoning_effort == "high"

    # 3. Explicit model change still takes effect for page only
    switched = pick_model(ModelIn(area="page", model="anthropic/claude-opus-5-5", reasoning="low"), svc, "u1")
    explicit_after = deep.llm.writer_config("u1").generator
    assert switched.current == "anthropic/claude-opus-5-5"
    assert f"{explicit_after.provider}/{explicit_after.model}" == "anthropic/claude-opus-5-5"
    assert explicit_after.reasoning_effort == "low"
    assert _models(svc, "u1", "assistant").current == "anthropic/claude-opus-5-5"


def test_vision_area_requires_vision_capable_model_and_supports_null_reset(api, services):
    """G2.2a: picking a non-vision model for `vision` returns 409 model_no_vision;
    picking a vision-capable model succeeds; `model: null` clears `vision` back to None."""
    # Non-vision model -> 409 model_no_vision, nothing saved
    bad = api.post("/assistant/model", json={"area": "vision", "model": DS}, headers=H("u1"))
    assert bad.status_code == 409, bad.text
    assert bad.json()["code"] == "model_no_vision"
    with services.pool.connection() as conn:
        assert "vision" not in chosen_models(conn, "u1")

    # Vision-capable model -> 200
    ok = api.post("/assistant/model", json={"area": "vision", "model": OPENAI, "reasoning": "low"},
                  headers=H("u1"))
    assert ok.status_code == 200, ok.text
    assert (ok.json()["current"], ok.json()["reasoning"]) == (OPENAI, "low")
    with services.pool.connection() as conn:
        assert chosen_models(conn, "u1")["vision"] == OPENAI

    # Explicit null reset -> 200 and vision cleared back to (None, None)
    cleared = api.post("/assistant/model", json={"area": "vision", "model": None}, headers=H("u1"))
    assert cleared.status_code == 200, cleared.text
    assert (cleared.json()["current"], cleared.json()["reasoning"]) == (None, None)
    with services.pool.connection() as conn:
        assert "vision" not in chosen_models(conn, "u1")
        assert "vision.reasoning" not in chosen_models(conn, "u1")

    # Non-vision area with model=None and no reasoning still fails 422
    assert api.post("/assistant/model", json={"area": "assistant", "model": None},
                    headers=H("u1")).status_code == 422

    # PATCH /wiki/settings models namespace enforces unified 409 model_no_vision & null-reset rules
    bad_patch = api.patch("/wiki/settings", json={"namespace": "models", "payload": {"vision": DS}},
                          headers=H("u1"))
    assert bad_patch.status_code == 409, bad_patch.text
    assert bad_patch.json()["code"] == "model_no_vision"
    ok_patch = api.patch("/wiki/settings", json={"namespace": "models", "payload": {"vision": OPENAI}},
                         headers=H("u1"))
    assert ok_patch.status_code == 200, ok_patch.text
    assert ok_patch.json()["payload"]["vision"] == OPENAI
    clr_patch = api.patch("/wiki/settings", json={"namespace": "models", "payload": {"vision": None}},
                          headers=H("u1"))
    assert clr_patch.status_code == 200, clr_patch.text
    assert "vision" not in clr_patch.json()["payload"]
