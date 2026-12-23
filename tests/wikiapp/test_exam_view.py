"""真题 on a page (wikiapp.exam_view): the questions, answers on the page, self-reports, the
material's summary. MemoryRepo for the wiki, the disposable Postgres for materials; no LLM."""

from datetime import timedelta

import pytest

from evowiki.belief.aspects import AddNote, Observe
from evowiki.goals.diagnostic import IDK_STRENGTH
from evowiki.sources import exam_store, store
from evowiki.wikiapp.exam_view import _choices, answer_item, exam_summary, page_exam, self_report
from evowiki.wikiapp.followup import followup
from evowiki.wikiapp.repo import MemoryRepo, WikiInvalid
from evowiki.wikiapp.wiki_schemas import IDK, CheckFollowupIn
from tests.runtime.helpers import make_user
from tests.sources.test_exam_store import _item
from tests.sources.test_store import _src
from tests.wikiapp.script import Script
from tests.wikiapp.test_goal import NOW, Ids
from tests.wikiapp.test_page import organized

NINE = tuple(f"{chr(65 + i)}. 选项{i}" for i in range(9))
ITEMS = [
    _item("g", 0, kind="group", stem="阅读下面材料：某班成绩均值 70，标准差 10。", options=(),
          answer=None, has_key=False, node_id=None, attach="pending"),
    _item("i1", 1, parent_id="g", stem="z = -1 表示？", options=("A. 低一个标准差", "B. 低 1 分"),
          answer="A", page=5, node_id="c1", cell="c1.interpret"),
    _item("i2", 2, kind="multi", stem="哪些说法对？", options=("A. 甲", "B. 乙", "C. 丙"),
          answer="AC", explanation="甲和丙都对。", node_id="c2", cell="c2.term"),
    _item("i3", 3, kind="tf", stem="z 没有单位。", options=(), answer="错", node_id="c1"),
    _item("i4", 4, kind="open", stem="写出 z 的公式。", options=(), answer="z=(x-μ)/σ",
          node_id="c1", cell="c1.interpret"),
    _item("i5", 5, stem="没有答案的选择题", answer=None, has_key=False, node_id="c2"),
    _item("i6", 6, stem="九个选项", options=NINE, answer="B", node_id="c2"),
    _item("i7", 7, kind="open", options=(), stem="别的点", node_id="zz"),
]


@pytest.fixture
def env(pool):
    make_user(pool, "u1")
    with pool.connection() as conn:
        store.insert_source(conn, _src("s1", "u1", sha="a", title="2023 真题", page_offset=2),
                            b"x", "application/pdf")
        store.add_use(conn, "u1", "s1", "exam", now=NOW)
        exam_store.replace_items(conn, "u1", "s1", ITEMS, gen=1, now=NOW)
    e = (MemoryRepo(["u1"]), Script(), Ids())
    pid = organized(e)
    return e, pid, pool


def _exam(env, now=NOW):
    (repo, _, _), pid, pool = env
    with pool.connection() as conn:
        return page_exam(conn, repo.load("u1"), "u1", pid, now=now)


def _by_id(out):
    return {o.item_id: o for o in out.items}


def test_page_exam_lists_every_question_and_withholds_graded_keys(env):
    out = _exam(env)
    assert [o.item_id for o in out.items] == ["i1", "i2", "i3", "i4", "i5", "i6"]
    assert out.sources == ["2023 真题"] and out.frequent is True     # c1: i1, i3, i4
    got = _by_id(out)
    assert {k: o.graded for k, o in got.items()} == {
        "i1": True, "i2": True, "i3": True, "i4": False, "i5": False, "i6": True}
    i1 = got["i1"]
    assert i1.options == ["低一个标准差", "低 1 分"]                # the card draws the letters
    assert (i1.answer, i1.explanation, i1.correct, i1.answered) == (None, None, None, None)
    assert i1.context == "阅读下面材料：某班成绩均值 70，标准差 10。" and i1.section_id is not None
    assert got["i3"].options == ["对", "错"]
    i4 = got["i4"]
    assert (i4.kind, i4.has_key, i4.answer, i4.page, i4.printed_page, i4.done) == (
        "open", True, "z=(x-μ)/σ", 3, "1", False)
    assert i4.source_title == "2023 真题" and i4.section_id is None
    assert got["i5"].answer is None and got["i5"].has_key is False


def test_page_exam_nothing_attached_and_unknown_page(env):
    (repo, _, _), _, pool = env
    with pool.connection() as conn:
        exam_store.replace_items(conn, "u1", "s1", [_item("x", node_id="zz")], gen=2, now=NOW)
    out = _exam(env)
    assert (out.items, out.frequent) == ([], False)
    with pool.connection() as conn, pytest.raises(LookupError):
        page_exam(conn, repo.load("u1"), "u1", "pg_nope", now=NOW)


