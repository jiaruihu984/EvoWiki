"""Small drivers over the wiki flows, for tests: one path edit, 「学完」 by position, a section
rewrite followed to its end, and whether K holds what the graph says."""

from collections.abc import Collection, Iterator
from datetime import datetime
from typing import Literal

from evowiki.contracts.bot_settings import BotSettings
from evowiki.nodes.ksync import KnownConcepts
from evowiki.nodes.model import NodeGraph
from evowiki.runtime.llm_calls import CountingGateway
from evowiki.wikiapp import page as page_flow
from evowiki.wikiapp.events import PathRecord
from evowiki.wikiapp.kchange import REWRITE_USAGE, _feedback_target
from evowiki.wikiapp.kwrite import Ids
from evowiki.wikiapp.organize import OrganizeItem, Writing
from evowiki.wikiapp.page_flows import PageDeps
from evowiki.wikiapp.page_runs import FeedbackArgs, PageJob, PageRuns
from evowiki.wikiapp.path_edits import PathEdit, PathSource, commit_paths
from evowiki.wikiapp.paths import path_out
from evowiki.wikiapp.repo import Repo, Snapshot, WikiConflict, WikiInvalid
from evowiki.wikiapp.wiki_schemas import PathPageDoneOut
from evowiki.wikiapp.write_queue import IdlePick, idle_candidates


def commit_path_edit(repo: Repo, user_id: str, path_id: str, edits: list[PathEdit], *,
                     now: datetime, new_id: Ids, source: PathSource) -> PathRecord:
    """`commit_paths` for the edits of one path. Every path edit goes through here or
    `commit_paths` — the user's (`edit_path`), the assistant's and the Bot's (`source`). An edit
    on a page the path does not show → WikiInvalid; unknown path or node → LookupError; a no-op
    commits nothing. Returns the record now stored."""
    snap = repo.load(user_id)
    after, _ = commit_paths(repo, snap, {path_id: edits}, now=now, new_id=new_id, source=source)
    return after[path_id]


def path_page_done(repo: Repo, user_id: str, path_id: str, index: int, *, now: datetime,
                   new_id: Ids) -> PathPageDoneOut:
    """「学完」 on page `index` (1-based) of a path: the wiki page's done mark (page.mark_done). No such path or page → LookupError; page not started → WikiConflict."""
    snap = repo.load(user_id)
    rec = snap.state.paths.get(path_id)
    if rec is None or not 1 <= index <= len(rec.page_ids):
        raise LookupError(f"没有这一页：{path_id} 第 {index} 页")
    page_id = rec.page_ids[index - 1]
    if page_id is None or page_id in snap.state.trashed_pages:
        raise WikiConflict("这一页还没开始" if page_id is None else "这一页在回收站里，要先重新写",
                           public_message="This page has not been started." if page_id is None else
                           "This page is in the trash. Restore or rewrite it before continuing.",
                           code="page_not_started" if page_id is None else "page_trashed")
    done = page_flow.mark_done(repo, user_id, page_id, now=now, new_id=new_id)
    after = repo.load(user_id)
    return PathPageDoneOut(path=path_out(after.state, after.k, path_id, now, user_id=user_id),
                           done=done)


def feedback_rewrite_stream(repo: Repo, gw: CountingGateway, user_id: str, page_id: str,
                            sid: str, kind: Literal["deeper", "other"], *, now: datetime,
                            new_id: Ids, writing: Writing | None,
                            runs: PageRuns, shown: str | None = None) -> Iterator[OrganizeItem]:
    """「再讲深一点」 / 「换个讲法」 as SSE items, written by the page writer (single writer): only
    this section is rewritten (scope), streamed as it is written. Validates eagerly (unknown page /
    section → LookupError, check or pinned section → WikiInvalid) before any item, then starts a
    `feedback` page run in `runs` (required: inline runs use the arguments given here, the service's DBOS
    runs their installed deps) and follows it. Every click is its own run (`attach=False`); leaving the stream does not
    cancel the write."""
    if kind not in REWRITE_USAGE:
        raise WikiInvalid(f"未知的反馈：{kind}")
    _feedback_target(repo.load(user_id), page_id, sid)
    deps = PageDeps(repo=repo, gateway=lambda _uid: gw, writing=writing, store=runs.store,
                    clock=lambda: now, new_id=new_id)
    run_id, _ = runs.start(
        PageJob(kind="feedback", user_id=user_id, page_id=page_id, now=now,
                feedback=FeedbackArgs(section_id=sid, kind=kind, shown=shown)), deps, attach=False)
    return runs.follow(run_id)


def in_step(graph: NodeGraph, k: KnownConcepts) -> bool:
    """Every node is a K concept and every verified prerequisite relation is a K prereq."""
    known = set(k.concept_ids())
    return all(r.id in known for r in graph.nodes) and all(
        r.src in k.prereqs(r.dst) for r in graph.prereq_edges() if r.verified)


def next_idle(snap: Snapshot, user_id: str, settings: BotSettings, *,
              parked: Collection[str] = (), exclude: Collection[str] = ()) -> IdlePick | None:
    """The page the idle Bot writes next, None when there is nothing to write or the learner turned
    「空闲时写页面」 off."""
    if snap.user_id != user_id:
        raise ValueError(f"snapshot of {snap.user_id}, not {user_id}")
    if not settings.kinds["idle_write"]:
        return None
    found = idle_candidates(snap.state, parked, exclude)
    return found[0] if found else None
