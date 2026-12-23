"""B4: feedback on a review card - too_easy / drop hide it for good (replayed), unclear / wrong
rewrite the cue or the check (the check only when the independent verifier confirms a single
right answer, else fail closed), every kind records a card_feedback signal."""

import pytest

from evowiki.wikiapp.events import SignalRecorded
from evowiki.wikiapp.repo import MemoryRepo
from evowiki.wikiapp.review import card_id, review_today
from tests.wikiapp.script import Script
from tests.wikiapp.test_goal import Ids
from tests.wikiapp.test_review_flow import LATER, organized_learned_page

NEW_CHECK = {"stem": "z = 2 表示这个值？", "options": ["高于均值 2 个标准差", "高于均值 2 分", "是 2%"],
             "answer": 0}


@pytest.fixture
def env():
    return MemoryRepo(["u1"]), Script(), Ids()




def signals(env):
    return [e.body.signal for e in env[0]._wiki["u1"] if isinstance(e.body, SignalRecorded)]


def page_of(env, pid):
    return env[0].load("u1").state.pages[pid]


def test_today_items_carry_a_stable_card_id(env):
    pid = organized_learned_page(env)
    items = review_today(env[0], "u1", now=LATER).items
    assert items and {i.card_id for i in items} == {card_id(pid, "s2", "cue")}
    assert card_id(pid, "s2", "cue") != card_id(pid, "s2", "check")
    assert card_id(pid, "s2", "cue").replace("_", "").isalnum()
























def _only_sections(prompt, *keys):
    from evowiki.teach.standard import SECTION_KEYS, marker
    for k in SECTION_KEYS:
        assert (marker(k) in prompt) == (k in keys), k






# ---- kind None: the user's own words, no fixed label; the model decides ----