def test_page_exam_frequent_and_deleted_source(env):
    _, _, pool = env
    many = [_item(f"f{i}", i, kind="open", options=(), answer="x", node_id="c1") for i in range(3)]
    with pool.connection() as conn:
        exam_store.replace_items(conn, "u1", "s1", many, gen=2, now=NOW)
    out = _exam(env)
    assert out.frequent is True and len(out.items) == 3
    with pool.connection() as conn:
        store.soft_delete(conn, "u1", "s1", NOW)
    out = _exam(env)
    assert (out.items, out.frequent) == ([], False)


def test_options_lose_their_printed_labels():
    """The card draws A / B / C itself: 「A. 1」 is shown as 「1」 (each option only its own label;
    nothing is taken off an option that would then be empty)."""
    it = _item("o", stem="选哪个？", options=("A. 1", "B、可逆", "(C) 三", "（D）四", "E)", "F 不变", "A. 错位"),
               answer="B")
    assert _choices(it) == ["1", "可逆", "三", "四", "E)", "F 不变", "A. 错位"]


def _answer(env, item_id, choice, now=NOW):
    (repo, _, ids), _, pool = env
    return answer_item(repo, pool, "u1", item_id, choice, now=now, new_id=ids).status


def _obs(repo, item_id):
    return [e.observation for e in repo.aspect_log("u1") if isinstance(e, Observe)
            and e.observation.evidence_ref.startswith(f"exam:{item_id}:")]


def test_a_graded_answer_is_quiz_evidence_and_shows_the_key(env):
    repo = env[0][0]
    assert _answer(env, "i1", [0]) == "k"
    [o] = _obs(repo, "i1")
    assert (o.kind, o.polarity, o.strength, o.cell, o.evidence_ref) == (
        "quiz", "+", 1.0, "c1.interpret", "exam:i1:2026-10-08")
    [note] = [e for e in repo.aspect_log("u1") if isinstance(e, AddNote)
              and e.evidence_ref == o.evidence_ref]
    assert note.text == "低一个标准差"
    assert note.label == "题目：z = -1 表示？；选了「低一个标准差」；正确答案「低一个标准差」"
    i1 = _by_id(_exam(env))["i1"]
    assert (i1.answered, i1.correct, i1.answer, i1.done, i1.answer_ref) == (
        [0], [0], "A", True, "exam:i1:2026-10-08")
    assert _answer(env, "i1", [1]) == "duplicate"              # once a day
    assert _by_id(_exam(env, NOW + timedelta(days=1)))["i1"].answered is None


def test_multi_wrong_and_idk_answers(env):
    repo = env[0][0]
    assert _answer(env, "i2", [2, 1]) == "k"                   # picked B, C; key A, C
    [o] = _obs(repo, "i2")
    assert (o.polarity, o.strength) == ("-", 1.0)
    i2 = _by_id(_exam(env))["i2"]
    assert (i2.answered, i2.correct, i2.explanation) == ([1, 2], [0, 2], "甲和丙都对。")
    assert _answer(env, "i6", [IDK]) == "score"                # no cell: recorded only
    assert _by_id(_exam(env))["i6"].answered == [IDK]
    assert _answer(env, "i2", [IDK], NOW + timedelta(days=1)) == "k"
    assert [(x.polarity, x.strength) for x in _obs(repo, "i2")] == [("-", 1.0), ("-", IDK_STRENGTH)]


@pytest.mark.parametrize(("item_id", "choice"), [
    ("i1", [0, 1]), ("i1", [5]), ("i3", [2]), ("i2", [0, 0]), ("i4", [0]), ("i5", [0]),
])
def test_answers_that_do_not_fit_are_refused(env, item_id, choice):
    with pytest.raises(WikiInvalid):
        _answer(env, item_id, choice)


def test_a_follow_up_works_on_a_graded_answer(env):
    """还没掌握 after a wrong 真题 answer: the follow-up finds it by its answer_ref and quotes its
    question from the note label (0 LLM calls)."""
    (repo, _, ids), pid, _ = env
    assert _answer(env, "i1", [1]) == "k"
    i1 = _by_id(_exam(env))["i1"]
    out = followup(repo, None, "u1", pid, i1.section_id,
                   CheckFollowupIn(choice="unclear", answer_ref=i1.answer_ref), now=NOW, new_id=ids)
    assert out.quote is not None and "z = -1 表示？" in out.quote.text


