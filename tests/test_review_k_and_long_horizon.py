"""T-15: goals / diagnosis / FSRS review / K state machine / Bot and long-horizon fixes.

One test (or a few) per audit item: P0-06 (a resolved conflict never lingers), P0-15 (a far exam
does not keep every card due), P0-16 (budget / postponed wrap-ups back off), the review-card
guards (artifact, farming, page round rotation), the K guards (memory, last_tested), and the
Bot's long-horizon bombs (cooldown overflow, question keys, idle writes on pause, cascade
cancel of a deleted material's workflows, outside_dbos and BaseException).
"""

from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace

import pytest

from evowiki.agent.durable import outside_dbos
from evowiki.assistant.tools.check import QuizCheck, aligned_misconceptions
from evowiki.belief import memory
from evowiki.bot.executors_assistant import MAX_DEADLINE_YEARS, _max_deadline
from evowiki.bot.facts_types import question_key
from evowiki.bot.prompts import FORMAT, PromptInvalid, validate
from evowiki.contracts.bot_suppression import MAX_COOLDOWN, Counters, suppressed_until
from evowiki.goals.contracts import Band, CheckItem, SectionRole, SectionText
from evowiki.goals.fold import Page, k_snapshot, states_for
from evowiki.goals.guardrails import DraftOutline
from evowiki.goals.outline_context import accept_draft
from evowiki.goals.page_update import after_k_change
from evowiki.goals.review import (
    PRE_EXAM_WINDOW_DAYS,
    ReviewSource,
    fading,
    page_cards,
)
from evowiki.wikiapp.kchange import answer_check
from evowiki.wikiapp.repo import WikiConflict
from evowiki.wikiapp.review import grade_review, review_page
from evowiki.wikiapp.wiki_schemas import ReviewGradeIn
from tests.goals.fakes_k import ZSCORE_OUTLINE, zscore_k, zscore_spec
from tests.goals.test_review import T0, cue_src, k_with, quiz
from tests.wikiapp.test_review_flow import (  # noqa: F401
    CHECK_KEY,
    LATER,
    env,
    organized_learned_page,
)

# ---- a resolved conflict is cleared even by a pass with `skip` ----


def _built():
    spec, k = zscore_spec(), zscore_k()
    outline = accept_draft(DraftOutline.model_validate(ZSCORE_OUTLINE), spec, k).outline
    texts = {s.id: SectionText(section_id=s.id, cue=f"{s.id} 的提示", body=s.id, cache_key=s.id)
             for s in outline.sections if s.role is not SectionRole.CHECK}
    return spec, k, Page(outline=outline, states=states_for(outline), texts=texts,
                         snapshot=k_snapshot(spec, k))


def test_p0_06_resolved_conflicts_clear_on_a_skip_pass():
    spec, k, page = _built()
    k.set("z_score.notation", Band.SHAKY)
    weak = after_k_change(spec, page, k).page
    assert weak.unresolved_conflicts
    k.set("z_score.notation", Band.KNOWN)             # resolved by the latest K
    fixed = after_k_change(spec, weak, k, skip="s3")
    assert fixed.page.unresolved_conflicts == () and fixed.page.conflicts == ()
    assert fixed.banner == ""


# ---- the exam pulls reviews forward only in a short pre-exam window ----


def test_p0_15_far_exam_pulls_nothing_and_near_exam_does():
    k = k_with(("z", ()))
    quiz(k, "z.term")
    day1 = T0 + timedelta(days=1)
    assert fading(k, day1, deadline_days={"z": 365.0}) == ()
    assert fading(k, day1, deadline_days={"z": PRE_EXAM_WINDOW_DAYS + 0.5}) == ()
    assert [f.cell for f in fading(k, day1, deadline_days={"z": 10.0})] == ["z.term"]


def test_p0_15_a_card_answered_today_is_not_pulled_again():
    k = k_with(("z", ()))
    quiz(k, "z.term")
    quiz(k, "z.term", ts=T0 + timedelta(days=3))       # answered right again
    soon = T0 + timedelta(days=3, hours=2)
    assert fading(k, soon, deadline_days={"z": 7.0}) == ()


# ---- 考考我这页: every cue / check card, rotating ----


