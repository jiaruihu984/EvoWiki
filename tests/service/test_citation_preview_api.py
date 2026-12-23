"""HTTP contract with a scoped fake repo/store; no database or external calls."""
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from evowiki.service import routes_assets, routes_users
from evowiki.service import routes_wiki as routes
from evowiki.service.deps import get_services
from evowiki.wikiapp.views import citation_groups
from tests.wikiapp.test_citation_preview import record

PDF = (Path(__file__).resolve().parents[1] / "fixtures/sources/paper.pdf").read_bytes()


@pytest.fixture
def preview(monkeypatch):
    rec = record()
    issue = rec.cite_issues[0].model_copy(update={"page": 1, "locator": {"page": 1, "bbox": [0.1, 0.1, 0.5, 0.3]}})
    rec = rec.model_copy(update={"cite_issues": (issue,)})
    data = SimpleNamespace(record=rec, deleted=False, file=(PDF, "application/pdf"))
    def load(uid):
        return SimpleNamespace(state=SimpleNamespace(pages={"p": data.record} if uid == "u" else {}))
    monkeypatch.setattr(routes_users, "check_user", lambda svc, uid: None)
    monkeypatch.setattr(routes, "PgRepo", lambda pool: SimpleNamespace(load=load))
    def get_source(conn, uid, sid):
        assert (uid, sid) == ("u", "src")
        return SimpleNamespace(kind="pdf", deleted_at=True if data.deleted else None)
    monkeypatch.setattr(routes.source_store, "get_source", get_source)
    monkeypatch.setattr(routes.source_store, "get_file", lambda conn, uid, sid: data.file)
    app = FastAPI()
    app.include_router(routes.router)
    app.dependency_overrides[get_services] = lambda: SimpleNamespace(pool=SimpleNamespace(connection=lambda: nullcontext(None)))
    group, = citation_groups(rec, "s", user_id="u")
    url = f"/wiki/pages/p/sections/s/citations/{group.id}/passages/0/image"
    with TestClient(app) as client:
        yield client, url, data


def test_preview_http_png_and_scope(preview):
    client, url, _ = preview
    response = client.get(url, headers={"X-EvoWiki-User": "u"})
    assert response.status_code == 200
    assert response.headers["content-type"] == "image/png"
    assert response.content.startswith(b"\x89PNG")
    assert client.get(url).status_code == 422
    assert client.get(url, headers={"X-EvoWiki-User": "other"}).status_code == 404


@pytest.mark.parametrize("old,new", [("/pages/p/", "/pages/missing/"), ("/sections/s/", "/sections/no/"),
                                     ("/passages/0/", "/passages/9/"), ("/citations/", "/citations/bad")])
def test_unknown_identifiers(preview, old, new):
    client, url, _ = preview
    assert client.get(url.replace(old, new), headers={"X-EvoWiki-User": "u"}).status_code == 404


def test_deleted_unreadable_and_stale_version_are_explicit(preview):
    client, url, data = preview
    headers = {"X-EvoWiki-User": "u"}
    data.deleted = True
    response = client.get(url, headers=headers)
    assert response.status_code == 410 and response.json()["detail"] == "资料已删除"
    data.deleted = False
    data.file = None
    response = client.get(url, headers=headers)
    assert response.status_code == 422 and response.json()["detail"] == "无法读取原件"
    data.record = record("删除了引用")
    assert client.get(url, headers=headers).status_code == 404


def test_page_response_carries_source_deletion_state(monkeypatch):
    from evowiki.wikiapp.repo import MemoryRepo
    from evowiki.wikiapp.state import WikiState
    from evowiki.wikiapp.views import page_out

    rec = record()
    deleted_src = SimpleNamespace(title="讲义", kind="pdf", origin="书.pdf", deleted_at=True)
    monkeypatch.setattr(routes_assets.source_store, "get_source", lambda conn, uid, sid: deleted_src)
    svc = SimpleNamespace(pool=SimpleNamespace(connection=lambda: nullcontext(None)))
    out = routes._with_sources(svc, "u", page_out(WikiState(), MemoryRepo(["u"]).load("u").kview(rec.created_at), rec, user_id="u"), rec)
    assert out.sections[0].citations[0].passages[0].deleted
    assert not out.sections[0].citations[0].passages[0].has_locator
