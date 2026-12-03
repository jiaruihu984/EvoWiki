"""Answer follow-ups beyond the wrong-answer ones: how sure he was after a right answer (完全掌握 /
有点印象 / 全凭直觉 on a page check and a check-mode review card), cue-card misses (现在会了 /
还没掌握, no 粗心答错), and the misconception a wrong review pick returns. MemoryRepo, scripted
gateway, no network."""

from datetime import timedelta

import pytest

from evowiki.belief.aspects import AddNote, Claim, Observe
from evowiki.goals.contracts import Band, Observation
from evowiki.goals.diagnostic import IDK
from evowiki.goals.review import reviews_between
from evowiki.wikiapp.followup import PURPOSE
from evowiki.wikiapp.kchange import answer_check
from evowiki.wikiapp.repo import Commit, MemoryRepo, WikiConflict, WikiInvalid
from evowiki.wikiapp.review import grade_review, review_today
from evowiki.wikiapp.wiki_schemas import ReviewGradeIn
from tests.wikiapp.script import Script
from tests.wikiapp.test_followup import (
    CELL,
    LATER,
    _save_misconception_item,
    fu,
    item_of,
    script_question,
    signals,
)
from tests.wikiapp.test_goal import NOW, Ids
from tests.wikiapp.test_page import organized

OTHER = "c1.procedure"           # s2 covers both c1 cells


@pytest.fixture
def env():
    return MemoryRepo(["u1"]), Script(), Ids()


def right(env, pid, review=False):
    item = item_of(env, pid)
    if review:
        return grade_review(env[0], None, "u1", ReviewGradeIn(
            cell=CELL, choice=item.answer, page_id=pid, section_id="s4"), now=NOW, new_id=env[2])
    return answer_check(env[0], None, "u1", pid, "s4", item.answer, now=NOW, new_id=env[2])


def k_of(env):
    return env[0].load("u1").k


def known(env, cell, n):
    """n right recall answers on `cell` (evidence for the fold scenarios)."""
    repo, _, ids = env
    repo.commit(repo.load("u1"), Commit(aspect=[
        Observe(event_id=ids("aev"), ts=NOW, observation=Observation(
            cell=cell, polarity="+", strength=1.0, kind="recall", evidence_ref=f"quiz:t{i}"))
        for i in range(n)]))


@pytest.mark.parametrize("review", [False, True])
@pytest.mark.parametrize("level", ["sure", "vague", "guess"])
def test_confidence_after_a_right_answer_amends_it(env, level, review):
    pid = organized(env)
    before = k_of(env)                                   # before the answer
    ans = right(env, pid, review)
    plain = k_of(env)                                    # the right answer as recorded
    out = fu(env, pid, level, gw=None, answer_ref=ans.answer_ref)
    k = k_of(env)
    assert out.status == "done" and out.llm_calls == 0 and out.change is not None
    b0, b1, b = (x.belief(CELL, NOW) for x in (before, plain, k))
    m0, m1, m = (x.memory(CELL) for x in (before, plain, k))
    if level == "sure":                                  # unchanged
        assert (b.m, b.direct, m.stability) == (b1.m, b1.direct, m1.stability)
    elif level == "vague":                               # 0.7 of the evidence, FSRS Hard
        assert b.direct - b0.direct == pytest.approx(0.7 * (b1.direct - b0.direct))
        assert b0.m < b.m < b1.m and m.last_tested == NOW and m.stability < m1.stability
    else:                                                # no evidence, no test
        assert (b.m, b.direct, m.stability, m.last_tested) == (
            b0.m, b0.direct, m0.stability, m0.last_tested)
    claims = [e for e in env[0].aspect_log("u1") if isinstance(e, Claim)]
    assert [c.claim for c in claims] == ([] if level == "sure" else [level])
    said = {"sure": "完全掌握", "vague": "有点印象", "guess": "全凭直觉"}[level]
    assert out.quote.kind == "text" and said in out.quote.text
    assert item_of(env, pid).stem in out.quote.text
    [note] = [n for n in k.notes("c1") if n.evidence_ref == ans.answer_ref]
    assert said in note.label                            # what the writer / assistant read
    sig = signals(env)[-1]
    assert (sig.kind, sig.text, sig.outcome, sig.signal_id) == (
        "answer_confidence", said, {"sure": 1.0, "vague": 0.5, "guess": 0.0}[level],
        out.signal_id)
    with pytest.raises(WikiConflict):                    # once per answer: never counted twice
        fu(env, pid, "guess", gw=None, answer_ref=ans.answer_ref)
    if review:                                           # the digest counts it by confidence
        grade = {"sure": "recalled", "vague": "fuzzy", "guess": "forgot"}[level]
        assert reviews_between(env[0].aspect_log("u1"), NOW - timedelta(days=1), NOW)[grade] == 1


def test_a_guess_takes_back_the_fold_the_right_answer_made(env):
    pid = organized(env)
    known(env, OTHER, 3)
    for n in range(1, 6):                                # one right check away from 确定会
        known(env, CELL, 1)
        k = k_of(env)
        if k.belief(CELL, NOW).band is Band.LIKELY:
            break
    ans = right(env, pid)
    assert "s2" in ans.change.folded                     # the right answer folded s2
    out = fu(env, pid, "guess", gw=None, answer_ref=ans.answer_ref)
    assert out.change.unfolded == ["s2"]
    assert not env[0].load("u1").state.pages[pid].page.state("s2").folded
    assert k_of(env).belief(CELL, NOW).band is Band.LIKELY