def _self(env, item_id, result, now=NOW):
    (repo, _, ids), _, pool = env
    return self_report(repo, pool, "u1", item_id, result, now=now, new_id=ids).status


def test_self_report_evidence_once_a_day(env):
    repo = env[0][0]
    assert _self(env, "i4", "right") == "k"
    [obs] = [e for e in repo.aspect_log("u1") if isinstance(e, Observe)
             and e.observation.evidence_ref.startswith("exam:i4:")]
    o = obs.observation
    assert (o.kind, o.polarity, o.strength, o.cell, o.evidence_ref) == (
        "self", "+", 0.5, "c1.interpret", "exam:i4:2026-10-08")
    [note] = [e for e in repo.aspect_log("u1") if isinstance(e, AddNote)
              and e.evidence_ref == o.evidence_ref]
    assert note.text == "我答对了" and "自评「我答对了」" in note.label
    assert _self(env, "i4", "wrong") == "duplicate"           # graded once a day
    assert _self(env, "i4", "right") == "duplicate"
    assert _self(env, "i4", "wrong", NOW + timedelta(days=1)) == "k"
    log = [e for e in repo.aspect_log("u1") if isinstance(e, Observe)
           and e.observation.evidence_ref.startswith("exam:i4:")]
    assert [e.observation.polarity for e in log] == ["+", "-"]


def test_self_report_score_done_and_refusals(env):
    repo = env[0][0]
    before = len(repo.aspect_log("u1"))
    with pytest.raises(WikiInvalid) as exc:
        _self(env, "i3", "right")
    assert exc.value.error_code == "auto_graded_question"
    assert _self(env, "i7", "right") == "score"               # no cell
    assert _self(env, "i5", "done") == "done"
    assert _self(env, "i5", "done") == "duplicate"
    assert len(repo.aspect_log("u1")) == before                # no evidence for either
    with pytest.raises(WikiInvalid, match="这道题没有答案，只能标做完"):
        _self(env, "i5", "right")
    for bad in ("nope", "g"):
        with pytest.raises(LookupError):
            _self(env, bad, "done")
    assert {k: o.done for k, o in _by_id(_exam(env)).items()} == {
        "i1": False, "i2": False, "i3": False, "i4": False, "i5": True, "i6": False}


def test_exam_summary(env):
    _, _, pool = env
    with pool.connection() as conn:
        _undo_exam_use(conn)
        assert exam_summary(conn, "u1", "s1") is None              # no exam use
        store.add_use(conn, "u1", "s1", "exam", now=NOW)
        lost = [_item("u1x", 0, number="3", stem="已知函数 f(x)=x²，" + "求" * 70,
                      attach="unattached", node_id=None, attach_note="没有对应的知识点"),
                _item("u2x", 1, number=None, stem="短题", attach="unattached", node_id=None),
                _item("bad", 2, status="unreadable"), _item("ok", 3)]
        exam_store.replace_items(conn, "u1", "s1", lost, gen=1, now=NOW)
        s = exam_summary(conn, "u1", "s1")
        assert s is not None and s.state == "extracting"            # no record yet
        assert (s.items, s.attached, s.unattached, s.pending, s.unreadable, s.incomplete) == (
            4, 1, 2, 0, 1, 0)
        assert s.unattached_items[0].startswith("第 3 题：已知函数 f(x)=x²，")
        assert s.unattached_items[0].endswith("…（没有对应的知识点）")
        assert s.unattached_items[1] == "短题"
        store.set_progress(conn, "u1", "s1", {"exam": {"state": "failed", "detail": "题目没抽出来"}})
        s = exam_summary(conn, "u1", "s1")
        assert (s.state, s.detail) == ("failed", "题目没抽出来")


def _undo_exam_use(conn) -> None:
    for u in store.uses_of(conn, "u1", "s1"):
        if u["use"] == "exam":
            assert store.delete_use(conn, "u1", u["use_id"])


@pytest.mark.parametrize(("progress", "expected"), [
    ({"exam": {"state": "failed", "detail": "未能提取题目，请重试"}}, None),
    ({"end": "error"}, None),
    ({"exam": {"state": "failed", "detail": "文件打不开"}}, "文件打不开"),
])
def test_failed_exam_summary_leaves_stock_copy_to_the_ui(monkeypatch, progress, expected):
    row = _src(status="ready", progress=progress)
    monkeypatch.setattr(store, "get_source", lambda *_: row)
    monkeypatch.setattr(store, "uses_of", lambda *_: [{"use": "exam"}])
    monkeypatch.setattr(exam_store, "items_of_source", lambda *_: [])
    summary = exam_summary(None, "u1", "s1")
    assert (summary.state, summary.detail) == ("failed", expected)


