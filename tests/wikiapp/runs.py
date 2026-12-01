"""Inline page runs for tests that call `organize_stream` / `feedback_rewrite_stream` several times
on one repo: the run store is per repo (as the service's Postgres store is shared), so run ids
(`page:<user>:<page>:<n>`) never repeat on the same repo."""

from weakref import WeakKeyDictionary

from evowiki.wikiapp.page_run_store import MemoryPageRunStore, PgPageRunStore
from evowiki.wikiapp.page_runs import InlinePageRuns
from evowiki.wikiapp.repo import PgRepo

_STORES: "WeakKeyDictionary[object, MemoryPageRunStore]" = WeakKeyDictionary()


def runs_for(repo, **kw) -> InlinePageRuns:
    backing = getattr(repo, "inner", repo)  # replay tests wrap the repo to record snapshots
    if isinstance(backing, PgRepo):
        return InlinePageRuns(store=PgPageRunStore(backing.pool), **kw)
    return InlinePageRuns(store=_STORES.setdefault(repo, MemoryPageRunStore()), **kw)