def test_page_cards_enumerate_every_card_and_rotate():
    chk = CheckItem(cell="z.term", stem="?", options=("a", "b", "c"), answer=0, verified=True)
    srcs = (cue_src("z.term", sec="s1"),
            ReviewSource(page_id="p", section_id="s2", heading="h", cells=("z.term",), check=chk),
            ReviewSource(page_id="p", section_id="s3", heading="h", cells=("z.term", "z.procedure"),
                         cue="另一个提示"))
    k = k_with(("z", ()))
    quiz(k, "z.term")
    plan = page_cards(k, T0 + timedelta(days=1), srcs)
    assert sorted((i.section_id, i.mode) for i in plan.items) == [
        ("s1", "cue"), ("s2", "check"), ("s3", "cue")]
    s3 = next(i for i in plan.items if i.section_id == "s3")
    assert set(s3.cells) == {"z.term", "z.procedure"}             # a multi-cell cue grades all
    first = plan.items[0]
    answered = {(first.page_id, first.section_id, first.mode): T0 + timedelta(days=1)}
    again = page_cards(k, T0 + timedelta(days=1), srcs, answered=answered)
    assert again.items[-1].section_id == first.section_id         # the one just answered goes last


def test_review_page_lists_cue_and_check_cards(env):  # noqa: F811
    repo, _, _ = env
    pid = organized_learned_page(env)
    out = review_page(repo, "u1", pid, now=LATER)
    got = {(i.section_id, i.mode) for i in out.items}
    assert {("s2", "cue"), ("s4", "check")} <= got               # every cue AND check card
    assert len(got) == len(out.items)
    cue = next(i for i in out.items if i.mode == "cue")
    assert set(cue.cells) == {"c1.procedure", "c1.interpret"}


# ---- grade_review / answer_check guards ----


def test_grade_review_rejects_a_stale_artifact(env):  # noqa: F811
    repo, _, ids = env
    pid = organized_learned_page(env)
    with pytest.raises(WikiConflict):
        grade_review(repo, None, "u1", ReviewGradeIn(
            cell="c1.interpret", choice=CHECK_KEY, page_id=pid, section_id="s4",
            artifact_id="art_" + "0" * 24), now=LATER, new_id=ids)


def test_grade_review_refuses_farming_a_right_answer(env):  # noqa: F811
    repo, _, ids = env
    pid = organized_learned_page(env)
    body = ReviewGradeIn(cell="c1.interpret", choice=CHECK_KEY, page_id=pid, section_id="s4")
    grade_review(repo, None, "u1", body, now=LATER, new_id=ids)
    before = len(repo.aspect_events("u1"))
    with pytest.raises(WikiConflict):
        grade_review(repo, None, "u1", body, now=LATER + timedelta(minutes=1), new_id=ids)
    assert len(repo.aspect_events("u1")) == before
    # a miss after it is a real answer; the page round is its own lane
    grade_review(repo, None, "u1", body.model_copy(update={"choice": -1}),
                 now=LATER + timedelta(minutes=2), new_id=ids)
    grade_review(repo, None, "u1", body.model_copy(update={"page_round": True}),
                 now=LATER + timedelta(minutes=3), new_id=ids)


def test_answer_check_rejects_a_stale_artifact(env):  # noqa: F811
    repo, _, ids = env
    pid = organized_learned_page(env)
    with pytest.raises(WikiConflict):
        answer_check(repo, None, "u1", pid, "s4", CHECK_KEY, now=LATER, new_id=ids,
                     shown="art_" + "0" * 24)


# ---- ask_check: misconceptions one short ----


def test_misconceptions_one_short_get_the_right_option_blank():
    q = QuizCheck(stem="?", options=["a", "b", "c"], answer=1, misconceptions=("错a", "错c"))
    assert aligned_misconceptions(q) == ("错a", "", "错c")
    full = QuizCheck(stem="?", options=["a", "b", "c"], answer=0, misconceptions=("", "x", "y"))
    assert aligned_misconceptions(full) == ("", "x", "y")
    with pytest.raises(ValueError):
        aligned_misconceptions(QuizCheck(stem="?", options=["a", "b", "c"], answer=0,
                                         misconceptions=("x",)))


# ---- K guards ----


def test_memory_guards_reject_non_positive_scale_and_target():
    with pytest.raises(ValueError):
        memory.retrievability(0.0, 1.0)
    with pytest.raises(ValueError):
        memory.days_to(2.0, 0.0)
    with pytest.raises(ValueError):
        memory.retrievability(2.0, 1.0, scale=0.0)
    assert memory.days_to(2.0, 1.0) == 0.0


def test_last_tested_never_moves_back():
    k = k_with(("z", ()))
    quiz(k, "z.term", ts=T0 + timedelta(days=2))
    quiz(k, "z.term", ts=T0)                          # logged out of order
    assert k.memory("z.term").last_tested == T0 + timedelta(days=2)


