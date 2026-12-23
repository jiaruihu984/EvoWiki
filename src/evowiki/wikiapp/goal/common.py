"""Shared goal state, draft construction and wiki evidence."""

import logging
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from evowiki.belief.aspects import AspectK, AspectKView
from evowiki.goals.contracts import Band, cell_id
from evowiki.goals.intake import (
    IntakeRelation,
    IntakeResult,
    NodeSectionLink,
    SourceToc,
    TopicRef,
)
from evowiki.goals.observe import ASPECT_LABEL, BAND_LABEL
from evowiki.goals.probe import NodeLevel, ProbeQuestion
from evowiki.goals.regions import GoalMap, MapNode
from evowiki.plain_text import norm_name
from evowiki.runtime.llm_calls import CountingGateway
from evowiki.wikiapp.events import (
    ConceptName,
    ConceptsNamed,
    Draft,
    MergedFrom,
    PageRecord,
    PageSaved,
    WikiEvent,
)
from evowiki.wikiapp.kwrite import Ids, apply_in_memory, define_events, observation_events
from evowiki.wikiapp.llm import require
from evowiki.wikiapp.page_folder import page_folder
from evowiki.wikiapp.repo import Commit, Repo, Snapshot
from evowiki.wikiapp.state import WikiState, apply_event

from .planner_agent import PlannerLLM

log = logging.getLogger(__package__)
TO_LEARN = frozenset({Band.GAP, Band.SHAKY, Band.NONE})


@dataclass(frozen=True)
class DraftResult:
    """Exactly one outcome: `open` (the draft waits for answers to its last round), `page_id`
    (a page was created), `path_id` (a learning path was planned) or `map_id` (the goal map is
    ready to enter). `draft` carries the intake result (title, concepts, notes) and the rounds;
    it is stored only when it was ever open. `answered`: the round just answered, each question
    with the choice (right / wrong in the UI)."""

    draft: Draft | None
    page_id: str | None
    calls: int
    path_id: str | None = None
    map_id: str | None = None
    open: bool = False
    answered: tuple[tuple[ProbeQuestion, int], ...] = ()
    links: tuple[NodeSectionLink, ...] = ()     # the material sections each node comes from
    source_note: str | None = None    # a material's import did not start (goal_sources.py)
    reading_id: str | None = None     # a 读懂 goal's reading (wikiapp/reading.py)


def _wev(new_id: Ids, now: datetime, body) -> WikiEvent:
    return WikiEvent(event_id=new_id("wev"), ts=now, body=body)


def new_page(state: WikiState, draft_like: Draft, *, now: datetime, new_id: Ids) -> PageRecord:
    """The page record for a goal. `state` must already know the concept names."""
    return _new_page(state, title=draft_like.title, goal=draft_like.goal,
                     concepts=tuple(c.id for c in draft_like.concepts),
                     targets=draft_like.targets, now=now, new_id=new_id)


def _new_page(state: WikiState, *, title: str, goal: str, concepts: tuple[str, ...],
              targets: tuple[str, ...], now: datetime, new_id: Ids) -> PageRecord:
    rec = PageRecord(page_id=new_id("pg"), title=title, goal=goal,
                     concepts=concepts, targets=targets, created_at=now)
    return rec.model_copy(update={"folder": page_folder(state, rec)})   # it never moves


def page_events_for(state: WikiState, k: AspectK, *, title: str, goal: str,
                    concepts: tuple[str, ...], targets: tuple[str, ...], now: datetime,
                    new_id: Ids, user_id: str = "",
                    merged_from: tuple[MergedFrom, ...] = (),
                    reading: tuple[str, str] | None = None,
                    folder: str | None = None) -> tuple[PageRecord, list[WikiEvent]]:
    """A new page record (PageSaved created). Shared by path pages, the assistant's pages and reading
    pages; `merged_from`: the pages a merged page is written from (`page_merge`); `reading`
    (reading id, unit id): a reading page (`kind="reading"`: the writer knows it by its kind)."""
    rec = _new_page(state, title=title, goal=goal, concepts=concepts, targets=targets, now=now,
                    new_id=new_id)
    if folder is not None:
        rec = rec.model_copy(update={"folder": folder})
    if merged_from:
        rec = rec.model_copy(update={"merged_from": merged_from})
    if reading is not None:
        rec = rec.model_copy(update={"kind": "reading", "reading_id": reading[0],
                                     "unit_id": reading[1]})
    return rec, [_wev(new_id, now, PageSaved(record=rec, action="created"))]


# --- one request's work ----------------------------------------------------------------------

