"""Regression tests for page operations, sync and underlying graph/store contracts."""

import json
from types import SimpleNamespace as NS

import pytest
from fastapi import HTTPException
from pydantic import ValidationError

from evowiki.actions.ledger import ActionRefused
from evowiki.bot.executors_assistant import revise_pages
from evowiki.bot.facts import _hand_edits
from evowiki.goals.regions import GoalMap, MapNode
from evowiki.nodes.model import NodeGraph, NodeRec, Relation
from evowiki.nodes.ops import rewire
from evowiki.service import routes_wiki
from evowiki.service.routes_refine import get_asset
from evowiki.sources.fingerprints import PageSource, SourceTextFingerprint
from evowiki.store import dreaming, pinned
from evowiki.wikiapp.events import PageSaved, PagesTrashed, WikiEvent
from evowiki.wikiapp.feedback_loop import undo_feedback
from evowiki.wikiapp.group_places import places_with_blocks
from evowiki.wikiapp.hand_edit import ALL_GONE, _applied, hand_edit_flow, undo_hand_edit
from evowiki.wikiapp.map_edits import _rename
from evowiki.wikiapp.page import set_fold, set_pin
from evowiki.wikiapp.path_edits import split_row, undo_split_row
from evowiki.wikiapp.paths import next_path_page
from evowiki.wikiapp.repo import Commit, MemoryRepo, PgRepo, WikiConflict, WikiInvalid
from evowiki.wikiapp.wiki_schemas import HandEditIn, MapRenameIn
from tests.deep.fakes import simple_round
from tests.service.conftest import H, client, services  # noqa: F401
from tests.service.test_refine_api import deep  # noqa: F401
from tests.service.test_routes_sources import upload
from tests.service.test_wiki_api import organized_page, wiki  # noqa: F401
from tests.wikiapp.test_feedback_loop import PURPOSE, answer, run_fb
from tests.wikiapp.test_group_places import Words
from tests.wikiapp.test_hand_edit import NOW, edit, env, kw, rec, removed  # noqa: F401
from tests.wikiapp.test_page import commit_wiki, organized
from tests.wikiapp.test_path_edits_split import P3, PATH_ID, Ids, seed_events


def test_revise_pages_rejects_long_title():
    with pytest.raises(ActionRefused, match="120"):
        revise_pages({"pages": [{"key": "a"}]}, {"pages": [{"title": "x" * 121}]}, allow_new=True)


def test_visible_sections(env):  # noqa: F811
    pid = organized(env)
    record = rec(env, pid)
    page = record.page
    states = {**page.states, "s4": page.state("s4").model_copy(update={"folded": True})}
    record = record.model_copy(update={"page": page.model_copy(update={
        "states": states, "texts": {"s2": page.texts["s2"]}})})
    missing = HandEditIn(removed=removed(env, pid, ["s4"]), summary="x")
    assert _applied(record, missing, "edit", NOW) is None
    with pytest.raises(WikiInvalid, match=ALL_GONE):
        _applied(record, HandEditIn(removed=removed(env, pid, ["s2"]), summary="x"), "edit", NOW)


def test_undo_keeps_newer_banner(env):  # noqa: F811
    pid = organized(env)
    first = hand_edit_flow(env[0], "u1", pid, edit(), **kw(env))
    second = hand_edit_flow(env[0], "u1", pid, edit("s2"), **kw(env))
    undo_hand_edit(env[0], "u1", pid, first.edit_id, **kw(env))
    assert rec(env, pid).hand_edit.edit_id == second.edit_id


def test_feedback_preserves_later_changes(env):  # noqa: F811
    pid = organized(env)
    before = rec(env, pid)
    env[1].push(PURPOSE, answer())
    out, _ = run_fb(env, pid)
    updated = rec(env, pid).model_copy(update={"title": "新标题", "shelved": True, "collapse_applied": True})
    commit_wiki(env, PageSaved(record=updated, action="renamed"))
    set_fold(env[0], "u1", pid, "s2", True, **kw(env))
    set_pin(env[0], "u1", pid, "s3", True, **kw(env))
    undo_feedback(env[0], "u1", pid, out.feedback_id, **kw(env))
    result = rec(env, pid)
    assert result.title == "新标题" and result.shelved and result.collapse_applied
    assert result.page.texts == before.page.texts
    assert result.page.state("s2").folded and result.page.state("s3").pinned