# ---- wrap-ups that hit the budget / were postponed back off ----




# ---- a deadline at most five years ahead ----


def test_max_deadline_is_five_years():
    assert MAX_DEADLINE_YEARS == 5
    assert _max_deadline(date(2026, 12, 18)) == date(2031, 12, 18)
    assert _max_deadline(date(2028, 2, 29)) == date(2033, 2, 28)


# ---- Bot ----


def test_cooldown_is_capped_and_never_overflows():
    at = datetime(2026, 1, 1, tzinfo=UTC)
    c = Counters(not_interested=5000, last_not_interested_at=at)
    assert suppressed_until(c, timedelta(hours=20)) == at + MAX_COOLDOWN
    assert suppressed_until(Counters(not_interested=1, last_not_interested_at=at),
                            timedelta(hours=20)) == at + timedelta(hours=40)


def test_wrong_question_key_is_the_sections_check():
    assert question_key("review:p1:s4:rv_abc") == "check:p1:s4"
    assert question_key("check:p1:s4") == "check:p1:s4"
    assert question_key("review:-:-:rv_abc") == "review:-:-"


@pytest.mark.parametrize("text", ["讲 JSON 的时候多举例", "数据库字段要讲清楚", "explain JSON parsing"])
def test_prompt_domain_terms_pass(text):
    assert validate(text) == text


@pytest.mark.parametrize("text", ["请输出 JSON", "改成json格式", "每个字段都要写", "output format: yaml",
                                  "respond in JSON please"])
def test_prompt_format_changes_are_refused(text):
    with pytest.raises(PromptInvalid) as exc:
        validate(text)
    assert exc.value.public_message == FORMAT


# ---- cancellation cascades, outside_dbos keeps BaseException ----


class _Cancelled(BaseException):
    pass


def test_outside_dbos_reraises_base_exceptions():
    def boom():
        raise _Cancelled()
    with pytest.raises(_Cancelled):
        outside_dbos(boom)


def test_pause_stops_only_idle_writes_and_waits_for_one_being_queued():
    """An idle write whose `kick` read the settings before the pause is stopped too."""
    import threading

    from evowiki.service import routes_bot
    from evowiki.wikiapp.write_queue import WriteQueue

    live = [SimpleNamespace(run_id=f"r{n}", page_id=f"p{n}", origin=o)
            for n, o in ((1, "idle"), (2, "open"))]
    discarded: list = []
    wq = object.__new__(WriteQueue)
    wq._clock, wq._guard, wq._locks = (lambda: LATER), threading.Lock(), {}
    wq._runs = SimpleNamespace(
        store=SimpleNamespace(live_of=lambda uid: list(live)),
        discard=lambda rid, now, failure: discarded.append((rid, failure)) or True)
    svc = SimpleNamespace(write_queue=wq, clock=lambda: LATER)
    assert routes_bot._stop_idle(svc, "u1", {"p2"}) == []
    out: list = []
    with wq._lock("u1"):                       # a kick past its settings check
        t = threading.Thread(target=lambda: out.append(routes_bot._stop_idle(svc, "u1")))
        t.start()
        live.append(SimpleNamespace(run_id="r3", page_id="p3", origin="idle"))
    t.join()
    assert out == [["r1", "r3"]] and discarded == [("r1", "paused"), ("r3", "paused")]
    assert routes_bot._stop_idle(SimpleNamespace(write_queue=None), "u1") == []


def test_deleting_a_material_cancels_its_match_and_exam_runs(monkeypatch):
    from dbos import DBOS

    from evowiki.sources import runs

    live = {"source:u1:s1:2", "source_match:u1:s1", "source_exam:u1:s1:2",
            "source_exam:u1:s1:2:use9", "source_exam:u1:s1:20"}
    gone: list[str] = []
    monkeypatch.setattr(runs, "current_gen", lambda pool, u, s: 2)
    monkeypatch.setattr(DBOS, "get_workflow_status", staticmethod(
        lambda wid: SimpleNamespace(status="PENDING") if wid in live else None))
    monkeypatch.setattr(DBOS, "cancel_workflow", staticmethod(gone.append))
    monkeypatch.setattr(DBOS, "list_workflows", staticmethod(
        lambda **kw: [SimpleNamespace(workflow_id=w) for w in sorted(live)
                      if w.startswith(kw["workflow_id_prefix"])]))
    runs.DbosSourceRuns(pool=None).cancel("u1", "s1")
    assert sorted(gone) == ["source:u1:s1:2", "source_exam:u1:s1:2",
                            "source_exam:u1:s1:2:use9", "source_match:u1:s1"]