def test_undoing_the_exam_use_hides_the_block_and_frequent(env):
    """「这不是往年题」: the assistant's undo deletes the exam use; the page's 真题练习 block,
    its open items, 常考 and self-reports go with it."""
    out = _exam(env)
    assert len(out.items) == 6 and out.frequent is True
    _, _, pool = env
    with pool.connection() as conn:
        _undo_exam_use(conn)
        assert exam_store.frequent_nodes(exam_store.exam_counts(conn, "u1")) == frozenset()
    out = _exam(env)
    assert (out.items, out.frequent) == ([], False)
    with pytest.raises(LookupError):
        _self(env, "i4", "right")


@pytest.mark.parametrize(("progress", "status", "want"), [
    ({}, "reading", ("extracting", None)),                              # the import is running
    ({"end": "done", "mode": "full"}, "ready", ("extracting", None)),   # the workflow is next
    ({"end": "done"}, "ready", ("extracting", None)),                   # an end before modes
    ({"end": "error", "detail": "坏了"}, "ready", ("failed", None)),
    ({}, "failed", ("failed", None)),
    ({"end": "done", "mode": "ask"}, "ready", None),                    # no extraction comes
])
def test_exam_summary_without_a_record_never_extracts_forever(env, progress, status, want):
    _, _, pool = env
    with pool.connection() as conn:
        store.set_progress(conn, "u1", "s1", progress)
        conn.execute("update source set status = %s where source_id = 's1'", (status,))
        s = exam_summary(conn, "u1", "s1")
    assert (None if s is None else (s.state, s.detail)) == want


def test_self_report_runs_k_change_and_records_signal(env):
    from evowiki.wikiapp.events import PageSaved, SignalRecorded
    repo, pid = env[0][0], env[1]
    n = len(repo._wiki["u1"])
    assert _self(env, "i4", "right") == "k"
    new = [e.body for e in repo._wiki["u1"][n:]]
    saved = [b for b in new if isinstance(b, PageSaved)]
    assert saved and all(b.action == "exam_self" and b.record.page_id == pid for b in saved)
    [sig] = [b.signal for b in new if isinstance(b, SignalRecorded)]
    assert (sig.kind, sig.page_id, sig.outcome) == ("block_result", pid, 1.0)
    assert "我答对了" in sig.text
    n = len(repo._wiki["u1"])
    assert _self(env, "i7", "wrong") == "score"                # no cell: signal only, no K change
    new = [e.body for e in repo._wiki["u1"][n:]]
    assert [type(b).__name__ for b in new] == ["SignalRecorded"] and new[0].signal.outcome == 0.0


def test_self_report_day_is_local_and_one_graded_key(env):
    _, _, pool = env
    late = NOW.replace(hour=20)                                # 04:00 next day in Asia/Shanghai
    assert _self(env, "i4", "wrong", late) == "k"
    log = [e for e in env[0][0].aspect_log("u1") if isinstance(e, Observe)]
    assert log[-1].observation.evidence_ref == "exam:i4:2026-10-09"
    assert _self(env, "i4", "right", late) == "duplicate"
    with pytest.raises(WikiInvalid) as exc:
        _self(env, "i4", "done", late)
    assert exc.value.error_code == "question_has_key"
    with pool.connection() as conn:
        keys = {r["mark_key"] for r in conn.execute("select mark_key from source_item_mark").fetchall()}
        # a racing right after the check: the shared key refuses it
        assert not exam_store.add_mark(conn, "u1", "i4", "right", day=late.date().replace(day=9),
                                       at=late)
    assert keys == {"exam:i4:2026-10-09"}


# ---- shared-item page attribution and transactional PG eligibility ----

def _pg_two_pages_env(pool):
    """PgRepo with two organized pages sharing concept c1 (and exam items i1, i4, i5)."""
    from evowiki.wikiapp.events import PageSaved
    from evowiki.wikiapp.repo import PgRepo
    from tests.wikiapp.test_organize import add_page
    from tests.wikiapp.test_page import commit_wiki

    make_user(pool, "u1")
    with pool.connection() as conn:
        store.insert_source(conn, _src("s1", "u1", sha="a", title="2023 真题", page_offset=2),
                            b"x", "application/pdf")
        store.add_use(conn, "u1", "s1", "exam", now=NOW)
        exam_store.replace_items(conn, "u1", "s1", ITEMS, gen=1, now=NOW)
    repo, script, ids = PgRepo(pool), Script(), Ids()
    e = (repo, script, ids)
    pid1 = organized(e)
    pid2 = add_page(repo, ids, title="z 分数（第二页）")
    snap = repo.load("u1")
    rec1 = snap.state.pages[pid1]
    rec2 = snap.state.pages[pid2].model_copy(update={
        "targets": rec1.targets,
        "page": rec1.page.model_copy(
            update={"outline": rec1.page.outline.model_copy(update={"page_id": pid2})}),
    })
    commit_wiki(e, PageSaved(record=rec2, action="test"))
    return repo, ids, pid1, pid2