def test_path_child_started():
    repo, ids = MemoryRepo(["u1"]), Ids()
    aspect, events = seed_events(ids)
    repo.commit(repo.load("u1"), Commit(aspect=aspect, wiki=events))
    out = split_row(repo, None, "u1", PATH_ID, P3, now=NOW, new_id=ids)
    key = out.path[-1].key
    next_path_page(repo, "u1", PATH_ID, now=NOW, new_id=ids, key=key)
    with pytest.raises(WikiConflict):
        next_path_page(repo, "u1", PATH_ID, now=NOW, new_id=ids, key=key)
    with pytest.raises(WikiConflict):
        undo_split_row(repo, "u1", PATH_ID, P3, out.undo, now=NOW, new_id=ids)


def test_old_map_name_can_be_restored():
    old = "长" * 121
    with pytest.raises(ValidationError):
        MapRenameIn(op="rename", id="n", name=old)
    goal = GoalMap(map_id="g", goal="g", created_at=NOW,
                   nodes=(MapNode(id="n", kind="region", name=old),))
    changed, inverse = _rename(goal, MapRenameIn(op="rename", id="n", name="新"), {}, set())
    assert _rename(changed, inverse, {}, set())[0] == goal


def test_graph_and_layout():
    for val in (float("nan"), float("inf"), -float("inf")):
        for axis in ("x", "y"):
            with pytest.raises(ValidationError):
                NodeRec(id="a", name="a", **{axis: val})
    edge = Relation(kind="related", src="a", dst="b")
    graph = NodeGraph.of([NodeRec(id=i, name=i) for i in "ab"], [edge])
    changed = rewire(graph, remove=[("related", "b", "a")],
                     add=[Relation(kind="related", src="b", dst="a", phrase="new")])
    assert len(changed.relations) == 1 and changed.relations[0].phrase == "new"
    places, links = places_with_blocks(NodeGraph(), [], {}, [(i, "网络", "") for i in "aab"], Words())
    assert set(places) == {"a", "b"} and links and all(a != b for a, b in links)


def test_store(pool, monkeypatch):
    calls = []
    with pinned.transaction(pool):
        pinned.after_commit(lambda: calls.append(pinned.is_pinned(pool)), pool=pool)
        assert not calls
    assert calls == [False]
    monkeypatch.setattr(dreaming, "paused", lambda *_: False)
    monkeypatch.setattr(dreaming, "fetch_one", lambda *_: None)
    monkeypatch.setattr(dreaming, "fetch_all", lambda *_: [{"item_id": "i", "evidence_message_ids": ["m"]}])
    assert not dreaming.sources_visible(None, "u", ["message:s/m"])
    assert dreaming.sources_visible(None, "u", ["message:s/other"])


def test_asset():
    block = {"body": {"kind": "stack", "children": [
        {"kind": "app", "html": '<script src="https://unpkg.com/a.js"></script>',
         "images": [{"id": "photo", "asset": "img"}]},
        {"kind": "svg", "images": [{"asset_id": "img2"}]}]}}
    data = {"a": NS(meta=NS(kind="evoui"), html=json.dumps(block)),
            "img": NS(meta=NS(kind="image"), html="YWJj"),
            "img2": NS(meta=NS(kind="image"), html="YWJk")}
    svc = NS(deep=NS(assets=NS(get=lambda uid, key: data.get(key) if uid == "u" else None)))
    response = get_asset("a", svc, "u", "html")
    csp = response.headers["content-security-policy"]
    assert "https://unpkg.com/" in csp and "img-src data: blob:" in csp
    assert "cdnjs.cloudflare.com" not in csp and "sandbox allow-scripts" in csp
    assert b'"photo": "YWJj"' in response.body and b'"img2": "YWJk"' in response.body


@pytest.mark.parametrize("locator", [{"bbox": [1]*4}, {"page": 0, "bbox": [1]*4},
                                     {"page": True, "bbox": [1]*4}, {"page": 1, "bbox": "1234"},
                                     {"page": 2, "bbox": [1, 2, 3, None]}, {"page": 2, "bbox": []}])
def test_bad_locator(monkeypatch, pool, locator):
    issue = NS(kind="verified", section_id="s", mark="m", source_id="a", locator=locator)
    state = NS(pages={"p": NS(cite_issues=[issue])})
    monkeypatch.setattr(routes_wiki.PgRepo, "load", lambda *_: NS(state=state))
    monkeypatch.setattr(routes_wiki, "citation_groups", lambda *_a, **_k: [NS(id="c", passages=[1], mark="m")])
    monkeypatch.setattr(routes_wiki.source_store, "get_source", lambda *_: NS(kind="pdf", deleted_at=None))
    monkeypatch.setattr(routes_wiki.source_store, "get_file", lambda *_: (b"pdf",))
    with pytest.raises(HTTPException) as err:
        routes_wiki.get_citation_image("p", "s", "c", 0, NS(pool=pool), "u")
    assert err.value.status_code == 422


