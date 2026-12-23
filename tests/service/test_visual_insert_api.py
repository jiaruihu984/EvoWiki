"""F-26 regression test: POST /assistant/visuals/insert reuses svc.deep.checker."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

from fastapi.testclient import TestClient

from evowiki.service.app import create_app

U1 = {"X-EvoWiki-User": "u1"}


def _payload() -> dict[str, Any]:
    return {
        "page_id": "pg_1",
        "section_id": "sec_1",
        "title": "曲线图",
        "block": {
            "type": "evoui",
            "title": "曲线图",
            "question": "怎么变？",
            "state": {},
            "derived": {},
            "body": {"kind": "text", "text": "ok"},
            "fallback": "fallback",
        },
    }


def test_insert_visual_forwards_svc_deep_checker(monkeypatch):
    import evowiki.assistant.tools.visual as visual_tool

    sentinel_checker = object()
    captured: dict[str, Any] = {}

    def fake_insert(**kwargs: Any) -> dict[str, Any]:
        captured.update(kwargs)
        return {
            "page_id": kwargs["page_id"],
            "section_id": kwargs["section_id"] or "sec_1",
            "block_id": "visual-1",
            "asset_id": "asset-1",
            "action_id": "act-1",
            "can_undo": True,
        }

    monkeypatch.setattr(visual_tool, "insert_visual_into_page", fake_insert)

    svc = SimpleNamespace(
        pool=None,
        actions=object(),
        deep=SimpleNamespace(checker=sentinel_checker),
    )
    client = TestClient(create_app(svc), base_url="http://127.0.0.1")
    res = client.post("/assistant/visuals/insert", json=_payload(), headers=U1)
    assert res.status_code == 200, res.text
    assert captured["checker"] is sentinel_checker


def test_insert_visual_passes_none_checker_when_deep_missing(monkeypatch):
    import evowiki.assistant.tools.visual as visual_tool

    captured: dict[str, Any] = {}

    def fake_insert(**kwargs: Any) -> dict[str, Any]:
        captured.update(kwargs)
        return {
            "page_id": kwargs["page_id"],
            "section_id": kwargs["section_id"] or "sec_1",
            "block_id": "visual-1",
            "asset_id": "asset-1",
            "action_id": "act-1",
            "can_undo": True,
        }

    monkeypatch.setattr(visual_tool, "insert_visual_into_page", fake_insert)

    svc = SimpleNamespace(
        pool=None,
        actions=object(),
        deep=None,
    )
    client = TestClient(create_app(svc), base_url="http://127.0.0.1")
    res = client.post("/assistant/visuals/insert", json=_payload(), headers=U1)
    assert res.status_code == 200, res.text
    assert "checker" in captured and captured["checker"] is None