class _Work:
    """The events one request will commit, with the wiki state and K they lead to (the snapshot
    stays untouched until the commit)."""

    def __init__(self, snap: Snapshot, gw: CountingGateway | None, user_id: str, *,
                 now: datetime, new_id: Ids) -> None:
        self.snap, self.gw, self.user_id, self.now, self.new_id = snap, gw, user_id, now, new_id
        self.calls0 = gw.calls if gw is not None else 0
        self.state = snap.state
        self.k = snap.k
        self.aspect: list = []
        self.wiki: list[WikiEvent] = []

    def llm(self, source: str = "", *, goal: str = "", sources: Sequence[SourceToc] = ()
            ) -> PlannerLLM:
        """`source`: which entrance asks (a one-level split's `params["source"]`); `sources`: the
        materials the planner may read (the goal's own)."""
        return PlannerLLM(require(self.gw, self.user_id), self.snap, self.user_id, now=self.now,
                          goal=goal, sources=sources, params={"source": source} if source else None)

    def add_aspect(self, events: Sequence) -> None:
        self.aspect += events
        self.k = apply_in_memory(self.snap, self.aspect)

    def add(self, body) -> None:
        self.add_events([_wev(self.new_id, self.now, body)])

    def add_events(self, evs: Sequence[WikiEvent]) -> None:
        for ev in evs:
            self.wiki.append(ev)
            self.state = apply_event(self.state, ev)

    def kview(self) -> AspectKView:
        return AspectKView(self.k, self.now)

    @property
    def calls(self) -> int:
        return self.gw.calls - self.calls0 if self.gw is not None else 0

    def commit(self, repo: Repo, extra: Sequence[Callable[[Any], None]] = ()) -> None:
        repo.commit(self.snap, Commit(aspect=self.aspect, wiki=self.wiki, extra=list(extra)))


def _intake_events(w: _Work, res: IntakeResult) -> None:
    """Concept definitions (regions too) and self-report observations into K, and the names
    (with each node's `atomic`: the decomposition's call, else the one already recorded)."""
    w.add_aspect([*define_events(res.concepts, ts=w.now, new_id=w.new_id),
                  *observation_events(res.observations, ts=w.now, new_id=w.new_id)])
    w.add(ConceptsNamed(names=tuple(ConceptName(
        concept_id=c.id, name=c.name, subitems=c.subitems,
        atomic=c.atomic if c.atomic is not None else _atomic(w.state, c.id))
        for c in res.concepts)))


def _atomic(state: WikiState, cid: str) -> bool | None:
    """What the graph already says (a decomposition that did not judge a node keeps it)."""
    named = state.names.get(cid)
    return named.atomic if named is not None else None


def _described(res: IntakeResult) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """The concepts the description spoke to, and per concept what it said: "+" when every
    observation on it is positive, "-" when every one is negative, else "~"."""
    pols: dict[str, set[str]] = {}
    for o in res.observations:
        pols.setdefault(o.cell.rpartition(".")[0], set()).add(o.polarity)
    return tuple(pols), tuple(next(iter(p)) if len(p) == 1 else "~" for p in pols.values())


def _levels(res: IntakeResult, region_ids: dict[str, str] | None = None
            ) -> tuple[NodeLevel, ...]:
    """The gap identifier's informative ratings (a level kst.level_p0 knows; unknown is left
    out), once per node: a concept by its id; a region (`region_ids`: the intake's region id →
    its id on the map) by its intake id or its exact name."""
    concepts = {c.id for c in res.concepts}
    regions = {r.id: (region_ids or {}).get(r.id, r.id) for r in res.regions}
    by_name = {norm_name(r.name): regions[r.id] for r in res.regions}
    out: dict[str, NodeLevel] = {}
    for g in res.skill_gaps:
        node = (g.concept if g.concept in concepts else regions.get(g.concept)
                or by_name.get(norm_name(g.concept)) or by_name.get(norm_name(g.name)))
        lv = NodeLevel(node=node or "", level=g.level, confidence=g.confidence)
        if node and node not in out and lv.p0 is not None:
            out[node] = lv
    return tuple(out.values())


def _draft(draft_id: str, goal: str, res: IntakeResult, *,
           map_id: str | None = None, region_id: str | None = None,
           evidenced: tuple[str, ...] = (), levels: tuple[NodeLevel, ...] | None = None,
           sources: tuple[str, ...] = (), source_use: str | None = None) -> Draft:
    described, described_as = _described(res)
    return Draft(draft_id=draft_id, goal=goal, title=res.title,
                 concepts=res.concepts, targets=res.targets, items=(),
                 from_background=len(res.observations),
                 reused=sum(c.reused for c in res.concepts), dropped_questions=0,
                 map_id=map_id, region_id=region_id, evidenced=evidenced,
                 described=described, described_as=described_as,
                 levels=_levels(res) if levels is None else levels,
                 sources=sources, source_use=source_use)


