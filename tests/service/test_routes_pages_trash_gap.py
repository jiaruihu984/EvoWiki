"""Regression tests for R-20: trashed pages must reject writes across snapshot gaps and model calls,
while restored pages work normally and historical review grading keeps its own semantics."""

from datetime import timedelta

import pytest

import evowiki.service.routes_pages as rp
from evowiki.wikiapp.events import PagesTrashed, WikiEvent
from evowiki.wikiapp.lecture import LECTURE_PURPOSE
from evowiki.wikiapp.repo import Commit, PgRepo
from evowiki.wikiapp.review import grade_review, review_today
from evowiki.wikiapp.wiki_schemas import ReviewGradeIn
from tests.service.conftest import H
from tests.service.test_lecture_api import BODY, REPLY, hand_edit
from tests.service.test_wiki_api import organized_page, wiki  # noqa: F401 — fixture


def _trash_page(services, pid: str, *, trashed: bool = True) -> None:
    repo = PgRepo(services.pool)
    repo.commit(
        repo.load("u1"),
        Commit(
            wiki=[
                WikiEvent(
                    event_id=services.new_id("wev"),
                    ts=services.clock(),
                    body=PagesTrashed(page_ids=(pid,), trashed=trashed),
                )
            ]
        ),
    )


def _post_op(client, pid: str, op: str):
    path = {
        "lecture": "lecture",
        "fit": "fit",
        "checks/s4": "checks/s4",
        "feedback": "sections/s2/feedback",
    }[op]
    payload = {"choice": 0} if op == "checks/s4" else ({"kind": "know"} if op == "feedback" else {})
    return client.post(f"/wiki/pages/{pid}/{path}", headers=H("u1"), json=payload)


@pytest.mark.parametrize("op", ["lecture", "fit", "checks/s4", "feedback"])
def test_already_trashed_page_rejects_write(wiki, services, op):  # noqa: F811
    client, script = wiki
    pid = organized_page(wiki)
    if op == "lecture":
        hand_edit(client, pid, BODY)
        script.push(LECTURE_PURPOSE, REPLY)
    _trash_page(services, pid, trashed=True)
    r = _post_op(client, pid, op)
    assert r.status_code == 409
    assert script.calls(LECTURE_PURPOSE) == 0


@pytest.mark.parametrize("op", ["fit", "checks/s4", "feedback"])
def test_trashed_between_route_check_and_flow_load_rejects_write(
    wiki, services, monkeypatch, op  # noqa: F811
):
    client, _ = wiki
    pid = organized_page(wiki)
    orig = rp.writable_page

    def race(*args, **kw):
        result = orig(*args, **kw)
        _trash_page(services, pid, trashed=True)
        return result

    monkeypatch.setattr(rp, "writable_page", race)
    r = _post_op(client, pid, op)
    snap = PgRepo(services.pool).load("u1")
    assert pid in snap.state.trashed_pages
    assert r.status_code == 409
    if op == "checks/s4":
        assert "s4" not in snap.state.pages[pid].checks


def test_trashed_during_the_lecture_call_rejects_commit_and_stores_nothing(
    wiki, services, monkeypatch  # noqa: F811
):
    client, script = wiki
    pid = organized_page(wiki)
    hand_edit(client, pid, BODY)
    script.push(LECTURE_PURPOSE, REPLY)

    orig_call = services.gateway.call

    def trash_during_llm(role, req, *args, **kw):
        out = orig_call(role, req, *args, **kw)
        if req.purpose == LECTURE_PURPOSE:
            _trash_page(services, pid, trashed=True)
        return out

    monkeypatch.setattr(services.gateway, "call", trash_during_llm)
    r = _post_op(client, pid, "lecture")
    snap = PgRepo(services.pool).load("u1")
    assert pid in snap.state.trashed_pages
    assert r.status_code == 409
    assert snap.state.pages[pid].page.lecture is None


@pytest.mark.parametrize("op", ["lecture", "fit", "checks/s4"])
def test_restored_page_accepts_writes_normally(wiki, services, op):  # noqa: F811
    client, script = wiki
    pid = organized_page(wiki)
    if op == "lecture":
        hand_edit(client, pid, BODY)
        script.push(LECTURE_PURPOSE, REPLY)
    _trash_page(services, pid, trashed=True)
    assert _post_op(client, pid, op).status_code == 409
    _trash_page(services, pid, trashed=False)
    r = _post_op(client, pid, op)
    assert r.status_code == (201 if op == "fit" else 200), r.text


def test_grade_review_still_records_grade_when_page_is_trashed(wiki, services):  # noqa: F811
    client, _ = wiki
    pid = organized_page(wiki)
    repo = PgRepo(services.pool)
    # Answer check on s4 to create tested evidence so review card exists.
    assert client.post(f"/wiki/pages/{pid}/checks/s4", headers=H("u1"), json={"choice": 0}).status_code == 200
    later = services.clock() + timedelta(days=63)
    items = review_today(repo, "u1", now=later).items
    assert items
    card = items[0]
    _trash_page(services, pid, trashed=True)
    # Historical review grade on a trashed page stays allowed (page itself is not rewritten).
    out = grade_review(
        repo,
        None,
        "u1",
        ReviewGradeIn(
            cell=card.cell,
            cells=card.cells if card.mode == "cue" else [],
            grade="recalled" if card.mode == "cue" else None,
            choice=0 if card.mode == "check" else None,
            page_id=pid,
            section_id=card.section_id,
            artifact_id=card.artifact_id,
        ),
        now=later,
        new_id=services.new_id,
    )
    assert out.band.cell == card.cell
    assert pid in repo.load("u1").state.trashed_pages
