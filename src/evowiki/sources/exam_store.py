"""Exam item store (migration 0071, on source_item). Plain functions over a connection; every
query carries user_id and reads skip deleted sources."""

import hashlib
import json
from collections.abc import Mapping, Sequence
from datetime import date, datetime
from typing import Literal

import psycopg
from psycopg.types.json import Jsonb

from evowiki.sources.models import ExamItem
from evowiki.sources.store import _require_owner
from evowiki.store.db import fetch_all, fetch_one

EXAM_FREQUENT = 3

_COLS = ("i.item_id, i.source_id, i.section_id, i.page, i.ord, i.number, i.parent_id, i.kind, "
         "i.stem, i.options, i.answer, i.explanation, i.has_key, i.status, i.problem, i.node_id, "
         "i.cell, i.attach, i.attach_note, i.locator, i.grading_revision")
_FROM = ("from source_item i join source s on s.source_id = i.source_id "
         "where i.user_id = %s and s.user_id = %s and s.deleted_at is null")
# practice reads (the 真题练习 block, self-reports, 常考 / review / Bot facts): the source must
# still have an exam use, so undoing 「这是往年题」 takes the questions off the pages
_PRACTICE = (_FROM + " and exists (select 1 from source_use u where u.source_id = i.source_id "
             "and u.user_id = i.user_id and u.use = 'exam')")


def _item(r: dict) -> ExamItem:
    return ExamItem(**{**{k: r[k] for k in ExamItem.__dataclass_fields__},
                       "options": tuple(r["options"])})


def item_version_of(it: ExamItem, gen: int) -> str:
    """Stable version token for an exam item: changes whenever its extraction generation or
    graded/displayed content, key, or knowledge attachment changes."""
    payload = json.dumps(
        [gen, it.source_id, it.kind, it.stem, list(it.options), it.answer, it.explanation,
         it.has_key, it.status, it.node_id, it.cell, it.attach]
        + ([it.grading_revision] if it.grading_revision else []),
        ensure_ascii=False, separators=(",", ":"),
    ).encode()
    return f"v{gen}:" + hashlib.sha256(payload).hexdigest()[:16]


def _grading_content(item: ExamItem, group_stems: Mapping[str, str]) -> tuple:
    return (item.kind, item.stem, item.options, item.answer, item.has_key,
            group_stems.get(item.parent_id or ""))


def replace_items(conn: psycopg.Connection, user_id: str, source_id: str,
                  items: Sequence[ExamItem], *, gen: int, now: datetime) -> None:
    """Drop the source's old items and insert `items`. Groups are inserted first, so a
    sub-question's parent row exists whatever the item order (the parent FK is not deferrable)."""
    _require_owner(conn, user_id, source_id)
    # Serialize with concurrent exam submissions locking the live source row FOR SHARE.
    if fetch_one(conn, "select 1 from source where source_id = %s and user_id = %s "
                       "and deleted_at is null for no key update", (source_id, user_id)) is None:
        raise LookupError(f"source {source_id} not found for user {user_id}")
    previous = {it.item_id: it for it in items_of_source(conn, user_id, source_id)}
    old_groups = {it.item_id: it.stem for it in previous.values() if it.kind == "group"}
    groups = {it.item_id: it.stem for it in items if it.kind == "group"}
    # An item may disappear for a run and later be extracted again under its old ID.
    prior_marks = {r["item_id"]: r["rev"] for r in fetch_all(
        conn, "select item_id, max(grading_revision) as rev from source_item_mark "
              "where user_id = %s and item_id = any(%s) group by item_id",
        (user_id, [it.item_id for it in items if it.item_id not in previous]))}
    conn.execute("delete from source_item where source_id = %s and user_id = %s",
                 (source_id, user_id))
    ordered = [it for it in items if it.kind == "group"] + [it for it in items if it.kind != "group"]
    for it in ordered:
        if it.source_id != source_id:
            raise ValueError(f"item {it.item_id} belongs to source {it.source_id}")
        old = previous.get(it.item_id)
        revision = prior_marks.get(it.item_id, -1) + 1
        if old is not None:
            revision = old.grading_revision + int(_grading_content(old, old_groups) != _grading_content(it, groups))
        conn.execute(
            "insert into source_item (item_id, user_id, source_id, section_id, page, kind, stem, "
            "options, answer, explanation, node_id, cell, has_key, ord, number, parent_id, status, "
            "problem, attach, attach_note, gen, created_at, locator, grading_revision) values "
            "(%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, "
            "%s, %s)",
            (it.item_id, user_id, source_id, it.section_id, it.page, it.kind, it.stem,
             Jsonb(list(it.options)), it.answer, it.explanation, it.node_id, it.cell, it.has_key,
             it.ord, it.number, it.parent_id, it.status, it.problem, it.attach, it.attach_note,
             gen, now, None if it.locator is None else Jsonb(it.locator), revision))


def items_of_source(conn: psycopg.Connection, user_id: str, source_id: str) -> list[ExamItem]:
    return [_item(r) for r in fetch_all(
        conn, f"select {_COLS} {_FROM} and i.source_id = %s order by i.ord",
        (user_id, user_id, source_id))]


def items_for_nodes(conn: psycopg.Connection, user_id: str,
                    node_ids: Sequence[str], *,
                    versions: dict[str, str] | None = None) -> list[ExamItem]:
    if not node_ids:
        return []
    rows = fetch_all(
        conn, f"select {_COLS}, i.gen {_PRACTICE} and i.node_id = any(%s) and i.status = 'ok' "
              "and i.attach = 'attached' order by s.created_at, i.source_id, i.ord",
        (user_id, user_id, list(node_ids)))
    out: list[ExamItem] = []
    for r in rows:
        it = _item(r)
        if versions is not None:
            versions[it.item_id] = item_version_of(it, r["gen"])
        out.append(it)
    return out


