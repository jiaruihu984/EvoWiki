"""T-03 request guards and credential masking."""
import io
import logging

import pytest
from fastapi import Request
from pydantic import ValidationError

from evowiki.contracts.memory import ForgetBusy
from evowiki.contracts.redact import RedactingFilter, install_redacting_filter
from evowiki.llm.catalog import PROVIDERS
from evowiki.llm.usage import ModelUnavailableError
from evowiki.llm.usage_control import UnsupportedReasoning
from evowiki.runtime.models import ModelChoice
from evowiki.wikiapp.wiki_schemas import SettingsIO
from tests.service.conftest import H, signup
from tests.service.test_assistant_api import service
from tests.wikiapp.script import Script

pytest_plugins = ("tests.service.conftest",)


def test_null_bytes(client):
    @client.app.post("/echo")
    async def echo(request: Request):
        return len(await request.body())

    for response in (
        client.get("/missing?q=%00"), client.get("/mis%00sing"),
        client.post("/echo", content=br'{"a":"\u0000"}', headers={"content-type": "application/problem+json"}),
        client.post("/echo", json={"nested": ["a\0b"]}),
        client.post("/echo", json={"\0": 1}),
        client.post("/echo", data={"test": "\0"}),
        client.post("/echo", content=b"\0", headers={"content-type": "text/plain"}),
        client.post("/echo", files={"file": ("a\0.png", b"123")}),
        client.post("/echo", files={"file": ("a.png", b"123")}, data={"title": "a\0b"}),
    ):
        assert response.status_code == 422
        assert response.json() == {"code": "invalid_input", "error": "invalid_input",
                                   "message": "请求包含非法空字符", "detail": "请求包含非法空字符"}
    body = br'{"literal":"\\u0000"}'
    assert client.post("/echo", content=body, headers={"content-type": "application/json"}).json() == len(body)
    assert client.post("/echo", files={"file": ("a.png", b"a\0b")}).status_code == 200


def test_users_and_sessions(client, services, tmp_path):
    services.assistant = service(tmp_path, [])
    model = "openai/gpt-5.2"
    services.models = ModelChoice({model: {}}, model)
    assert client.get("/assistant/models", headers=H("missing")).status_code == 200
    assert client.post("/assistant/sessions", json={}, headers=H("missing")).status_code == 404
    assert client.post("/assistant/model", json={"model": model}, headers=H("missing")).status_code == 404
    with services.pool.connection() as conn:
        assert conn.execute("select 1 from usage_settings where user_id='missing'").fetchone() is None
    for name in ("global", "GLOBAL"):
        assert client.post("/users", json={"user_id": name}).status_code == 422
    a, b = H(signup(client)), H(signup(client, "u2"))
    for bad in ({"extra": 1}, *({"note_concept_id": s} for s in ("  ", "a\x01", "x\n", "x"*201))):
        assert client.post("/assistant/sessions", json=bad, headers=a).status_code == 422
    sid = client.post("/assistant/sessions", json={}, headers=a).json()["session_id"]
    assert client.get(f"/assistant/sessions/{sid}", headers=b).status_code == 404


def test_limits(client):
    h = H(signup(client))
    for value in (float("inf"), float("-inf"), float("nan"), 10001, -1):
        with pytest.raises(ValidationError):
            SettingsIO(page_limit_usd=value)
        assert client.put("/wiki/settings", json={"page_limit_usd": str(value)}, headers=h).status_code == 422
    assert client.put("/wiki/settings", json={"review_per_day": 501}, headers=h).status_code == 422
    assert client.patch("/usage/settings", json={"daily_limit_usd": 10001}, headers=h).status_code == 422
    for path in ("/usage?days=-1", "/usage?days=999", "/wiki/teach/versions?limit=-1",
                 "/wiki/teach/versions?limit=999", "/wiki/sources/id/preview?offset=100000000000000000000"):
        assert client.get(path, headers=h).status_code == 422


def test_teach(client):
    h = H(signup(client))
    url = "/wiki/teach/exemplars"
    note = {"kind": "vault_note", "ref": "a.md", "title": "A", "text": "example"}
    for field in ("ref", "title", "text"):
        r = client.post(url, headers=h, json={**note, field: "  "})
        assert r.status_code == 422 and r.json()["detail"] == "范例内容不能为空"
    assert client.post(url, headers=h, json=note).status_code == 201
    r = client.post(url, headers=h, json={**note, "ref": " a.md "})
    assert r.status_code == 422 and r.json()["detail"] == "该范例引用已存在"
    spec = client.post("/wiki/teach/items", headers=h, json={"text": "rule"}).json()
    path = "/wiki/teach/items/" + spec["items"][-1]["item_id"]
    for body in ({}, {"scope": None}, {"text": None, "scope": None, "domain": None}):
        assert client.patch(path, headers=h, json=body).json() == spec
    assert client.patch(path+"?base_version=1", headers=h, json={}).status_code == 409
    assert client.patch("/wiki/teach/items/nope", headers=h, json={}).status_code == 404
    rows = client.get("/wiki/teach/versions?limit=1", headers=h).json()["items"]
    assert [row["version"] for row in rows] == [spec["version"]]


def test_errors(client):
    errors = [ForgetBusy, ModelUnavailableError, UnsupportedReasoning]

    @client.app.get("/error/{idx}")
    def fail(idx: int):
        raise errors[idx]("private")

    for i, status in enumerate((409, 503, 422)):
        response = client.get(f"/error/{i}")
        assert response.status_code == status and "private" not in response.text


def test_engine(client, services, monkeypatch):
    h = H(signup(client))
    for provider in PROVIDERS.values():
        monkeypatch.delenv(provider.key_env, raising=False)

    def labels():
        return {p["step"]: p["model"] for p in client.get("/wiki/engine", headers=h).json()["prompts"]}

    assert set(labels().values()) == {None}
    services.gateway = Script().gateway()
    assert set(labels().values()) == {None}
    monkeypatch.setenv("OPENAI_API_KEY", "test")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test")
    mid = "openai/gpt-5.2"
    services.models = ModelChoice({mid: {}}, mid)
    assert client.post("/assistant/model", headers=h, json={"model": mid, "area": "page"}).status_code == 200
    assert labels()["列大纲"] == "gpt-5.2"


def test_logging(monkeypatch):
    secrets = ("postgresql://evowiki:SuperSecret123@127.0.0.1:5432/evowiki",
               "sk-ant-api03-abcdefghijklmnop", "sk-1234567890abcdef",
               "AIzaSyD1234567890abcdefghijk", "tvly-1234567890abcdef")
    stream = io.StringIO()
    logger = logging.getLogger("tests.redaction")
    monkeypatch.setattr(logger, "handlers", [logging.StreamHandler(stream)])
    monkeypatch.setattr(logger, "filters", [])
    monkeypatch.setattr(logger, "propagate", False)
    monkeypatch.setattr(logger, "level", logging.INFO)
    guard = install_redacting_filter(logger)
    assert isinstance(guard, RedactingFilter) and install_redacting_filter(logger) is guard
    logger.info(" ".join(secrets))
    logger.info("%s %s %s %s %s %d %.1f", *secrets, 3, 0.5)
    logger.info("%(nested)s", {"nested": (secrets[1],)})
    output = stream.getvalue()
    assert not any(secret in output for secret in (*secrets, "SuperSecret123", "evowiki:"))
    assert output.count("postgresql://***:***@") == 2
    assert output.count("***REDACTED***") == 9 and "3 0.5" in output