# --- what the wiki already has -------------------------------------------------------------------

def _has_evidence(kv: AspectKView, cid: str) -> bool:
    """Any cell with direct evidence or a declaration (inferred evidence does not count)."""
    return any((b := kv.cell(cell_id(cid, a))).direct > 0 or b.declared is not None
               for a in kv.aspects(cid))


def _evidenced(kv_before: AspectKView, ids) -> tuple[str, ...]:
    """The concept ids K had evidence for before this request (`kv_before`: the snapshot's K)."""
    return tuple(i for i in dict.fromkeys(ids) if _has_evidence(kv_before, i))


def _latest_nodes(state: WikiState) -> dict[str, tuple[GoalMap, MapNode]]:
    """Every node id on any map → its latest map (planning order) and node there."""
    out: dict[str, tuple[GoalMap, MapNode]] = {}
    for mid in state.map_order:
        m = state.maps[mid]
        for n in m.nodes:
            out[n.id] = (m, n)
    return out


def _topics(state: WikiState) -> list[TopicRef]:
    """Every grouping the wiki has: each graph node that has children (a curator topic, a goal's
    region, …) with its children as members, in node id order."""
    g = state.graph
    children: dict[str, list[str]] = {}
    for r in g.relations:
        if r.kind == "part_of":
            children.setdefault(r.dst, []).append(r.src)
    return [TopicRef(id=n.id, name=n.name, members=tuple(children[n.id]))
            for n in g.nodes if n.id in children]


def _graph_relations(state: WikiState) -> list[IntakeRelation]:
    """The graph's relations as decompose sees them (kind, ends, phrase): its parents / parts and
    its prerequisites with their phrases, its recommended edges (intake@v20 CREATE)."""
    return [IntakeRelation(kind=r.kind, src=r.src, dst=r.dst, phrase=r.phrase)
            for r in state.graph.relations]


def _annotations(state: WikiState, kv: AspectKView) -> dict[str, str]:
    """Per existing node, the evidence K already has (bands per aspect): what decompose should
    know besides the graph's structure (parents, parts and prerequisites are on its row)."""
    out: dict[str, str] = {}
    for cid in state.names:
        if _has_evidence(kv, cid):
            bands = "、".join(f"{ASPECT_LABEL[a]} {BAND_LABEL[kv.cell(cell_id(cid, a)).band.value]}"
                             for a in kv.aspects(cid))
            out[cid] = f"已有证据：{bands}"
    return out


def _existing_lines(state: WikiState) -> list[str]:
    """The user's pages and not-yet-started path pages, one line each (title, what it teaches,
    status), for the path model (prompt rule: do not re-teach)."""
    def names(ids) -> str:
        return "、".join(state.names[c].name if c in state.names else c for c in ids)

    lines = [f"- 页《{rec.title}》（{'学完' if rec.done and rec.has_body else '在学' if rec.has_body else '还没写好'}）：讲 {names(rec.targets)}"
             + (f"，也用到 {names(c for c in rec.concepts if c not in rec.targets)}"
                if set(rec.concepts) - set(rec.targets) else "")
             for rec in (state.pages[p] for p in state.page_order if p not in state.trashed_pages)]
    for pid in state.path_order:
        rec = state.paths[pid]
        for i, (pg, page_id) in enumerate(zip(rec.path.pages, rec.page_ids, strict=True), 1):
            if page_id is None:
                title = f"《{pg.title}》" if pg.title else ""
                lines.append(f"- 学习路径「{rec.path.goal}」第 {i} 页{title}（还没开始）："
                             f"{pg.objective}；讲 {names(pg.targets)}")
    return lines


def _taught(state: WikiState) -> dict[str, str]:
    """Concept id → title of the user's existing page that teaches it (a target of the page): the
    path's code side counts these as settled (goals.path `fringe`). Only a written page teaches: a page still being written, or whose write failed, does not."""
    out: dict[str, str] = {}
    for rec in (state.pages[p] for p in state.page_order
                if p not in state.trashed_pages and state.pages[p].has_body):
        for c in rec.targets:
            out.setdefault(c, rec.title)
    return out


# a draft from before S1 (fixed questions, or no goal map): none is answered or read back any more
OLD_DRAFT = "这是旧版的草稿，请重新开始这个目标"


def _with_result(extra: Sequence[Callable[[Any], None]],
                 on_commit: Callable[[Any, DraftResult], None] | None,
                 res: DraftResult) -> list[Callable[[Any], None]]:
    return [*extra] if on_commit is None else [*extra, lambda conn: on_commit(conn, res)]