def items_by_id(conn: psycopg.Connection, user_id: str,
                item_ids: Sequence[str]) -> list[ExamItem]:
    """Practice read: only items of sources that still have an exam use."""
    if not item_ids:
        return []
    return [_item(r) for r in fetch_all(
        conn, f"select {_COLS} {_PRACTICE} and i.item_id = any(%s) order by i.source_id, i.ord",
        (user_id, user_id, list(item_ids)))]


def get_item_with_version(conn: psycopg.Connection, user_id: str,
                          item_id: str) -> tuple[ExamItem, str] | None:
    """Practice read of one item together with its version token."""
    r = fetch_one(
        conn, f"select {_COLS}, i.gen {_PRACTICE} and i.item_id = %s",
        (user_id, user_id, item_id))
    if r is None:
        return None
    it = _item(r)
    return it, item_version_of(it, r["gen"])


def verify_item_for_submit(conn: psycopg.Connection, user_id: str, item_id: str, *,
                           expected_source_id: str,
                           expected_version: str) -> Literal["ok", "gone", "changed"]:
    """Re-verify inside the commit transaction that the source is still live, still has an exam
    use, and the item still exists with `expected_version`. Locks the source, exam use, and item
    rows FOR SHARE so concurrent soft_delete, delete_use, and replace_items serialize cleanly."""
    if fetch_one(
        conn,
        "select 1 from source where source_id = %s and user_id = %s "
        "and deleted_at is null for share",
        (expected_source_id, user_id),
    ) is None:
        return "gone"
    if not fetch_all(
        conn,
        "select use_id from source_use where source_id = %s and user_id = %s "
        "and use = 'exam' for share",
        (expected_source_id, user_id),
    ):
        return "gone"
    r = fetch_one(
        conn,
        f"select {_COLS}, i.gen from source_item i "
        "where i.item_id = %s and i.user_id = %s and i.source_id = %s for share",
        (item_id, user_id, expected_source_id),
    )
    if r is None:
        return "gone"
    it = _item(r)
    if it.kind == "group" or it.status != "ok":
        return "gone"
    if item_version_of(it, r["gen"]) != expected_version:
        return "changed"
    return "ok"


def exam_counts(conn: psycopg.Connection, user_id: str) -> dict[str, int]:
    """node_id -> number of attached, ok, non-group items of sources with an exam use."""
    return {r["node_id"]: r["n"] for r in fetch_all(
        conn, "select i.node_id, count(*)::int as n " + _PRACTICE +
              " and i.node_id is not null and i.status = 'ok' and i.attach = 'attached' "
              "and i.kind <> 'group' group by i.node_id", (user_id, user_id))}


def exam_gen(conn: psycopg.Connection, user_id: str, source_id: str) -> int | None:
    """Import generation of the latest extraction; None when the source has no items."""
    r = fetch_one(conn, "select max(i.gen) as g " + _FROM + " and i.source_id = %s",
                  (user_id, user_id, source_id))
    return None if r is None else r["g"]


def frequent_nodes(counts: Mapping[str, int]) -> frozenset[str]:
    return frozenset(n for n, c in counts.items() if c >= EXAM_FREQUENT)


# ---- self-reports on exam items (source_item_mark, migration 0071) ----

def mark_key(item_id: str, day: date, result: str, revision: int = 0) -> str:
    """right / wrong share one key a day (one graded report per item per day); done has its own."""
    base = f"exam:{item_id}:{day.isoformat()}"
    if revision:
        base += f":r{revision}"
    return f"{base}:done" if result == "done" else base


def add_mark(conn: psycopg.Connection, user_id: str, item_id: str, result: str, *,
             day: date, at: datetime, choice: Sequence[int] | None = None) -> bool:
    """Records one report (`choice`: the options picked on the page, -1 = 不知道); False when the
    same key is there already (a resend)."""
    row = fetch_one(conn, "select source_id, grading_revision from source_item "
                          "where user_id = %s and item_id = %s for share", (user_id, item_id))
    if row is None:
        return False
    revision = row["grading_revision"]
    cur = conn.execute(
        "insert into source_item_mark (user_id, item_id, source_id, grading_revision, mark_key, result, day, at, choice) "
        "values (%s, %s, %s, %s, %s, %s, %s, %s, %s) on conflict do nothing",
        (user_id, item_id, row["source_id"], revision, mark_key(item_id, day, result, revision), result, day, at,
         list(choice) if choice is not None else None))
    return cur.rowcount == 1


_CURRENT_MARKS = (
    "from source_item_mark m join source_item i using (user_id, source_id, item_id, grading_revision) "
    "where user_id = %s and day = %s and item_id = any(%s) "
)


def choices_on(conn: psycopg.Connection, user_id: str, item_ids: Sequence[str],
               day: date) -> dict[str, list[int]]:
    """item_id -> the options picked on `day` (items answered on the page only)."""
    if not item_ids:
        return {}
    return {r["item_id"]: list(r["choice"]) for r in fetch_all(
        conn, "select item_id, choice " + _CURRENT_MARKS + "and choice is not null",
        (user_id, day, list(item_ids)))}


def marks_on(conn: psycopg.Connection, user_id: str, item_ids: Sequence[str],
             day: date) -> dict[str, set[str]]:
    """item_id -> the results reported for it on `day`."""
    if not item_ids:
        return {}
    out: dict[str, set[str]] = {}
    for r in fetch_all(conn, "select item_id, result " + _CURRENT_MARKS,
                       (user_id, day, list(item_ids))):
        out.setdefault(r["item_id"], set()).add(r["result"])
    return out