def _pg_counts(pool, user_id: str = "u1") -> tuple[int, int, int]:
    with pool.connection() as conn:
        marks = conn.execute(
            "select count(*) as n from source_item_mark where user_id = %s", (user_id,)
        ).fetchone()["n"]
        aspects = conn.execute(
            "select count(*) as n from aspect_event where user_id = %s", (user_id,)
        ).fetchone()["n"]
        signals = conn.execute(
            "select count(*) as n from wiki_event where user_id = %s and type = 'signal_recorded'",
            (user_id,),
        ).fetchone()["n"]
    return marks, aspects, signals


def test_shared_item_page_attribution_and_legacy_compatibility(pool):
    """two pages share the same cell and exam item; answering on page 2 with page_id records
    the signal on page 2 while keeping per-item daily dedup; legacy clients without page_id omit
    ambiguous page attribution instead of guessing page 1, and keep working when unique."""
    from evowiki.wikiapp.events import PagesTrashed, SignalRecorded
    from tests.wikiapp.test_page import commit_wiki

    repo, ids, pid1, pid2 = _pg_two_pages_env(pool)
    with pool.connection() as conn:
        snap = repo.load("u1")
        e1 = page_exam(conn, snap, "u1", pid1, now=NOW)
        e2 = page_exam(conn, snap, "u1", pid2, now=NOW)
    assert "i1" in _by_id(e1) and "i1" in _by_id(e2)
    assert "i4" in _by_id(e1) and "i4" in _by_id(e2)

    # New client sends displayed page_id = pid2 for graded answer -> signal lands on pid2
    out = answer_item(repo, pool, "u1", "i1", [0], now=NOW, new_id=ids, page_id=pid2)
    assert out.status == "k"
    sigs = [e.body.signal for e in repo.wiki_events_of("u1", {"signal_recorded"})
            if isinstance(e.body, SignalRecorded)]
    assert sigs[-1].page_id == pid2
    # Daily per-item dedup still holds even when submitting again from page 1
    assert answer_item(repo, pool, "u1", "i1", [0], now=NOW, new_id=ids, page_id=pid1).status == "duplicate"

    # New client sends displayed page_id = pid2 for self-report -> signal lands on pid2
    out_self = self_report(repo, pool, "u1", "i4", "right", now=NOW, new_id=ids, page_id=pid2)
    assert out_self.status == "k"
    sigs = [e.body.signal for e in repo.wiki_events_of("u1", {"signal_recorded"})
            if isinstance(e.body, SignalRecorded)]
    assert sigs[-1].page_id == pid2

    # Unrelated or unknown page_id must be rejected with zero writes
    from evowiki.wikiapp.events import PageRecord, PageSaved
    pid_other = "pg_other_unrelated"
    commit_wiki((repo, Script(), ids), PageSaved(
        record=PageRecord(page_id=pid_other, title="无关页", goal="无关",
                          concepts=("c_other",), targets=("c_other",), created_at=NOW),
        action="test"))
    counts_before = _pg_counts(pool)
    with pytest.raises(WikiInvalid) as inv_exc:
        answer_item(repo, pool, "u1", "i1", [0], now=NOW + timedelta(days=1), new_id=ids, page_id=pid_other)
    assert inv_exc.value.error_code == "item_not_on_page"
    with pytest.raises(LookupError):
        answer_item(repo, pool, "u1", "i1", [0], now=NOW + timedelta(days=1), new_id=ids, page_id="pg_nope")
    assert _pg_counts(pool) == counts_before

    # Legacy client (no page_id) when AMBIGUOUS across pid1 and pid2: must NOT guess pid1
    day2 = NOW + timedelta(days=1)
    assert answer_item(repo, pool, "u1", "i1", [0], now=day2, new_id=ids).status == "k"
    sigs = [e.body.signal for e in repo.wiki_events_of("u1", {"signal_recorded"})
            if isinstance(e.body, SignalRecorded)]
    assert sigs[-1].page_id is None

    # Legacy client (no page_id) when UNAMBIGUOUS (pid1 trashed -> only pid2 remains): attributes to pid2
    commit_wiki((repo, Script(), ids), PagesTrashed(page_ids=(pid1,)))
    day3 = NOW + timedelta(days=2)
    assert answer_item(repo, pool, "u1", "i1", [0], now=day3, new_id=ids).status == "k"
    sigs = [e.body.signal for e in repo.wiki_events_of("u1", {"signal_recorded"})
            if isinstance(e.body, SignalRecorded)]
    assert sigs[-1].page_id == pid2


