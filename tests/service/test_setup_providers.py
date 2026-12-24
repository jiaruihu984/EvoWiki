"""G2.3 provider setup panel tests:
1. Unprobed configured provider reports status='unchecked' & connected=False (never 'ok' without
   a verified accepted attempt); verified attempt turns it 'ok', rejected turns it 'rejected'.
2. Configuring openai_compatible from scratch with api_key + base_url + model persists all three
   and exposes `model` in GET /wiki/setup/providers.
3. Missing.env (with EVOWIKI_ENV_FILE unset) reports persisted=False, persist_warning='process_only_no_env_file'.
4. Simulated OSError during _persist reports persisted=False, persist_warning='persist_failed'.
"""

import os
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient
from psycopg.types.json import Jsonb

from evowiki.llm.catalog import PROVIDERS
from evowiki.service import routes_setup
from evowiki.service.app import create_app
from tests.runtime.helpers import T0
from tests.service.conftest import H, signup


def _insert_attempt(pool, provider: str, model: str, status: str, error_type: str | None,
                    error_message: str | None, at) -> None:
    with pool.connection() as conn:
        conn.execute(
            "insert into llm_attempt (id, input_hash, purpose, prompt_version, subject, provider, "
            "model, params, status, error_type, error_message, latency, ts) values "
            "(%s, 'h', 'assistant.turn', 'v', 's', %s, %s, %s, %s, %s, %s, 1, %s)",
            (f"att-{provider}-{status}-{at.timestamp()}", provider, model, Jsonb({}), status,
             error_type, error_message, at),
        )


def test_g23_probe_state_honesty_and_openai_compatible_roundtrip(services, monkeypatch, tmp_path):
    pytest.importorskip("openai")
    for spec in PROVIDERS.values():
        monkeypatch.delenv(spec.key_env, raising=False)
        monkeypatch.delenv(spec.base_url_env, raising=False)
        monkeypatch.delenv(spec.model_env, raising=False)
    env_file = tmp_path / ".env"
    env_file.write_text("", encoding="utf-8")
    monkeypatch.setenv("EVOWIKI_ENV_FILE", str(env_file))

    client = TestClient(create_app(services), base_url="http://127.0.0.1")
    signup(client, "u1")

    # Configure openai_compatible from scratch with key + endpoint + model
    r = client.post("/wiki/setup/providers", headers=H("u1"), json={
        "provider": "openai_compatible",
        "api_key": "sk-compat-secret-1234",
        "base_url": "https://compat.example/v1",
        "model": "qwen-max-custom",
    })
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["persisted"] is True and body["persist_warning"] is None
    comp = next(p for p in body["providers"] if p["id"] == "openai_compatible")
    assert comp["configured"] is True
    assert comp["model"] == "qwen-max-custom"
    assert comp["base_url"] == "https://compat.example/v1"
    # Before any successful attempt/probe, status MUST NOT falsely claim 'ok' / connected!
    assert comp["status"] == "unchecked" and comp["connected"] is False

    # After a real accepted attempt, status becomes 'ok' and connected=True
    _insert_attempt(services.pool, "openai_compatible", "qwen-max-custom",
                    "accepted", None, None, T0 + timedelta(minutes=1))
    after_ok = next(p for p in client.get("/wiki/setup/providers", headers=H("u1")).json()["providers"]
                    if p["id"] == "openai_compatible")
    assert after_ok["status"] == "ok" and after_ok["connected"] is True

    # After a 401 refusal, status becomes 'rejected' and connected=False
    _insert_attempt(services.pool, "openai_compatible", "qwen-max-custom",
                    "provider_error", "ProviderRejectedError", "HTTP 401", T0 + timedelta(minutes=2))
    after_rej = next(p for p in client.get("/wiki/setup/providers", headers=H("u1")).json()["providers"]
                     if p["id"] == "openai_compatible")
    assert after_rej["status"] == "rejected" and after_rej["connected"] is False

    # Removing clears all three env vars from process and .env
    rm = client.post("/wiki/setup/providers", headers=H("u1"),
                     json={"provider": "openai_compatible", "remove": True})
    assert rm.status_code == 200 and rm.json()["persisted"] is True
    assert "EVOWIKI_COMPATIBLE_API_KEY" not in os.environ
    assert "EVOWIKI_COMPATIBLE_BASE_URL" not in os.environ
    assert "EVOWIKI_COMPATIBLE_MODEL" not in os.environ


