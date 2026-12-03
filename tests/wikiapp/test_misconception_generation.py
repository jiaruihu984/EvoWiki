"""Scripted follow-up producers persist optional wrong-option metadata after shuffling."""

from datetime import timedelta

import pytest

from evowiki.belief.aspects import Observe
from evowiki.runtime.llm_calls import CountingGateway
from evowiki.wikiapp.followup import PURPOSE, node_confirm_item
from evowiki.wikiapp.repo import MemoryRepo
from evowiki.wikiapp.review import grade_review
from evowiki.wikiapp.wiki_schemas import ReviewGradeIn
from tests.wikiapp.script import Script
from tests.wikiapp.test_followup import CELL, NEW_Q, fu, wrong
from tests.wikiapp.test_goal import NOW, Ids
from tests.wikiapp.test_page import organized


@pytest.mark.parametrize("kind", ["slip", "learned", "node_known"])
@pytest.mark.parametrize("ideas", [(), ("", "把标准差当作原始分数", "把标准分数当成百分比")])
def test_confirmation_producers_store_optional_option_ideas(kind, ideas):
    env = (MemoryRepo(["u1"]), Script(), Ids())
    pid = organized(env)
    raw = {**NEW_Q, **({"misconceptions": ideas} if ideas else {})}
    env[1].push(PURPOSE, raw)
    if kind == "node_known":
        item = node_confirm_item(CountingGateway(env[1].gateway()), env[0].load("u1"),
                                 "c1", CELL, now=NOW)
    else:
        wrong(env, pid)
        out = fu(env, pid, kind)
        item = env[0].load("u1").state.followups[out.followup_id].item
    assert item.verified and item.options[item.answer] == NEW_Q["options"][0]
    if ideas:
        assert dict(zip(item.options, item.misconceptions, strict=True)) == dict(
            zip(NEW_Q["options"], ideas, strict=True))
    else:
        assert item.misconceptions == ()
    assert "misconceptions" in env[1].requests(PURPOSE)[0].prompt


def test_formal_review_keeps_independent_evidence():
    env = (MemoryRepo(["u1"]), Script(), Ids())
    pid = organized(env)
    item = env[0].load("u1").state.pages[pid].page.outline.sections[3].check
    before = len(env[0].aspect_log("u1"))
    for hours, choice in ((0, (item.answer + 1) % len(item.options)), (1, item.answer)):
        grade_review(env[0], None, "u1", ReviewGradeIn(
            cell=item.cell, choice=choice, page_id=pid, section_id="s4"),
            now=NOW + timedelta(hours=hours), new_id=env[2])
    observations = [e.observation for e in env[0].aspect_log("u1")[before:]
                    if isinstance(e, Observe)]
    assert [o.polarity for o in observations] == ["-", "+"]
    assert len({o.evidence_ref for o in observations}) == 2
    assert all(o.evidence_ref.startswith("review:") for o in observations)