@pytest.mark.parametrize("mutation", ["soft_delete", "revoke_use", "replace_item"])
@pytest.mark.parametrize("path", ["answer", "self", "done"])
def test_exam_submit_rechecks_eligibility_inside_pg_transaction(pool, monkeypatch, mutation, path):
    """between reading the item and committing on PgRepo, soft-deleting the source, revoking
    the exam use, or replacing the item version MUST fail inside the transaction and roll back all
    marks, aspect events, and learning signals across auto-graded, self-graded, and mark-done."""
    from evowiki.wikiapp import exam_view
    from evowiki.wikiapp.repo import PgRepo, WikiConflict

    make_user(pool, "u1")
    with pool.connection() as conn:
        store.insert_source(conn, _src("s1", "u1", sha="a", title="2023 真题", page_offset=2),
                            b"x", "application/pdf")
        store.add_use(conn, "u1", "s1", "exam", now=NOW)
        exam_store.replace_items(conn, "u1", "s1", ITEMS, gen=1, now=NOW)
    repo, ids = PgRepo(pool), Ids()
    organized((repo, Script(), ids))

    item_id = {"answer": "i1", "self": "i4", "done": "i5"}[path]
    injected = {"done": False}
    orig_local_day = exam_view.local_day

    def inject_after_read(conn, user_id, now):
        day = orig_local_day(conn, user_id, now)
        if not injected["done"]:
            injected["done"] = True
            with pool.connection() as mconn:
                if mutation == "soft_delete":
                    assert store.soft_delete(mconn, "u1", "s1", NOW)
                elif mutation == "revoke_use":
                    _undo_exam_use(mconn)
                elif mutation == "replace_item":
                    updated = [
                        it if it.item_id != item_id else _item(
                            item_id, it.ord, kind=it.kind, parent_id=it.parent_id,
                            stem=it.stem + "（修订版）", options=it.options,
                            answer=it.answer, has_key=it.has_key, node_id=it.node_id, cell=it.cell)
                        for it in ITEMS
                    ]
                    exam_store.replace_items(mconn, "u1", "s1", updated, gen=2, now=NOW)
                mconn.commit()
        return day

    monkeypatch.setattr(exam_view, "local_day", inject_after_read)
    counts_before = _pg_counts(pool)
    expected_exc = WikiConflict if mutation == "replace_item" else LookupError
    with pytest.raises(expected_exc):
        if path == "answer":
            answer_item(repo, pool, "u1", item_id, [0], now=NOW, new_id=ids)
        elif path == "self":
            self_report(repo, pool, "u1", item_id, "right", now=NOW, new_id=ids)
        else:
            self_report(repo, pool, "u1", item_id, "done", now=NOW, new_id=ids)
    assert injected["done"] is True
    assert _pg_counts(pool) == counts_before


@pytest.mark.parametrize("mutation", ["soft_delete", "revoke_use", "replace_item"])
def test_exam_submit_serializes_with_concurrent_pg_transaction(pool, monkeypatch, mutation):
    """#79 concurrency: a concurrent PostgreSQL transaction holding a lock on source / source_use /
    source_item serializes cleanly with PgRepo.commit's FOR SHARE verification; once the mutator
    commits, the waiting submit wakes up inside its transaction, rejects, and rolls back completely."""
    import threading

    from evowiki.wikiapp import exam_view
    from evowiki.wikiapp.repo import PgRepo, WikiConflict

    make_user(pool, "u1")
    with pool.connection() as conn:
        store.insert_source(conn, _src("s1", "u1", sha="a", title="2023 真题", page_offset=2),
                            b"x", "application/pdf")
        store.add_use(conn, "u1", "s1", "exam", now=NOW)
        exam_store.replace_items(conn, "u1", "s1", ITEMS, gen=1, now=NOW)
    repo, ids = PgRepo(pool), Ids()
    organized((repo, Script(), ids))

    read_done = threading.Event()
    mutator_locked = threading.Event()
    release_mutator = threading.Event()
    mutator_err: list[BaseException] = []
    orig_local_day = exam_view.local_day

    def wait_after_read(conn, user_id, now):
        day = orig_local_day(conn, user_id, now)
        read_done.set()
        assert mutator_locked.wait(timeout=5.0)
        return day

    def mutator():
        try:
            assert read_done.wait(timeout=5.0)
            with pool.connection() as mconn, mconn.transaction():
                if mutation == "soft_delete":
                    assert store.soft_delete(mconn, "u1", "s1", NOW)
                elif mutation == "revoke_use":
                    _undo_exam_use(mconn)
                elif mutation == "replace_item":
                    updated = [
                        it if it.item_id != "i1" else _item(
                            "i1", it.ord, kind=it.kind, parent_id=it.parent_id,
                            stem="新版本题干", options=it.options,
                            answer=it.answer, has_key=it.has_key, node_id=it.node_id, cell=it.cell)
                        for it in ITEMS
                    ]
                    exam_store.replace_items(mconn, "u1", "s1", updated, gen=2, now=NOW)
                mutator_locked.set()
                assert release_mutator.wait(timeout=5.0)
        except Exception as exc:  # noqa: BLE001 — surface thread failure to test assertion
            mutator_err.append(exc)
            mutator_locked.set()

    monkeypatch.setattr(exam_view, "local_day", wait_after_read)
    counts_before = _pg_counts(pool)
    t = threading.Thread(target=mutator, daemon=True)
    t.start()
    timer = threading.Timer(0.15, release_mutator.set)
    timer.start()
    expected_exc = WikiConflict if mutation == "replace_item" else LookupError
    try:
        with pytest.raises(expected_exc):
            answer_item(repo, pool, "u1", "i1", [0], now=NOW, new_id=ids)
    finally:
        release_mutator.set()
        timer.cancel()
        t.join(timeout=5.0)
    assert not mutator_err, mutator_err
    assert _pg_counts(pool) == counts_before


