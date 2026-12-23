"""真题 on a page (plan decisions 10, 11, 13).

GET /wiki/pages/{id}/exam: the ok items attached to the page's target / concept nodes (materials
not deleted), in material order. An objective item whose key fits its options is `graded`: the
plugin draws it like the page's 小测 (A–D + 不知道), its key withheld until it is answered.
Everything else (open questions, objective ones without a usable key) shows its key on demand.

POST /wiki/exam/items/{id}/answer: a graded item answered on the page ([-1] = 不知道), graded on
the server: `quiz` evidence like a quiz answer (strength 1.0, 不知道 IDK_STRENGTH), evidence_ref
`exam:<item>:<YYYY-MM-DD>`, its note label the question, the pick and the key, so the answer
follow-ups (粗心答错 / 现在会了 / 还没掌握, wikiapp.followup) work on it as on an EvoUI quiz answer.

POST /wiki/exam/items/{id}/self: 「我答对了」 / 「没答对」 on a keyed item is a weak self-report in
K (kind self, strength 0.5, `+` / `~`, the same evidence_ref) when its cell is a K cell, else only
recorded ("score"). 「做完了」 records no evidence.

Either way the K change runs through the one K-change pass without a gateway (folds / section
marks of the item's page, other pages stale) and a `block_result` signal (outcome 1 / 0) goes on
the item's page. Changed questions add a revision suffix after the date so that previous
choices and evidence remain distinct. Every report is a `source_item_mark` row, key `exam:<item>:<date>` for a graded
answer or right / wrong (one a day, the unique key enforces it; an answer keeps its pick in
`choice`) and `exam:<item>:<date>:done`; the day is the user's local day (Bot time zone). Any
report marks the item done for the day. 0 LLM calls."""

import re
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import date, datetime

import psycopg
from psycopg_pool import ConnectionPool

from evowiki.goals.contracts import Observation
from evowiki.goals.diagnostic import IDK_STRENGTH
from evowiki.localday import local_date
from evowiki.sources import exam_store, store
from evowiki.sources.models import ExamItem, SourceRow
from evowiki.sources.printed import printed_page
from evowiki.store import bot as bot_store
from evowiki.store.locks import user_writer
from evowiki.wikiapp.block_results import _known
from evowiki.wikiapp.kchange import k_changed
from evowiki.wikiapp.kwrite import Ids, apply_in_memory, observation_events
from evowiki.wikiapp.repo import Commit, Repo, Snapshot, WikiConflict, WikiInvalid, load_in
from evowiki.wikiapp.signals import IDK_TEXT, signal_event
from evowiki.wikiapp.source_exam_flow import DETAIL_FAILED, imported_in_full
from evowiki.wikiapp.source_exam_flow import summary as exam_summary_counts
from evowiki.wikiapp.source_exam_flow import wanted as has_exam_use
from evowiki.wikiapp.wiki_schemas import (
    IDK,
    ExamItemOut,
    ExamSelfOut,
    ExamSummaryOut,
    PageExamOut,
)

SELF_STRENGTH = 0.5
SELF_QUOTE = {"right": "我答对了", "wrong": "没答对"}
SELF_ACTION = "exam_self"
UNATTACHED_SHOWN = 20
STEM_HEAD = 60
LABEL_MAX = 600
MSG_NO_PAGE = "找不到这一页"
MSG_NO_ITEM = "没有这道题"
MSG_NO_KEY = "这道题没有答案，只能标做完"
MSG_RACE = "这道题刚刚已经记过了"
MSG_NOT_GRADED = "这道题不能在页面上作答"
MSG_BAD_CHOICE = "选项不对"
MSG_ITEM_CHANGED = "这道题已更新，请刷新后再答"
MSG_NOT_ON_PAGE = "这道题不属于这一页"
_OBJECTIVE = ("single", "multi", "tf")
_TF = ("对", "错")


# ---- the questions ----

def _js_len(s: str) -> int:
    return len(s.encode("utf-16-le")) // 2


def _clip(s: str, n: int) -> str:
    """`s` cut to at most `n` UTF-16 units, with … when cut."""
    if _js_len(s) <= n:
        return s
    while s and _js_len(s) + 1 > n:
        s = s[:-1]
    return s + "…"


def _letters(answer: str | None, n_options: int) -> list[int] | None:
    if not answer:
        return None
    idx = [ord(ch) - ord("A") for ch in answer.strip().upper()]
    if not idx or any(not 0 <= i < n_options for i in idx) or len(set(idx)) != len(idx):
        return None
    return idx


