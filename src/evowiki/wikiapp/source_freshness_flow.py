"""Publish page freshness after a material's parsed text changes."""

import logging
from collections.abc import Callable, Collection
from datetime import datetime

from psycopg_pool import ConnectionPool

from evowiki.sources import store
from evowiki.store import pinned
from evowiki.wikiapp.events import PageSaved, WikiEvent
from evowiki.wikiapp.repo import Commit, Repo
from evowiki.wikiapp.source_freshness import mark_changed

log = logging.getLogger(__name__)


def check_freshness(repo: Repo, pool: ConnectionPool, uid: str, sid: str,
                    changed: Collection[str] | None, *, now: datetime,
                    new_id: Callable[[str], str]) -> None:
    """Append only changed records. A failed notification leaves the material available."""
    try:
        # PgRepo.load takes the user's writer lock in this transaction, so a new page
        # cannot slip between scanning the pages and publishing the marks.
        with pinned.wiki_transaction(pool) as conn:
            snap = repo.load(uid)
            pages = [r for r in snap.state.pages.values()
                     if any(s.source_id == sid and s.fingerprints for s in r.sources)]
            if not pages:
                return
            material = store.get_source(conn, uid, sid)
            if material is None or material.deleted_at is not None:
                return
            sections = store.sections(conn, uid, sid)
            events = []
            for rec in pages:
                updated = mark_changed(rec, sid, sections, changed, title=material.title)
                if updated is not rec:
                    events.append(WikiEvent(event_id=new_id("wev"), ts=now,
                                            body=PageSaved(record=updated, action="source_changed")))
            if events:
                repo.commit(snap, Commit(wiki=events))
    except Exception:
        log.exception("source %s/%s: checking page freshness failed", uid, sid)