def test_exam_http_routes_page_attribution_version_and_409_codes(pool, monkeypatch):
    """#78/#79/#80 HTTP contract: page_id + item_version accepted, legacy payload supported,
    stale item_version returns 409 exam_item_changed, racing duplicate returns 409 exam_duplicate,
    and generic snapshot WikiConflict returns 409 wiki_conflict."""
    from fastapi.testclient import TestClient

    from evowiki.retrieval.embed import HashingEmbedder
    from evowiki.service.app import create_app
    from evowiki.service.deps import Services
    from evowiki.wikiapp.events import SignalRecorded
    from evowiki.wikiapp.repo import PgRepo, WikiConflict
    from tests.runtime.helpers import seed_runtime
    from tests.service.conftest import H

    ctx = seed_runtime(pool)
    repo, ids, _pid1, pid2 = _pg_two_pages_env(pool)
    svc = Services(pool=pool, ctx=ctx, embedder=HashingEmbedder(), gateway=None,
                   clock=lambda: NOW, new_id=ids)
    client = TestClient(create_app(svc), base_url="http://127.0.0.1")

    page2_exam = client.get(f"/wiki/pages/{pid2}/exam", headers=H("u1"))
    assert page2_exam.status_code == 200
    i1_out = next(x for x in page2_exam.json()["items"] if x["item_id"] == "i1")
    assert i1_out["item_version"]

    # Stale item_version -> 409 with code exam_item_changed
    stale = client.post("/wiki/exam/items/i1/answer", headers=H("u1"),
                        json={"choice": [0], "page_id": pid2, "item_version": "v0:stale"})
    assert stale.status_code == 409 and stale.json()["code"] == "exam_item_changed"

    # Valid page_id + item_version -> 200 and signal recorded on pid2
    ok = client.post("/wiki/exam/items/i1/answer", headers=H("u1"),
                     json={"choice": [0], "page_id": pid2, "item_version": i1_out["item_version"]})
    assert ok.status_code == 200 and ok.json() == {"status": "k"}
    sigs = [e.body.signal for e in repo.wiki_events_of("u1", {"signal_recorded"})
            if isinstance(e.body, SignalRecorded)]
    assert sigs[-1].page_id == pid2

    # Racing duplicate (add_mark returns False) -> 409 with explicit code exam_duplicate
    orig_add_mark = exam_store.add_mark
    monkeypatch.setattr(exam_store, "add_mark", lambda *a, **kw: False)
    dup_race = client.post("/wiki/exam/items/i2/answer", headers=H("u1"),
                           json={"choice": [0, 2], "page_id": pid2})
    assert dup_race.status_code == 409 and dup_race.json()["code"] == "exam_duplicate"
    monkeypatch.setattr(exam_store, "add_mark", orig_add_mark)

    # Generic snapshot WikiConflict -> 409 with code wiki_conflict (NOT exam_duplicate)
    monkeypatch.setattr(PgRepo, "commit", lambda *a, **kw: (_ for _ in ()).throw(WikiConflict()))
    generic_409 = client.post("/wiki/exam/items/i2/answer", headers=H("u1"),
                              json={"choice": [0, 2], "page_id": pid2})
    assert generic_409.status_code == 409 and generic_409.json()["code"] == "wiki_conflict"