def _save(repo, svc, body):
    repo.commit(repo.load("u1"), Commit(wiki=[WikiEvent(event_id=svc.new_id("wev"), ts=svc.clock(), body=body)]))


def test_page_responses_and_source_sync(wiki, services):  # noqa: F811
    http, _ = wiki
    pid = organized_page(wiki)
    url = f"/wiki/pages/{pid}"
    headers = H("u1")
    repo = PgRepo(services.pool)
    sid = upload(http).json()["id"]
    source = PageSource(source_id=sid, title="PDF", page_offset=7, fingerprints=(
        SourceTextFingerprint(section_id=None, kind="page_ocr", digest="abc", sections=("s2",)),))
    original = repo.load("u1").state.pages[pid]
    _save(repo, services, PageSaved(record=original.model_copy(update={"sources": (source,)}), action="edited"))

    def post(path, body=None):
        r = http.post(url + path, headers=headers, json=body)
        assert r.is_success, r.text
        page = r.json()["page"]
        assert page == http.get(url, headers=headers).json()
        assert page["sources"][0]["page_offset"] == 7 and "next_step" in page
        return r.json()

    eid = post("/hand-edit", edit().model_dump())["edit_id"]
    snap = repo.load("u1")
    assert snap.state.pages[pid].sources == (source,)
    post(f"/hand-edit/{eid}/undo")
    with services.pool.connection() as conn:
        assert len(_hand_edits(conn, "u1", services.clock(), snap.wiki_seq)) == 1
        assert not _hand_edits(conn, "u1", services.clock(), repo.load("u1").wiki_seq)
    post("/sections/s2/fold", {"folded": True})
    post("/sections/s3/pin", {"pinned": True})
    post("/sections/s2/feedback", {"kind": "know"})
    post("/done")

    def changes(seq):
        return http.get("/wiki/changes", headers=headers, params={"since": seq}).json()

    seq = repo.load("u1").wiki_seq
    assert changes(seq + 1)["truncated"]
    for method, body in [("PATCH", {"title": "新名字"}), ("DELETE", None)]:
        assert http.request(method, f"/wiki/sources/{sid}", headers=headers, json=body).is_success
        batch = changes(seq)
        assert batch["seq"] == seq + 1 and batch["pages"] == [pid]
        seq = batch["seq"]
        assert repo.load("u1").wiki_seq == seq


def test_trash_refuses_writes(wiki, services, deep):  # noqa: F811
    http, _ = wiki
    pid = organized_page(wiki)
    repo = PgRepo(services.pool)
    _save(repo, services, PagesTrashed(page_ids=(pid,)))
    seq = repo.load("u1").wiki_seq
    for path, data in [("hand-edit", edit().model_dump()), ("sections/s2/fold", {"folded": True}),
                       ("sections/s2/pin", {"pinned": True}), ("sections/s2/feedback", {"kind": "know"}),
                       ("feedback", {"text": "不懂"}), ("done", None), ("open", None),
                       ("refine", None), ("organize", None), ("collapse", None), ("expand", None)]:
        response = http.post(f"/wiki/pages/{pid}/{path}", headers=H("u1"), json=data)
        assert response.status_code in (404, 409), (path, response.text)
    assert repo.load("u1").wiki_seq == seq


def test_rewrite_clears_hand_edit(wiki, services, deep):  # noqa: F811
    http, _ = wiki
    pid = organized_page(wiki)
    repo = PgRepo(services.pool)
    hand_edit_flow(repo, "u1", pid, edit(), now=services.clock(), new_id=services.new_id)
    assert repo.load("u1").state.pages[pid].hand_edit
    deep.plan().write(*simple_round())
    response = http.post(f"/wiki/pages/{pid}/refine", headers=H("u1"))
    assert response.status_code == 202, response.text
    assert repo.load("u1").state.pages[pid].hand_edit is None


def test_path_summary_without_title():
    from evowiki.bot.executors_assistant import PathEditExecutor

    assert PathEditExecutor.summary_of(None, None, {"pages": [{"key": P3}]}).endswith(P3)