def test_g23_persist_reports_process_only_and_write_failure(services, monkeypatch, tmp_path):
    monkeypatch.delenv("EVOWIKI_ENV_FILE", raising=False)
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.chdir(tmp_path)  # no .env here -> process-only!

    client = TestClient(create_app(services), base_url="http://127.0.0.1")
    signup(client, "u1")

    r = client.post("/wiki/setup/providers", headers=H("u1"),
                    json={"provider": "gemini", "api_key": "AIza-process-only-1234"})
    assert r.status_code == 200, r.text
    assert r.json()["persisted"] is False
    assert r.json()["persist_warning"] == "process_only_no_env_file"
    assert os.environ["GEMINI_API_KEY"] == "AIza-process-only-1234"

    # Simulated OSError during file write reports persist_failed instead of silent success
    env_file = tmp_path / ".env"
    env_file.write_text("", encoding="utf-8")
    monkeypatch.setenv("EVOWIKI_ENV_FILE", str(env_file))
    monkeypatch.setattr(routes_setup, "NamedTemporaryFile",
                        lambda *a, **kw: (_ for _ in ()).throw(PermissionError("locked")))
    r2 = client.post("/wiki/setup/providers", headers=H("u1"),
                     json={"provider": "gemini", "api_key": "AIza-write-fail-5678"})
    assert r2.status_code == 200, r2.text
    assert r2.json()["persisted"] is False
    assert r2.json()["persist_warning"] == "persist_failed"


def test_p1_12_provider_status_distinguishes_incomplete_response_error_unreachable_rejected_and_gen(
    pool, monkeypatch
):
    """distinguish unconfigured, incomplete, unchecked, response_error (truncated/parse_error/
    empty_output/refusal), unreachable (provider_error), rejected (401/403), ok, and health_since."""
    from types import SimpleNamespace

    for spec in PROVIDERS.values():
        monkeypatch.delenv(spec.key_env, raising=False)
        monkeypatch.delenv(spec.base_url_env, raising=False)
        monkeypatch.delenv(spec.model_env, raising=False)

    # 1. Partial openai_compatible config (key without base_url/model) -> incomplete
    monkeypatch.setenv("EVOWIKI_COMPATIBLE_API_KEY", "sk-partial-1234")
    # 2. OpenAI key present, NO usable model in configs -> incomplete (NOT unreachable!)
    monkeypatch.setenv("OPENAI_API_KEY", "sk-openai-test-1234")
    model = SimpleNamespace(id="openai/gpt-5.4", provider="openai")
    svc_no_model = SimpleNamespace(
        pool=pool,
        models=SimpleNamespace(catalog=[model], configs={}, health_since=None),
    )
    rows_nm = {r.id: r for r in routes_setup._providers(svc_no_model)}
    assert rows_nm["openai_compatible"].configured is False
    assert rows_nm["openai_compatible"].status == "incomplete"
    assert rows_nm["openai"].configured is True
    assert rows_nm["openai"].status == "incomplete"
    assert rows_nm["openai"].status_detail == "no_usable_model"

    # 3. With usable model: unchecked -> response_error (truncated, parse_error, empty_output, refusal)
    #    -> unreachable (provider_error) -> rejected (401) -> ok -> health_since resets to unchecked
    svc = SimpleNamespace(
        pool=pool,
        models=SimpleNamespace(catalog=[model], configs={model.id: 1}, health_since=T0),
    )
    row = next(r for r in routes_setup._providers(svc) if r.id == "openai")
    assert row.status == "unchecked" and row.connected is False

    for i, att_status in enumerate(("truncated", "parse_error", "empty_output", "refusal"), 1):
        _insert_attempt(pool, "openai", "gpt-5.4", att_status, None, None, T0 + timedelta(minutes=i))
        r = next(x for x in routes_setup._providers(svc) if x.id == "openai")
        assert r.status == "response_error", (att_status, r.status)
        assert r.status_detail == att_status and r.connected is False

    _insert_attempt(pool, "openai", "gpt-5.4", "provider_error", "APIConnectionError", "timeout", T0 + timedelta(minutes=10))
    r_net = next(x for x in routes_setup._providers(svc) if x.id == "openai")
    assert r_net.status == "unreachable" and r_net.connected is False

    _insert_attempt(pool, "openai", "gpt-5.4", "provider_error", "ProviderRejectedError", "HTTP 401", T0 + timedelta(minutes=11))
    r_rej = next(x for x in routes_setup._providers(svc) if x.id == "openai")
    assert r_rej.status == "rejected" and r_rej.connected is False

    _insert_attempt(pool, "openai", "gpt-5.4", "accepted", None, None, T0 + timedelta(minutes=12))
    r_ok = next(x for x in routes_setup._providers(svc) if x.id == "openai")
    assert r_ok.status == "ok" and r_ok.connected is True

    # New config generation (health_since newer than previous attempts) resets to unchecked
    svc_new_gen = SimpleNamespace(
        pool=pool,
        models=SimpleNamespace(catalog=[model], configs={model.id: 1}, health_since=T0 + timedelta(minutes=20)),
    )
    r_gen = next(x for x in routes_setup._providers(svc_new_gen) if x.id == "openai")
    assert r_gen.status == "unchecked" and r_gen.connected is False