# ---- batch source lookup in page_exam (O(1) SQL instead of N+1) ----

class _CountingCursor:
    def __init__(self, inner, queries: list[str]):
        self._inner = inner
        self._queries = queries

    def execute(self, query, params=None, *args, **kwargs):
        self._queries.append(str(query))
        return self._inner.execute(query, params, *args, **kwargs)

    def __enter__(self):
        self._inner.__enter__()
        return self

    def __exit__(self, *args):
        return self._inner.__exit__(*args)

    def __getattr__(self, name):
        return getattr(self._inner, name)


class _CountingConn:
    """Thin proxy around a psycopg.Connection that records executed SQL statements."""

    def __init__(self, inner):
        self._inner = inner
        self.queries: list[str] = []

    def execute(self, query, params=None, *args, **kwargs):
        self.queries.append(str(query))
        return self._inner.execute(query, params, *args, **kwargs)

    def cursor(self, *args, **kwargs):
        return _CountingCursor(self._inner.cursor(*args, **kwargs), self.queries)

    def __getattr__(self, name):
        return getattr(self._inner, name)


def test_page_exam_batch_source_lookup_constant_sql_and_exact_output(pool):
    """with 1, 11, and 101 distinct exam sources on a page (plus soft-deleted and foreign
    controls), page_exam executes a constant O(1) number of SQL queries after snapshot load and
    preserves exact source ordering, ownership, soft-delete filtering, and printed page offsets."""
    make_user(pool, "u1")
    make_user(pool, "u2")
    e = (MemoryRepo(["u1"]), Script(), Ids())
    pid = organized(e)
    snap = e[0].load("u1")

    # Control: foreign user's exam source and soft-deleted source must never leak
    with pool.connection() as conn:
        store.insert_source(conn, _src("foreign_s", "u2", sha="for", title="别的用户真题"),
                            b"x", "application/pdf")
        store.add_use(conn, "u2", "foreign_s", "exam", now=NOW)
        exam_store.replace_items(conn, "u2", "foreign_s",
                                 [_item("fi", 0, source="foreign_s", node_id="c1")], gen=1, now=NOW)
        store.insert_source(conn, _src("del_s", "u1", sha="del", title="已删真题"),
                            b"x", "application/pdf")
        store.add_use(conn, "u1", "del_s", "exam", now=NOW)
        exam_store.replace_items(conn, "u1", "del_s",
                                 [_item("di", 0, source="del_s", node_id="c1")], gen=1, now=NOW)
        store.soft_delete(conn, "u1", "del_s", NOW)
        conn.commit()

    sql_counts: dict[int, int] = {}
    source_sql_counts: dict[int, int] = {}
    inserted = 0
    for target_n in (1, 11, 101):
        with pool.connection() as conn:
            for k in range(inserted, target_n):
                sid = f"es_{k:03d}"
                created = NOW + timedelta(seconds=k)
                store.insert_source(
                    conn,
                    _src(sid, "u1", sha=f"sha-{k:03d}", title=f"真题卷 {k:03d}",
                         page_offset=k % 5, created_at=created, updated_at=created),
                    b"x", "application/pdf")
                store.add_use(conn, "u1", sid, "exam", now=created)
                exam_store.replace_items(
                    conn, "u1", sid,
                    [_item(f"ei_{k:03d}", 0, source=sid, page=10 + (k % 5),
                           stem=f"第 {k} 题", node_id="c1", cell="c1.interpret")],
                    gen=1, now=created)
            conn.commit()
        inserted = target_n

        with pool.connection() as raw_conn:
            conn = _CountingConn(raw_conn)
            out = page_exam(conn, snap, "u1", pid, now=NOW)
        sql_counts[target_n] = len(conn.queries)
        source_sql_counts[target_n] = sum(
            1 for q in conn.queries if "from source " in q.lower() and "source_item" not in q.lower()
        )
        expected_titles = [f"真题卷 {k:03d}" for k in range(target_n)]
        assert out.sources == expected_titles
        assert [it.item_id for it in out.items] == [f"ei_{k:03d}" for k in range(target_n)]
        assert [it.printed_page for it in out.items] == ["10"] * target_n
        assert "已删真题" not in out.sources and "别的用户真题" not in out.sources

    assert source_sql_counts == {1: 1, 11: 1, 101: 1}, (
        f"source lookup SQL scaled linearly: {source_sql_counts}, total SQL: {sql_counts}")
    assert sql_counts == {1: 7, 11: 7, 101: 7}, (
        f"page_exam total SQL grew with N: {sql_counts}")