def _key(it: ExamItem) -> list[int] | None:
    """The right option indices (sorted; tf 0 对 / 1 错) when the item is graded, else None."""
    if it.kind not in _OBJECTIVE or not it.has_key:
        return None
    if it.kind == "tf":
        a = (it.answer or "").strip()
        return [_TF.index(a)] if a in _TF else None
    idx = _letters(it.answer, len(it.options))
    if idx is None or (it.kind == "single" and len(idx) != 1):
        return None
    return sorted(idx)


def _option_text(i: int, option: str) -> str:
    """An option without its own printed label (「A. 1」 → 「1」, also A、 A： (A) （A） A)): the card
    draws the letters itself. Only the label of its own position is taken off; an option that
    would be left empty keeps its text."""
    letter = chr(ord("A") + i)
    m = re.match(rf"\s*(?:[(（]\s*{letter}\s*[)）]|{letter}\s*[.．、:：)）])\s*", option)
    rest = option[m.end():] if m else option
    return rest if rest.strip() else option


def _choices(it: ExamItem) -> list[str]:
    return list(_TF) if it.kind == "tf" else [_option_text(i, o) for i, o in enumerate(it.options)]


def _cite(src: SourceRow | None, it: ExamItem) -> str | None:
    if src is None:
        return None
    if it.page is None:
        return f"《{src.title}》"
    shown = printed_page(it.page, src.page_offset)
    return f"《{src.title}》p.{shown if shown is not None else it.page}"


def _answer_ref(it: ExamItem, day: date) -> str:
    return exam_store.mark_key(it.item_id, day, "right", it.grading_revision)


# ---- GET /wiki/pages/{id}/exam ----

def _section_for(sections, cell: str | None) -> str | None:
    """The page section a follow-up names: the one teaching the item's cell, else the last."""
    if not sections:
        return None
    return next((s.id for s in sections if cell is not None and cell in s.cells), sections[-1].id)


def _item_out(it: ExamItem, group: ExamItem | None, src: SourceRow | None, *, done: bool,
              picked: list[int] | None, ref: str | None, section_id: str | None,
              item_version: str | None = None) -> ExamItemOut:
    shown = (printed_page(it.page, src.page_offset)
             if it.page is not None and src is not None else None)
    key = _key(it)
    graded = key is not None
    answered = picked if graded else None
    reveal = not graded or answered is not None
    return ExamItemOut(
        item_id=it.item_id, number=it.number, context=group.stem if group is not None else None,
        stem=it.stem, options=_choices(it) if graded else [_option_text(i, o) for i, o in enumerate(it.options)],
        kind=it.kind, has_key=it.has_key, graded=graded,  # type: ignore[arg-type]
        answer=it.answer if it.has_key and reveal else None,
        explanation=it.explanation if reveal else None,
        source_title=src.title if src is not None else "",
        page=it.page, printed_page=str(shown) if shown is not None else None, done=done,
        answered=answered, correct=key if answered is not None else None,
        answer_ref=ref if answered is not None else None,
        section_id=section_id if graded else None,
        item_version=item_version)


def page_nodes(snap: Snapshot, page_id: str) -> list[str]:
    if page_id in snap.state.trashed_pages:
        raise LookupError(MSG_NO_PAGE)
    rec = snap.state.pages.get(page_id)
    if rec is None:
        raise LookupError(MSG_NO_PAGE)
    return list(dict.fromkeys((*rec.targets, *rec.concepts)))


@contextmanager
def _consistent_read(conn: psycopg.Connection) -> Iterator[None]:
    """Read items, groups, sources, and daily marks from one repeatable-read snapshot when the
    caller is not already inside a transaction."""
    info = getattr(conn, "info", None)
    if info is not None and info.transaction_status == psycopg.pq.TransactionStatus.IDLE:
        with conn.transaction():
            conn.execute("set transaction isolation level repeatable read read only")
            yield
    else:
        yield


