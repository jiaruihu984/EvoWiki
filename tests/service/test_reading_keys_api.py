"""POST /wiki/pages/{id}/sections/{sid}/keys: 标出关键句 (purpose reading.keys) over PgRepo."""

import pytest

from evowiki.llm.models import THINKING_PARAM
from evowiki.wikiapp.page_version import text_fingerprint
from evowiki.wikiapp.reading_keys import KEYS_PURPOSE
from evowiki.wikiapp.repo import PgRepo
from tests.service.conftest import H
from tests.service.test_wiki_api import organized_page
from tests.wikiapp.script import Script


@pytest.fixture
def wiki(services, client):
    script = Script()
    services.gateway = script.gateway()
    return client, script


def hand_edit(client, pid, body):
    r = client.post(f"/wiki/pages/{pid}/hand-edit", headers=H("u1"), json={
        "sections": [{"section_id": "s2", "body": body, "note_body": body}], "summary": "改写"})
    assert r.status_code == 200, r.text


BODY = "先看背景。均值是所有数的和除以个数。\n\n方差衡量 $x$ 偏离均值的程度。后面再举例。"


def test_marks_verbatim_keys_drops_others_and_stores_the_current_fingerprint(wiki, services):
    client, script = wiki
    pid = organized_page(wiki)
    hand_edit(client, pid, BODY)
    script.push(KEYS_PURPOSE, {"keys": [{"quote": "均值是所有数的和除以个数。"},
                                        {"quote": "方差衡量 x 偏离均值的程度。"},
                                        {"quote": "方差衡量 $x$ 偏离均值的程度。"}]})
    r = client.post(f"/wiki/pages/{pid}/sections/s2/keys", headers=H("u1"))
    assert r.status_code == 200, r.text
    out = r.json()
    assert [k["quote"] for k in out["keys"]] == ["均值是所有数的和除以个数。", "方差衡量 $x$ 偏离均值的程度。"]
    assert out["body"] == BODY
    assert not [b for b in out["lecture_beats"] if b["kind"] == "narration"]
    request = script.requests(KEYS_PURPOSE)[0]
    assert request.params == {THINKING_PARAM: False} and BODY in request.prompt
    text = PgRepo(services.pool).load("u1").state.pages[pid].page.texts["s2"]
    assert text.body == BODY
    assert text.reading_annotations.body_fingerprint == text_fingerprint(out["heading"], BODY)
    assert text.reading_annotations.lecture == ()

    again = client.post(f"/wiki/pages/{pid}/sections/s2/keys", headers=H("u1"))
    assert again.status_code == 200 and again.json()["keys"] == out["keys"]
    assert script.calls(KEYS_PURPOSE) == 1


def test_no_matching_quote_fails_closed_and_stores_nothing(wiki, services):
    client, script = wiki
    pid = organized_page(wiki)
    hand_edit(client, pid, BODY)
    script.push(KEYS_PURPOSE, {"keys": [{"quote": "均值是总和除以个数。"}]})
    r = client.post(f"/wiki/pages/{pid}/sections/s2/keys", headers=H("u1"))
    assert r.status_code == 502
    assert r.json()["detail"] == "没能从这一段标出关键句，请重试"
    assert PgRepo(services.pool).load("u1").state.pages[pid].page.texts["s2"].reading_annotations is None
    assert client.post(f"/wiki/pages/{pid}/sections/s9/keys", headers=H("u1")).status_code == 404
