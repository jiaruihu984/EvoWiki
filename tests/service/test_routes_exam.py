"""真题 over HTTP and Postgres: GET /wiki/pages/{id}/exam, POST /wiki/exam/items/{id}/answer
and /self, and SourceDetail.exam. No LLM."""

from dataclasses import replace

from evowiki.sources import exam_store, store
from evowiki.wikiapp import exam_view
from evowiki.wikiapp.events import PagesTrashed, WikiEvent
from evowiki.wikiapp.repo import Commit, PgRepo
from evowiki.wikiapp.wiki_schemas import ExamSelfOut, PageExamOut
from tests.service.conftest import H
from tests.service.test_wiki_api import organized_page, wiki  # noqa: F401 — fixture
from tests.sources.test_exam_store import _item
from tests.sources.test_store import NOW, _src


def _seed(services, pid, *, exam_use: bool = True):
    snap = PgRepo(services.pool).load("u1")
    node = snap.state.pages[pid].concepts[0]
    cell = f"{node}.{min(snap.k.aspects(node))}"
    items = [_item("i1", 0, node_id=node, cell=None),
             _item("i2", 1, kind="open", options=(), answer="原文答案", node_id=node,
                   cell=cell),
             _item("i3", 2, answer=None, has_key=False, node_id=node)]
    with services.pool.connection() as conn:
        store.insert_source(conn, _src("s1", "u1", sha="a", title="往年题", status="ready"),
                            b"x", "application/pdf")
        if exam_use:          # the practice reads need the material's exam use
            store.add_use(conn, "u1", "s1", "exam", now=NOW)
        exam_store.replace_items(conn, "u1", "s1", items, gen=1, now=NOW)


def test_page_exam_route_and_answer(wiki, services):  # noqa: F811
    client, _ = wiki
    pid = organized_page(wiki)
    _seed(services, pid)
    r = client.get(f"/wiki/pages/{pid}/exam", headers=H("u1"))
    assert r.status_code == 200, r.text
    out = PageExamOut.model_validate(r.json())
    assert [(o.item_id, o.graded) for o in out.items] == [("i1", True), ("i2", False), ("i3", False)]
    assert out.sources == ["往年题"] and out.items[0].answer is None

    def answer(item, choice):
        return client.post(f"/wiki/exam/items/{item}/answer", headers=H("u1"), json={"choice": choice})

    r = answer("i1", [1])
    assert r.status_code == 200, r.text
    assert ExamSelfOut.model_validate(r.json()).status == "score"     # i1 has no cell
    assert answer("i1", [0]).json()["status"] == "duplicate"
    assert answer("i2", [0]).status_code == 422                         # an open question
    assert answer("i1", []).status_code == 422
    assert answer("nope", [0]).status_code == 404
    i1 = PageExamOut.model_validate(client.get(f"/wiki/pages/{pid}/exam", headers=H("u1")).json()).items[0]
    assert (i1.answered, i1.correct, i1.done) == ([1], [1], True)
    assert client.get("/wiki/pages/pg_nope/exam", headers=H("u1")).status_code == 404


def test_self_report_route(wiki, services):  # noqa: F811
    client, _ = wiki
    pid = organized_page(wiki)
    _seed(services, pid)

    def post(item, result):
        return client.post(f"/wiki/exam/items/{item}/self", headers=H("u1"),
                           json={"result": result})

    r = post("i2", "wrong")
    assert r.status_code == 200, r.text
    assert ExamSelfOut.model_validate(r.json()).status == "k"
    log = PgRepo(services.pool).aspect_events("u1")
    assert any(getattr(e, "observation", None) is not None
               and e.observation.evidence_ref.startswith("exam:i2:") for e in log)
    assert post("i2", "right").json()["status"] == "duplicate"
    assert post("i3", "done").json()["status"] == "done"
    r = post("i3", "right")
    assert r.status_code == 422 and r.json()["detail"] == "这道题没有答案，仅可标记为已完成"
    assert post("nope", "done").status_code == 404
    assert post("i2", "maybe").status_code == 422
    out = PageExamOut.model_validate(client.get(f"/wiki/pages/{pid}/exam", headers=H("u1")).json())
    assert {o.item_id: o.done for o in out.items} == {"i1": False, "i2": True, "i3": True}


def test_source_detail_carries_exam_summary(wiki, services):  # noqa: F811
    client, _ = wiki
    pid = organized_page(wiki)
    _seed(services, pid, exam_use=False)
    got = client.get("/wiki/sources/s1", headers=H("u1"))
    assert got.status_code == 200, got.text
    assert got.json()["exam"] is None
    with services.pool.connection() as conn:
        store.add_use(conn, "u1", "s1", "exam", now=NOW)
        store.set_progress(conn, "u1", "s1", {"exam": {"state": "done", "items": 3}})
    exam = client.get("/wiki/sources/s1", headers=H("u1")).json()["exam"]
    assert exam == {"state": "done", "items": 3, "attached": 3, "unattached": 0, "pending": 0,
                    "unreadable": 0, "incomplete": 0, "unattached_items": [], "detail": None}