def page_exam(conn: psycopg.Connection, snap: Snapshot, user_id: str, page_id: str, *,
              now: datetime) -> PageExamOut:
    """See the module doc. LookupError for an unknown page."""
    nodes = page_nodes(snap, page_id)
    rec = snap.state.pages[page_id]
    with _consistent_read(conn):
        versions: dict[str, str] = {}
        items = [it for it in exam_store.items_for_nodes(conn, user_id, nodes, versions=versions)
                 if it.kind != "group"]
        frequent = bool(exam_store.frequent_nodes(exam_store.exam_counts(conn, user_id)) & set(nodes))
        if not items:
            return PageExamOut(items=[], sources=[], frequent=frequent)
        parents = sorted({it.parent_id for it in items if it.parent_id})
        groups = {g.item_id: g for g in exam_store.items_by_id(conn, user_id, parents)}
        source_ids = list(dict.fromkeys(it.source_id for it in items))
        found_srcs = store.get_sources(conn, user_id, source_ids)
        srcs = {sid: found_srcs.get(sid) for sid in source_ids}
        ids = [it.item_id for it in items]
        day = local_day(conn, user_id, now)
        marks = exam_store.marks_on(conn, user_id, ids, day)
        picks = exam_store.choices_on(conn, user_id, ids, day)
    sections = rec.page.outline.sections if rec.page is not None else ()
    out = []
    for it in items:
        # an answer made K evidence when its cell was a K cell (block_results' rule)
        ref = _answer_ref(it, day) if it.cell is not None and _known(snap, it.cell) else None
        out.append(_item_out(it, groups.get(it.parent_id or ""), srcs[it.source_id],
                             done=bool(marks.get(it.item_id)), picked=picks.get(it.item_id),
                             ref=ref, section_id=_section_for(sections, it.cell),
                             item_version=versions.get(it.item_id)))
    return PageExamOut(items=out, sources=[s.title for s in srcs.values() if s is not None],
                       frequent=frequent)


# ---- POST /wiki/exam/items/{id}/answer and /self ----

def _item_with_version(pool: ConnectionPool, user_id: str, item_id: str) -> tuple[ExamItem, str]:
    with pool.connection() as conn:
        got = exam_store.get_item_with_version(conn, user_id, item_id)
    if got is None:
        raise LookupError(MSG_NO_ITEM)
    it, version = got
    if it.kind == "group" or it.status != "ok":
        raise LookupError(MSG_NO_ITEM)
    return it, version


def _verify_eligible(conn: psycopg.Connection, user_id: str, it: ExamItem,
                     expected_version: str) -> None:
    status = exam_store.verify_item_for_submit(
        conn, user_id, it.item_id, expected_source_id=it.source_id,
        expected_version=expected_version)
    if status == "gone":
        raise LookupError(MSG_NO_ITEM)
    if status == "changed":
        raise WikiConflict(MSG_ITEM_CHANGED, code="exam_item_changed")


def _record(repo: Repo, pool: ConnectionPool, user_id: str, it: ExamItem, result: str,
            day: date, obs: Observation | None, label: str, note: str, signal: str, *,
            now: datetime, new_id: Ids, expected_version: str,
            page_id: str | None = None, choice: list[int] | None = None) -> ExamSelfOut:
    """One graded report (right / wrong): its K evidence when the cell is a K cell, the K-change
    pass, the signal and the mark, in one commit."""
    snap = repo.load(user_id)
    resolved_page = _resolve_page(snap, it, page_id)
    with pool.connection() as conn, conn.transaction():
        _verify_eligible(conn, user_id, it, expected_version)
        have = exam_store.marks_on(conn, user_id, [it.item_id], day).get(it.item_id, set())
    if have & {"right", "wrong"}:                      # graded once a day per item
        return ExamSelfOut(status="duplicate")
    aspect = []
    wiki = []
    if obs is not None and _known(snap, obs.cell):
        aspect = observation_events([obs], ts=now, new_id=new_id, note_text=lambda _o: note,
                                    note_label=lambda _o: label[:LABEL_MAX])
        # the one K-change pass, without a gateway (0 LLM calls): folds / marks of the page
        kc = k_changed(snap, apply_in_memory(snap, aspect), resolved_page, None,
                       skip=None, now=now, new_id=new_id, action=SELF_ACTION)
        wiki += kc.wiki
    wiki.append(signal_event(snap.state, "block_result", now=now, new_id=new_id,
                             page_id=resolved_page, text=signal,
                             outcome=1.0 if result == "right" else 0.0))

    def write(conn: psycopg.Connection | None) -> None:
        if conn is None:                               # MemoryRepo
            with pool.connection() as mconn, mconn.transaction():
                _verify_eligible(mconn, user_id, it, expected_version)
                fresh = exam_store.add_mark(mconn, user_id, it.item_id, result, day=day, at=now,
                                            choice=choice)
        else:
            _verify_eligible(conn, user_id, it, expected_version)
            fresh = exam_store.add_mark(conn, user_id, it.item_id, result, day=day, at=now,
                                        choice=choice)
        if not fresh:
            raise WikiConflict(MSG_RACE, code="exam_duplicate")

    depends = frozenset({f"page:{page_id}"}) if page_id is not None else frozenset()
    repo.commit(snap, Commit(aspect=aspect, wiki=wiki, extra=[write], depends=depends))
    return ExamSelfOut(status="k" if aspect else "score")


