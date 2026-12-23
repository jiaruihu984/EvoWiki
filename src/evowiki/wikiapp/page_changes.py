"""Read-only vault note changes, bounded by the same per-user sequence as wiki replay."""

import psycopg

from evowiki.store.db import fetch_all, fetch_one
from evowiki.store.wiki import last_wiki_seq
from evowiki.wikiapp.wiki_schemas import PageChangesOut

PAGE_LIMIT = 500
# UsageAdded already replays on older stores. These two actions carry the source ID in text.
SOURCE_RENAMED = "重命名资料"
SOURCE_DELETED = "删除资料"
# Page snapshots cover body, title and folder, including feedback, hand edits and their undos.
# Trash/restore names several pages. A graph save can change the parent used in clashing filenames.
NOTE_EVENTS = {"page_saved", "feedback_applied", "hand_edited", "pages_trashed", "graph_saved"}
# Only explicitly known non-note events are ignored. New event kinds may carry page IDs.
NON_NOTE_EVENTS = {
    "wiki_started", "language_set", "concepts_named", "draft_created", "draft_closed",
    "probe_answered", "rough_marked", "page_fit_saved", "goal_map_saved", "reading_saved",
    "hand_edit_undone", "feedback_undone", "page_opened", "guideline_added",
    "guideline_removed", "guideline_proposed", "guideline_proposal_closed",
    "guideline_proposal_rejected", "path_saved", "review_settings_set", "refine_settings_set",
    "teaching_spec_saved", "rule_decided", "pages_stale_set", "page_rewrite_failed",
    "page_marked_stale", "page_marks_cleared", "section_logs_saved", "signal_recorded",
    "review_first_answered", "review_card_hidden", "review_card_restored", "review_postponed",
    "followup_scheduled", "followup_resolved", "domains_grouped", "groups_named",
    "series_updated", "goal_settings_set", "source_matched",
}


def _parents(graph: dict) -> dict[str, str]:
    """First named part_of parent, in the graph's stored canonical order (views.parent_name)."""
    names = {n["id"]: n["name"].strip() for n in graph.get("nodes", ())}
    parents = {}
    for r in graph.get("relations", ()):
        if r["kind"] == "part_of" and names.get(r["dst"]):
            parents.setdefault(r["src"], names[r["dst"]])
    return parents


def _named_pages(payload: object):
    if isinstance(payload, dict):
        for key, value in payload.items():
            if key == "page_id" and isinstance(value, str):
                yield value
            elif key == "page_ids" and isinstance(value, list):
                yield from (pid for pid in value if isinstance(pid, str))
            else:
                yield from _named_pages(value)
    elif isinstance(payload, list):
        for value in payload:
            yield from _named_pages(value)


def page_changes(conn: psycopg.Connection, uid: str, since: int) -> PageChangesOut:
    seq = last_wiki_seq(conn, uid)
    start = since if since <= seq else 0
    if start == seq:
        return PageChangesOut(seq=seq, pages=[], truncated=since > seq)
    pages: set[str] = set()
    source_ids: set[str] = set()
    parents: dict[str, str] | None = None
    moved_nodes: set[str] = set()
    # From zero, every extant page is already covered by its creation event.
    ignored = NON_NOTE_EVENTS if start else NON_NOTE_EVENTS | {"graph_saved"}
    # Do not fetch historic page bodies. Stream the projections so even a long offline interval
    # needs at most one extra distinct ID to decide that the vault must do a full pass.
    with conn.cursor(name="note_changes") as cur:
        cur.execute("""
            select type, case type
                when 'usage_added' then payload #> '{record,text}'
                when 'page_saved' then payload #> '{record,page_id}'
                when 'pages_trashed' then payload->'page_ids'
                when 'feedback_applied' then payload->'page_id'
                when 'hand_edited' then payload->'page_id'
                when 'graph_saved' then payload->'graph'
                else payload end as ids
            from wiki_event where user_id = %s and seq > %s and seq <= %s
              and (type <> 'usage_added' or payload #>> '{record,action}' = any(%s))
              and not (type = any(%s)) order by seq
            """, (uid, start, seq, [SOURCE_RENAMED, SOURCE_DELETED], list(ignored)))
        for row in cur:
            typ, ids = row["type"], row["ids"]
            if typ == "usage_added":
                source_ids.add(ids)
            elif typ == "graph_saved":
                if parents is None:
                    prev = fetch_one(conn, "select payload->'graph' as graph from wiki_event "
                                     "where user_id = %s and type = 'graph_saved' and seq <= %s "
                                     "order by seq desc limit 1", (uid, start))
                    parents = _parents(prev["graph"]) if prev else {}
                after = _parents(ids)
                moved_nodes.update(n for n in parents.keys() | after.keys()
                                   if parents.get(n) != after.get(n))
                parents = after
            elif typ not in NOTE_EVENTS:
                pages.update(_named_pages(ids))
            elif typ == "pages_trashed":
                pages.update(ids)
            else:
                pages.add(ids)
            if len(pages) > PAGE_LIMIT:
                break

    if source_ids and len(pages) <= PAGE_LIMIT:
        rows = fetch_all(conn, """
            select pid from (
                select distinct on (payload #>> '{record,page_id}')
                    payload #>> '{record,page_id}' as pid, payload #> '{record,sources}' as sources
                from wiki_event where user_id = %s and type = 'page_saved' and seq <= %s
                order by pid, seq desc
            ) p where exists (select from jsonb_array_elements(sources) s
                              where s->>'source_id' = any(%s)) limit %s
            """, (uid, seq, list(source_ids), PAGE_LIMIT + 1))
        pages.update(row["pid"] for row in rows)
    if moved_nodes and len(pages) <= PAGE_LIMIT:
        rows = fetch_all(conn, """
            select pid from (
                select distinct on (payload #>> '{record,page_id}')
                    payload #>> '{record,page_id}' as pid,
                    coalesce(payload #>> '{record,targets,0}',
                             payload #>> '{record,concepts,0}') as node
                from wiki_event where user_id = %s and type = 'page_saved' and seq <= %s
                order by pid, seq desc
            ) p where node = any(%s) limit %s
            """, (uid, seq, list(moved_nodes), PAGE_LIMIT + 1))
        pages.update(row["pid"] for row in rows)
    return PageChangesOut(seq=seq, pages=sorted(pages)[:PAGE_LIMIT],
                          truncated=since > seq or len(pages) > PAGE_LIMIT)
