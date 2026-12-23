"""A PUT conflict must not expose memory when erasure races the request."""

from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from evowiki.memory.files_store import PgMemoryFileStore
from evowiki.memory.markdown import MemoryCapacityError, render_memory_doc
from evowiki.service import routes_memory as routes
from tests.memory.forget_world import T0, build


@pytest.mark.parametrize("phase", ["visible", "pending", "committed"])
@pytest.mark.parametrize("branch", ["early", "capacity", "concurrent"])
def test_put_conflict_rechecks_visibility(pool, tmp_path, monkeypatch, caplog, phase, branch):
    world = build(pool, tmp_path)
    files = PgMemoryFileStore(pool)
    marker = "PrivateMemoD04"
    content = render_memory_doc("Memory", user_pinned=f"- {marker}")
    first = files.put("u1", "MEMORY", content, kind="index", expected_version=0)
    put = files.put
    get = files.get
    triggered = False

    def interrupt():
        nonlocal triggered
        assert not triggered
        triggered = True
        if phase == "visible":
            if branch == "concurrent":
                put("u1", "MEMORY", content + "\n", kind="index", expected_version=first.version)
            return
        rid = world.service.request_session("u1", "A", revoke_rule_ids=["si1"], requested_by="test")
        if phase == "committed":
            assert world.service.run(rid).state == "committed"

    def read(*args, **kwargs):
        existing = get(*args, **kwargs)
        if branch != "capacity" and not triggered:
            interrupt()
        return existing

    def write(*args, **kwargs):
        try:
            return put(*args, **kwargs)
        except MemoryCapacityError:
            interrupt()
            raise

    monkeypatch.setattr(files, "get", read)
    monkeypatch.setattr(files, "put", write)
    app = FastAPI()
    app.include_router(routes.router)
    app.dependency_overrides[routes.registered_user] = lambda: "u1"
    app.dependency_overrides[routes.get_services] = lambda: SimpleNamespace(
        pool=pool, clock=lambda: T0, memory_files=files)
    if branch == "capacity":
        content = render_memory_doc("Memory", user_pinned="\n".join(f"- {marker} {i}" for i in range(32)))
    with TestClient(app) as client:
        response = client.put(
            "/assistant/memory/files/MEMORY",
            json={"content": content, "expected_version": 0 if branch == "early" else first.version},
        )
    assert triggered
    assert response.status_code == 409
    body = response.json()
    if phase == "visible":
        if branch == "capacity":
            assert body["code"] == "memory_limit_exceeded"
            assert body["merge_diff"]
        else:
            assert body["code"] == "version_conflict"
            assert marker in body["current"]["content"]
    else:
        assert set(body) == {"detail"}
        assert marker not in response.text
        assert marker not in caplog.text
