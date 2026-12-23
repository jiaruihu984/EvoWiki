"""POST /wiki/pages/{id}/lecture: 讲课 (purpose reading.lecture) over PgRepo."""

import pytest

from evowiki.wikiapp.lecture import LECTURE_PURPOSE, _on_board, page_blocks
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


BODY = "先看背景。均值是所有数的和除以个数。\n\n| 数 | 差 |\n|---|---|\n| 1 | 2 |\n\n后面再举例。"
REPLY = {"aim": "想通均值", "beats": [
    {"section": "s2", "say": "两组数，哪组更大？", "board": "1, 2, 9"},
    {"section": "s2", "say": "看这张表。", "show": "【表格1】", "point": "差", "say2": ""},
    {"section": "nowhere", "say": "这就叫均值。", "show": "图片7"}]}


def test_the_talk_is_written_once_for_the_pages_text_and_again_when_it_changes(wiki):
    client, script = wiki
    pid = organized_page(wiki)
    hand_edit(client, pid, BODY)
    script.push(LECTURE_PURPOSE, REPLY)
    r = client.post(f"/wiki/pages/{pid}/lecture", headers=H("u1"))
    assert r.status_code == 200, r.text
    beats = r.json()["beats"]
    assert [b["say"] for b in beats] == [b["say"] for b in REPLY["beats"]]
    assert beats[1]["board"] == "| 数 | 差 |\n|---|---|\n| 1 | 2 |" and beats[1]["point"] == "差"
    # a block and a section the page does not have: said, with nothing shown, where the talk was
    assert beats[2]["board"] == "" and beats[2]["section"] == "s2"
    request = script.requests(LECTURE_PURPOSE)[0]
    assert "【表格1】\n| 数 | 差 |" in request.prompt and request.params == {}

    page = client.get(f"/wiki/pages/{pid}", headers=H("u1")).json()
    assert next(s for s in page["sections"] if s["id"] == "s2")["body"] == BODY
    assert client.post(f"/wiki/pages/{pid}/lecture", headers=H("u1")).json()["beats"] == beats
    assert script.calls(LECTURE_PURPOSE) == 1

    hand_edit(client, pid, BODY + "\n\n又加一句。")
    script.push(LECTURE_PURPOSE, {"aim": "x", "beats": [{"section": "s2", "say": "新的讲法。"}]})
    assert client.post(f"/wiki/pages/{pid}/lecture", headers=H("u1")).json()["beats"][0]["say"] == "新的讲法。"
    assert client.post("/wiki/pages/pg_none/lecture", headers=H("u1")).status_code == 404


def test_page_blocks_are_the_figures_tables_formulas_and_code_with_their_lines():
    body = ("$$x=1$$\n\n```evoui\nasset: ia_1\n```\n\n```py\n$$no$$\n```\n\n$$\ny\n$$\n\n"
            "```evowiki-image\nasset: img\n```\n\n![图](a.png)\n\n| 只是一行竖线")
    assert page_blocks(body) == [("math", 0, 1, ""), ("interactive", 2, 5, "ia_1"), ("code", 6, 9, ""),
                                 ("math", 10, 13, ""), ("image", 14, 17, ""), ("image", 18, 19, "")]


def test_a_block_the_teacher_already_copied_is_on_the_board_once():
    block = "$$\n\\bar{x} = 37.2\n$$"
    assert _on_board("均值：$\\bar{x}=37.2$", block) == "均值：$\\bar{x}=37.2$"
    assert _on_board("均值", block) == f"均值\n\n{block}" and _on_board("", block) == block
    assert _on_board("均值", "") == "均值"


def test_a_formula_inside_a_longer_one_is_not_a_copy():
    assert _on_board("$$y=2x+1$$", "$$y=2x$$") == "$$y=2x+1$$\n\n$$y=2x$$"


KEYS = "reading.keys"


def test_a_section_folded_while_the_talk_is_written_keeps_the_talk(wiki, services, monkeypatch):
    client, script = wiki
    pid = organized_page(wiki)
    hand_edit(client, pid, BODY)
    script.push(LECTURE_PURPOSE, REPLY)
    calls, call = [], services.gateway.call

    def meanwhile(role, req, *args, **kw):
        out = call(role, req, *args, **kw)
        if req.purpose == LECTURE_PURPOSE:
            calls.append(client.post(f"/wiki/pages/{pid}/sections/s2/fold", headers=H("u1"),
                                     json={"folded": True}).status_code)
        return out
    monkeypatch.setattr(services.gateway, "call", meanwhile)
    r = client.post(f"/wiki/pages/{pid}/lecture", headers=H("u1"))
    assert calls == [200] and r.status_code == 200, r.text
    assert client.post(f"/wiki/pages/{pid}/lecture", headers=H("u1")).json() == r.json()
    assert script.calls(LECTURE_PURPOSE) == 1


def test_a_page_without_key_sentences_gets_them_after_its_talk(wiki):
    client, script = wiki
    pid = organized_page(wiki)
    hand_edit(client, pid, BODY)
    script.push(LECTURE_PURPOSE, REPLY)
    script.push(KEYS, {"keys": [{"section": "s2", "quote": "均值是所有数的和除以个数。"},
                                {"section": "s2", "quote": "正文里没有的一句。"}]})
    before = client.get(f"/wiki/pages/{pid}", headers=H("u1")).json()
    client.post(f"/wiki/pages/{pid}/lecture", headers=H("u1"))
    page = client.get(f"/wiki/pages/{pid}", headers=H("u1")).json()
    keys = next(s for s in page["sections"] if s["id"] == "s2")["keys"]
    assert [k["quote"] for k in keys] == ["均值是所有数的和除以个数。"]
    assert page["page_version"] == before["page_version"]       # an earlier edit stays undoable
    client.post(f"/wiki/pages/{pid}/lecture", headers=H("u1"))
    assert script.calls(KEYS) == 1
