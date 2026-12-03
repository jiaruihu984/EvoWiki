"""A learner's wrong answer, assistant explanation, retry and delayed review over HTTP/PG.

Only generated words are scripted. Grades, K, targeting, sessions and review scheduling use
production code and persisted state, without inserting learning observations in the fixture.
"""

from datetime import timedelta

from evowiki.belief.aspects import Observe
from evowiki.llm.chat import ChatTurn
from evowiki.llm.gateway import Gateway
from evowiki.llm.log import CallLog
from evowiki.llm.models import GatewayConfig, ModelRef
from evowiki.llm.scripted import ScriptedChatProvider
from evowiki.service.deps import build_assistant
from evowiki.wikiapp.repo import PgRepo
from tests.service.conftest import H, parse_sse
from tests.service.test_wiki_api import organized_page, wiki  # noqa: F401


def grade_offered_card(client, repo, card, *, page_round=False):
    grade = {key: card[key] for key in ("cell", "cells", "page_id", "section_id", "artifact_id")}
    if page_round:
        grade["page_round"] = True
    if card["mode"] == "check":
        page = repo.load("u1").state.pages[card["page_id"]].page
        grade["choice"] = next(s.check.answer for s in page.outline.sections
                               if s.id == card["section_id"])
    else:
        grade["grade"] = "recalled"
    response = client.post("/wiki/review/grade", headers=H("u1"), json=grade)
    assert response.status_code == 200, response.text
    result = response.json()
    assert result["correct"] is (True if card["mode"] == "check" else None)
    ref = result["answer_ref"]
    assert ref.startswith(f"review:{card['page_id']}:{card['section_id']}:")
    observations = [e.observation for e in repo.aspect_events("u1")
                    if isinstance(e, Observe) and e.observation.evidence_ref == ref]
    assert {o.cell for o in observations} == set(card["cells"])
    assert all(o.polarity == "+" and o.kind == ("check" if card["mode"] == "check" else "recall")
               for o in observations)


def test_learning_wrong_answer_reteach_retry_delayed_review(wiki, services, tmp_path):  # noqa: F811
    client, _ = wiki
    pid = organized_page(wiki)
    repo = PgRepo(services.pool)
    now = services.clock()
    cell = "c1.interpret"
    base = f"/wiki/pages/{pid}/checks/s4"
    response = client.post(f"/wiki/pages/{pid}/open", headers=H("u1"))
    assert response.status_code == 200, response.text
    page = repo.load("u1").state.pages[pid].page
    item = next(s.check for s in page.outline.sections if s.id == "s4")
    assert item.cell == cell
    before = repo.load("u1").k.belief(cell, now).m

    response = client.post(base, headers=H("u1"),
                           json={"choice": (item.answer + 1) % len(item.options)})
    assert response.status_code == 200, response.text
    wrong = response.json()
    assert wrong["correct"] is False
    missed = repo.load("u1").k.belief(cell, now).m
    assert missed < before
    response = client.post(base + "/followup", headers=H("u1"),
                           json={"choice": "unclear", "answer_ref": wrong["answer_ref"]})
    assert response.status_code == 200, response.text
    followup = response.json()
    assert followup["status"] == "done" and followup["signal_id"]
    assert followup["review"]["page_id"] == pid
    assert followup["review"]["section_id"] == "s2"
    quote = followup["quote"]
    assert item.stem in quote["text"] and item.options[item.answer] in quote["text"]

    seen = []

    def explain(model, request):
        seen.append(request)
        return ChatTurn(text="z 分数表示离均值有几个标准差。z=-1 就是比均值低一个标准差。")

    ref = ModelRef(provider="scripted", model="learning-journey")
    gateway = Gateway(GatewayConfig(generator=ref, verifier=ref, allow_single_provider=True),
                      CallLog(tmp_path / "calls.jsonl"), mode="record",
                      providers={"scripted": ScriptedChatProvider("scripted", explain)})
    services.assistant = build_assistant(services.pool, gateway, services.ctx.content,
                                         services.embedder, services.clock, services.new_id)
    response = client.patch("/usage/settings", headers=H("u1"), json={"confirm_budget": True})
    assert response.status_code == 200, response.text
    response = client.post("/assistant/sessions", headers=H("u1"), json={"page_id": pid})
    assert response.status_code == 200, response.text
    sid = response.json()["session_id"]
    before_explanation = repo.load("u1").aspect_seq
    response = client.post(f"/assistant/sessions/{sid}/messages", headers=H("u1"),
                           json={"text": "这道题我看不懂，请换一种说法。", "selection": quote})
    assert response.status_code == 200, response.text
    assert parse_sse(response.text)[-1][0] == "done", response.text
    session = client.get(f"/assistant/sessions/{sid}", headers=H("u1")).json()
    assert session["page_id"] == pid and len(seen) == 1
    assert session["messages"][0]["selection"]["text"] == quote["text"]
    assert "低一个标准差" in session["messages"][1]["text"]
    # Receiving an explanation is not evidence of mastery; the next real answer is.
    assert repo.load("u1").aspect_seq == before_explanation
    services.clock = lambda: now + timedelta(minutes=5)
    retry_before = repo.load("u1").k.belief(cell, services.clock()).m
    response = client.post(base, headers=H("u1"), json={"choice": item.answer})
    # Initial checks are one-shot. The page's review round is the supported retry path.
    assert response.status_code == 409, response.text
    response = client.get(f"/wiki/review/page/{pid}", headers=H("u1"))
    assert response.status_code == 200, response.text
    offered = response.json()
    retry = next(c for c in offered["items"] if cell in c["cells"])
    assert retry["page_id"] == pid
    grade_offered_card(client, repo, retry, page_round=True)
    assert repo.load("u1").k.belief(cell, services.clock()).m > retry_before
    round_today = client.get("/wiki/review/today", headers=H("u1")).json()
    assert round_today["done_today"] == offered["done_today"] == 0
    assert round_today["page_round_today"] == offered["page_round_today"] + 1

    services.clock = lambda: now + timedelta(days=63)
    response = client.get("/wiki/review/today", headers=H("u1"))
    assert response.status_code == 200, response.text
    today = response.json()
    card = next(c for c in today["items"] if cell in c["cells"])
    assert card["page_id"] == pid
    grade_offered_card(client, repo, card)
    refreshed = repo.load("u1")
    assert refreshed.k.memory(cell).last_tested == services.clock()
    after = client.get("/wiki/review/today", headers=H("u1")).json()
    assert after["done_today"] == today["done_today"] + 1
    assert after["page_round_today"] == today["page_round_today"] == 0