def _head(it: ExamItem) -> str:
    return f"第 {it.number} 题" if it.number else "真题"


def answer_item(repo: Repo, pool: ConnectionPool, user_id: str, item_id: str, choice: list[int],
                *, now: datetime, new_id: Ids, page_id: str | None = None,
                item_version: str | None = None) -> ExamSelfOut:
    """See the module doc. LookupError: no such item; WikiInvalid: not a graded item, or a choice
    that does not fit it (single / tf one option, multi distinct options, or [-1])."""
    it, version = _item_with_version(pool, user_id, item_id)
    if item_version is not None and item_version != version:
        raise WikiConflict(MSG_ITEM_CHANGED, code="exam_item_changed")
    key = _key(it)
    if key is None:
        raise WikiInvalid(MSG_NOT_GRADED, public_message="This question cannot be answered on the page.",
                          code="question_not_graded")
    opts = _choices(it)
    idk = choice == [IDK]
    picked = sorted(set(choice))
    if not idk and (len(picked) != len(choice) or any(not 0 <= i < len(opts) for i in picked)
                    or (it.kind != "multi" and len(picked) != 1)):
        raise WikiInvalid(MSG_BAD_CHOICE, public_message="That choice does not fit this question.",
                          code="bad_choice")
    right = not idk and picked == key
    with pool.connection() as conn:
        day = local_day(conn, user_id, now)
    chosen = IDK_TEXT if idk else " / ".join(opts[i] for i in picked)
    keyed = " / ".join(opts[i] for i in key)
    obs = (Observation(cell=it.cell, polarity="+" if right else "-",
                       strength=IDK_STRENGTH if idk else 1.0, kind="quiz",
                       evidence_ref=_answer_ref(it, day))
           if it.cell is not None else None)
    label = f"题目：{it.stem}；选了「{chosen}」；正确答案「{keyed}」"
    signal = f"真题作答：{_head(it)}「{_clip(it.stem, 200)}」{'答对' if right else '答错'}"
    return _record(repo, pool, user_id, it, "right" if right else "wrong", day, obs, label,
                   chosen, signal, now=now, new_id=new_id, expected_version=version,
                   page_id=page_id, choice=[IDK] if idk else picked)


def self_report(repo: Repo, pool: ConnectionPool, user_id: str, item_id: str, result: str, *,
                now: datetime, new_id: Ids, page_id: str | None = None,
                item_version: str | None = None) -> ExamSelfOut:
    """See the module doc. LookupError: no such item of this user (or its material is deleted);
    WikiInvalid: right / wrong on an item without a key."""
    it, version = _item_with_version(pool, user_id, item_id)
    if item_version is not None and item_version != version:
        raise WikiConflict(MSG_ITEM_CHANGED, code="exam_item_changed")
    if _key(it) is not None:
        raise WikiInvalid("auto-graded question", code="auto_graded_question",
                          public_message="This question is auto-graded. Submit an answer instead.")
    if result == "done" and it.has_key:
        raise WikiInvalid("answer key available", code="question_has_key",
                          public_message="This question has an answer key. Report right or wrong.")
    if result != "done" and not it.has_key:
        raise WikiInvalid(MSG_NO_KEY, public_message="This question has no answer key. You can only mark it complete.", code="question_has_no_key")
    with pool.connection() as conn:
        day = local_day(conn, user_id, now)
    if result == "done":
        if page_id is not None:
            _resolve_page(repo.load(user_id), it, page_id)
            if getattr(repo, "pool", None) is pool:
                with user_writer(pool, user_id) as tx:
                    _verify_page_attribution(load_in(tx.conn, user_id), it, page_id)
                    _verify_eligible(tx.conn, user_id, it, version)
                    fresh = exam_store.add_mark(tx.conn, user_id, item_id, result, day=day, at=now)
                return ExamSelfOut(status="done" if fresh else "duplicate")
            _verify_page_attribution(repo.load(user_id), it, page_id)
        with pool.connection() as conn, conn.transaction():
            _verify_eligible(conn, user_id, it, version)
            fresh = exam_store.add_mark(conn, user_id, item_id, result, day=day, at=now)
        return ExamSelfOut(status="done" if fresh else "duplicate")
    obs = (Observation(cell=it.cell, polarity="+" if result == "right" else "-",
                       strength=SELF_STRENGTH, kind="self",
                       evidence_ref=_answer_ref(it, day), quote=SELF_QUOTE[result])
           if it.cell is not None else None)
    label = f"真题：{it.stem}；自评「{SELF_QUOTE[result]}」；答案「{it.answer or ''}」"
    signal = f"真题自评：{_head(it)}「{_clip(it.stem, 200)}」{SELF_QUOTE[result]}"
    return _record(repo, pool, user_id, it, result, day, obs, label, SELF_QUOTE[result], signal,
                   now=now, new_id=new_id, expected_version=version, page_id=page_id)