def test_done_mark_with_explicit_page_id_rejects_concurrent_trash(
    wiki, services, monkeypatch  # noqa: F811
):
    """R-21: answerless `done` with explicit page_id verifies page visibility & item version in
    the same user write transaction, while omitting page_id keeps legacy compatibility."""
    client, _ = wiki
    pid = organized_page(wiki)
    _seed(services, pid)
    orig = exam_view._resolve_page

    def trash_after_resolve(*a, **kw):
        out = orig(*a, **kw)
        repo = PgRepo(services.pool)
        repo.commit(
            repo.load("u1"),
            Commit(
                wiki=[
                    WikiEvent(
                        event_id=services.new_id("wev"),
                        ts=services.clock(),
                        body=PagesTrashed(page_ids=(pid,)),
                    )
                ]
            ),
        )
        return out

    monkeypatch.setattr(exam_view, "_resolve_page", trash_after_resolve)
    r = client.post(
        "/wiki/exam/items/i3/self", headers=H("u1"), json={"result": "done", "page_id": pid}
    )
    assert r.status_code in (404, 409)
    assert client.get(f"/wiki/pages/{pid}/exam", headers=H("u1")).status_code == 404
    with services.pool.connection() as conn:
        day = exam_view.local_day(conn, "u1", services.clock())
        assert exam_store.marks_on(conn, "u1", ["i3"], day) == {}

    # Compatibility: omitting page_id still allows marking a live item done.
    monkeypatch.undo()
    compat = client.post("/wiki/exam/items/i3/self", headers=H("u1"), json={"result": "done"})
    assert compat.status_code == 200 and compat.json()["status"] == "done"


def test_answer_without_k_cell_with_explicit_page_id_rejects_concurrent_trash(
    wiki, services, monkeypatch  # noqa: F811
):
    client, _ = wiki
    pid = organized_page(wiki)
    _seed(services, pid)
    card = client.get(f"/wiki/pages/{pid}/exam", headers=H("u1")).json()["items"][0]
    orig = exam_view._resolve_page

    def trash_after_resolve(*a, **kw):
        out = orig(*a, **kw)
        repo = PgRepo(services.pool)
        repo.commit(
            repo.load("u1"),
            Commit(
                wiki=[
                    WikiEvent(
                        event_id=services.new_id("wev"),
                        ts=services.clock(),
                        body=PagesTrashed(page_ids=(pid,)),
                    )
                ]
            ),
        )
        return out

    monkeypatch.setattr(exam_view, "_resolve_page", trash_after_resolve)
    r = client.post(
        "/wiki/exam/items/i1/answer",
        headers=H("u1"),
        json={"choice": [1], "page_id": pid, "item_version": card["item_version"]},
    )
    assert r.status_code in (404, 409)
    with services.pool.connection() as conn:
        day = exam_view.local_day(conn, "u1", services.clock())
        assert exam_store.marks_on(conn, "u1", ["i1"], day) == {}


def test_page_exam_never_mixes_old_stem_with_new_version_on_same_id_update(
    wiki, services, monkeypatch  # noqa: F811
):
    """R-22: body and version come from the same SQL row / snapshot."""
    client, _ = wiki
    pid = organized_page(wiki)
    _seed(services, pid)
    orig = exam_store.items_for_nodes

    def race(*a, **kw):
        old = orig(*a, **kw)
        with services.pool.connection() as conn:
            items = exam_store.items_of_source(conn, "u1", "s1")
            items[0] = replace(items[0], answer="A", stem="changed")
            exam_store.replace_items(conn, "u1", "s1", items, gen=2, now=NOW)
        return old

    with monkeypatch.context() as m:
        m.setattr(exam_store, "items_for_nodes", race)
        card = client.get(f"/wiki/pages/{pid}/exam", headers=H("u1")).json()["items"][0]
    if card["stem"] == "changed":
        assert card["item_version"].startswith("v2:")
        return
    assert card["stem"] == "题干" and card["item_version"].startswith("v1:")
    r = client.post(
        "/wiki/exam/items/i1/answer",
        headers=H("u1"),
        json={"choice": [1], "page_id": pid, "item_version": card["item_version"]},
    )
    assert r.status_code == 409


def test_page_exam_reextraction_new_ids_and_source_deletion(
    wiki, services, monkeypatch  # noqa: F811
):
    """R-22: cover re-extraction with new IDs and concurrent source deletion."""
    client, _ = wiki
    pid = organized_page(wiki)
    _seed(services, pid)
    old_card = client.get(f"/wiki/pages/{pid}/exam", headers=H("u1")).json()["items"][0]
    # Re-extraction with new item IDs
    with services.pool.connection() as conn:
        items = exam_store.items_of_source(conn, "u1", "s1")
        replaced = [replace(items[0], item_id="i1_v2", answer="A", stem="new stem")]
        exam_store.replace_items(conn, "u1", "s1", replaced, gen=2, now=NOW)
    stale = client.post(
        f"/wiki/exam/items/{old_card['item_id']}/answer",
        headers=H("u1"),
        json={"choice": [1], "page_id": pid, "item_version": old_card["item_version"]},
    )
    assert stale.status_code == 404

    # Concurrent source deletion during GET /exam: consistent snapshot completes, subsequent
    # submit is 404 and subsequent GET has no items.
    orig = exam_store.items_for_nodes

    def delete_during_read(*a, **kw):
        out = orig(*a, **kw)
        with services.pool.connection() as conn:
            store.soft_delete(conn, "u1", "s1", NOW)
        return out

    with monkeypatch.context() as m:
        m.setattr(exam_store, "items_for_nodes", delete_during_read)
        snap_out = client.get(f"/wiki/pages/{pid}/exam", headers=H("u1"))
        assert snap_out.status_code == 200
        cards = snap_out.json()["items"]
        assert len(cards) == 1 and cards[0]["item_id"] == "i1_v2"
        assert snap_out.json()["sources"] == ["往年题"]

    gone = client.post(
        "/wiki/exam/items/i1_v2/answer",
        headers=H("u1"),
        json={"choice": [0], "page_id": pid, "item_version": cards[0]["item_version"]},
    )
    assert gone.status_code == 404
    assert client.get(f"/wiki/pages/{pid}/exam", headers=H("u1")).json()["items"] == []