@pytest.mark.parametrize("level", ["sure", "vague", "guess"])
def test_confidence_needs_a_right_check_answer(env, level):
    pid = organized(env)
    item = item_of(env, pid)
    answer_check(env[0], None, "u1", pid, "s4", (item.answer + 1) % len(item.options), now=NOW,
                 new_id=env[2])
    with pytest.raises(WikiInvalid, match="答对"):         # a wrong answer
        fu(env, pid, level, gw=None)
    g = grade_review(env[0], None, "u1", ReviewGradeIn(cell=CELL, grade="recalled", page_id=pid,
                                                       section_id="s2"), now=NOW, new_id=env[2])
    with pytest.raises(WikiInvalid, match="答对"):         # a cue card, even a 熟悉 one
        fu(env, pid, level, gw=None, sid="s2", answer_ref=g.answer_ref)


@pytest.mark.parametrize("choice", ["slip", "learned", "unclear"])
def test_a_right_answer_takes_no_wrong_answer_choice(env, choice):
    pid = organized(env)
    right(env, pid, review=True)
    with pytest.raises(WikiInvalid, match="没有答错"):
        fu(env, pid, choice, gw=None)


def test_no_amend_after_the_cell_was_tested_again(env):
    pid = organized(env)
    ans = right(env, pid)
    right(env, pid, review=True)                         # the same cell, answered again
    log = len(env[0].aspect_log("u1"))
    with pytest.raises(WikiConflict, match="之后又答过题"):
        fu(env, pid, "vague", gw=None, answer_ref=ans.answer_ref)
    assert len(env[0].aspect_log("u1")) == log
    assert fu(env, pid, "sure", gw=None, answer_ref=ans.answer_ref).status == "done"


# ---- cue-card misses ----

def forgot(env, pid, grade="forgot"):
    return grade_review(env[0], None, "u1", ReviewGradeIn(
        cell=CELL, cells=[OTHER], grade=grade, page_id=pid, section_id="s2"), now=NOW,
        new_id=env[2])


@pytest.mark.parametrize("grade, label", [("forgot", "忘了"), ("fuzzy", "模糊")])
def test_a_cue_card_miss_takes_unclear_with_the_cue_in_the_quote(env, grade, label):
    pid = organized(env)
    g = forgot(env, pid, grade)
    with pytest.raises(WikiInvalid, match="粗心答错"):
        fu(env, pid, "slip", gw=None, sid="s2", answer_ref=g.answer_ref)
    out = fu(env, pid, "unclear", gw=None, sid="s2", answer_ref=g.answer_ref)
    assert out.quote.kind == "text"
    assert "s2 的要点" in out.quote.text and f"：{label}" in out.quote.text


def test_a_cue_card_miss_takes_learned_end_to_end(env):
    pid = organized(env)
    g = forgot(env, pid)
    script_question(env)
    out = fu(env, pid, "learned", sid="s2", answer_ref=g.answer_ref)
    assert out.status == "pending" and out.llm_calls == 1
    [claim] = [e for e in env[0].aspect_log("u1") if isinstance(e, Claim)]
    src = next(e for e in env[0].aspect_log("u1") if e.event_id == claim.source_event_id)
    assert src.observation.kind == "recall" and claim.claim == "learned"
    prompt = env[1].requests(PURPOSE)[0].prompt
    assert "回想卡" in prompt and "他的回想：忘了" in prompt
    [card] = review_today(env[0], "u1", now=LATER).confirms
    assert card.followup_id == out.followup_id and card.kind == "learned"


# ---- a wrong review pick's misconception ----

@pytest.mark.parametrize("offset", [1, 0, None])
def test_a_review_card_returns_the_picked_wrong_options_misconception(env, offset):
    pid = organized(env)
    item = item_of(env, pid)
    misconceptions = tuple("" if i == item.answer else f"错把这个量当作第{i}种量"
                           for i in range(len(item.options)))
    _save_misconception_item(env, pid, item.model_copy(update={"misconceptions": misconceptions}))
    choice = IDK if offset is None else (item.answer + offset) % len(item.options)
    g = grade_review(env[0], None, "u1", ReviewGradeIn(cell=CELL, choice=choice, page_id=pid,
                                                       section_id="s4"), now=NOW, new_id=env[2])
    assert g.misconception == (misconceptions[choice] if offset == 1 else None)


def test_notes_keep_one_line_per_answer(env):
    pid = organized(env)
    ans = right(env, pid)
    fu(env, pid, "vague", gw=None, answer_ref=ans.answer_ref)
    notes = [e for e in env[0].aspect_log("u1") if isinstance(e, AddNote)
             and e.evidence_ref == ans.answer_ref]
    assert len(notes) == 2                               # the answer's, then its replacement
    assert len([n for n in k_of(env).notes("c1") if n.evidence_ref == ans.answer_ref]) == 1