def local_day(conn: psycopg.Connection, user_id: str, now: datetime) -> date:
    """The user's local day (the Bot settings' time zone, default Asia/Shanghai)."""
    return local_date(now, bot_store.get_settings(conn, user_id).timezone)


def _verify_page_attribution(snap: Snapshot, it: ExamItem, page_id: str) -> str:
    """Verify `page_id` exists, is not trashed, and displays `it`."""
    nodes = page_nodes(snap, page_id)              # LookupError if missing or trashed
    if it.attach != "attached" or it.node_id is None or it.node_id not in nodes:
        raise WikiInvalid(MSG_NOT_ON_PAGE, code="item_not_on_page")
    return page_id


def _resolve_page(snap: Snapshot, it: ExamItem, page_id: str | None) -> str | None:
    """Resolve and verify page attribution for an exam submission.
    - When the client supplies `page_id`, verify the page exists, is not trashed, and displays `it`.
    - When a legacy client omits `page_id`, attribute to the unique live page displaying `it`; if
      multiple pages display `it` (ambiguous), omit page attribution (None) rather than guessing."""
    if page_id is not None:
        return _verify_page_attribution(snap, it, page_id)
    return _item_page(snap, it.node_id)


def _item_page(snap: Snapshot, node_id: str | None) -> str | None:
    """The unique live page displaying `node_id`; None when zero or multiple pages match."""
    if node_id is None:
        return None
    candidates = [r.page_id for r in snap.state.pages.values()
                  if r.page_id not in snap.state.trashed_pages
                  and (node_id in r.targets or node_id in r.concepts)]
    return candidates[0] if len(candidates) == 1 else None


# ---- the material's exam summary (SourceDetail.exam) ----

def _unattached_line(it: ExamItem) -> str:
    stem = " ".join(it.stem.split())
    head = stem[:STEM_HEAD] + ("…" if len(stem) > STEM_HEAD else "")
    line = f"第 {it.number} 题：{head}" if it.number else head
    return f"{line}（{it.attach_note}）" if it.attach_note else line


def _no_record_state(row: SourceRow) -> tuple[str, str | None] | None:
    """The card's state before the exam workflow wrote a record: extracting only while the
    import is still running or once it ended done in full (the workflow is about to start);
    failed when the import failed (its on_ready never runs); else None (no exam line: the
    import ended in a mode that extracts nothing). Never 「正在找题」 for a run that cannot come."""
    progress = row.progress if isinstance(row.progress, dict) else {}
    if row.status == "failed" or progress.get("end") == "error":
        return "failed", DETAIL_FAILED
    if "end" not in progress or imported_in_full(progress):
        return "extracting", None
    return None


def exam_summary(conn: psycopg.Connection, user_id: str, source_id: str) -> ExamSummaryOut | None:
    """None when the material has no exam use. The state and detail come from
    `progress["exam"]` (no record yet: `_no_record_state`), the counts from the stored items."""
    row = store.get_source(conn, user_id, source_id)
    if row is None or not has_exam_use(store.uses_of(conn, user_id, source_id)):
        return None
    rec = row.progress.get("exam") if isinstance(row.progress, dict) else None
    rec = rec if isinstance(rec, dict) else {}
    if rec.get("state") in ("extracting", "done", "failed"):
        state, detail = rec["state"], rec.get("detail")
    else:
        got = _no_record_state(row)
        if got is None:
            return None
        state, detail = got
    items = exam_store.items_of_source(conn, user_id, source_id)
    counts = exam_summary_counts(items)
    lost = [it for it in items if it.kind != "group" and it.status == "ok"
            and it.attach == "unattached"]
    return ExamSummaryOut(
        state=state, items=counts["items"], attached=counts["attached"],
        unattached=counts["unattached"], pending=counts["pending"],
        unreadable=counts["unreadable"], incomplete=counts["incomplete"],
        unattached_items=[_unattached_line(it) for it in lost[:UNATTACHED_SHOWN]],
        detail=detail if isinstance(detail, str) and detail != DETAIL_FAILED else None)
