"""Plan goal blocks and create the initial map."""

import dataclasses
import re
from collections.abc import Callable, Sequence
from contextlib import nullcontext
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from evowiki.belief.aspects import AspectK, AspectKView
from evowiki.goals.blocks import (
    READING_PLAN_STEP,
    Block,
    BlocksResult,
    MaterialMode,
    block_links,
    plan_blocks,
)
from evowiki.goals.contracts import Aspect, Observation, cell_id
from evowiki.goals.intake import (
    DEFAULT_ASPECTS,
    GoalUse,
    IntakeConcept,
    IntakeRegion,
    IntakeResult,
    NodeSectionLink,
    SkillGap,
    SourceToc,
    SourceUse,
    _skill_gaps,
)
from evowiki.goals.observe import self_observations
from evowiki.goals.path import goal_key
from evowiki.goals.regions import GoalMap, MapNode, block_known
from evowiki.llm.deadline import on_reply_started
from evowiki.llm.run_context import traced_entry
from evowiki.plain_text import norm_name
from evowiki.retrieval.embed import Embedder
from evowiki.runtime.llm_calls import CountingGateway
from evowiki.wikiapp.events import Draft, DraftClosed, GoalMapSaved, GoalSettingsSet
from evowiki.wikiapp.goal_nodes import related_nodes
from evowiki.wikiapp.graph_sync import graph_events
from evowiki.wikiapp.kwrite import Ids, concept_name, existing_refs
from evowiki.wikiapp.llm import require
from evowiki.wikiapp.repo import Repo, Snapshot, WikiConflict, WikiInvalid
from evowiki.wikiapp.state import WikiState

from .common import (
    DraftResult,
    _annotations,
    _draft,
    _evidenced,
    _graph_relations,
    _intake_events,
    _levels,
    _topics,
    _with_result,
    _Work,
    log,
)
from .diagnosis import _decision_log, _probe
from .helpers import _goal_graph, _local_id, _open_draft, _prior_region, _same_name, _source_goal
from .lifecycle import _open_or_finish
from .planner_agent import PlannerLLM


def _block_ids(state: WikiState, k: AspectK, goal: str, blocks: Sequence[Block]
               ) -> list[tuple[str, bool]]:
    """Per block, its graph node id and whether the node already existed. A block reuses an
    existing node ONLY when the model wrote its `existing_id` (it saw the node's parts in the
    prompt) and the wiki has it. Otherwise, in order: the region of the same name on a map of
    this same goal (the same goal again gets the same ids, so the same map); a goal-local
    `rg-…` id when the name equals some other node's (scoped by this goal: two goals' 「繁殖」
    are two nodes — the 斗鱼 / 黑壳虾 collision, where a name match took over another goal's
    node with its path and K); else a new `c<k>` id (as intake numbers new nodes: after the
    existing concepts, skipping taken ids). The intake path's duplicate guard is unchanged."""
    names = {n.id: n.name for n in state.graph.nodes} | {c: n.name for c, n in state.names.items()}
    taken = set(names) | set(k.concept_ids())
    own = {norm_name(n.name): n.id for m in state.maps.values() if _same_name(m.goal, goal)
           for n in m.nodes if n.kind == "region" and n.parent is None}
    scope = f"goal-{goal_key(goal, ())}"
    nxt = len(existing_refs(state, k)) + 1
    out: list[tuple[str, bool]] = []
    for b in blocks:
        if b.existing_id and b.existing_id in names:
            out.append((b.existing_id, True))
            continue
        if (mine := own.get(norm_name(b.name))) is not None:
            out.append((mine, mine in names))
            continue
        if any(_same_name(n, b.name) for n in names.values()):
            local = _local_id(scope, b.name)
            out.append((local, local in names))
            continue
        while f"c{nxt}" in taken:
            nxt += 1
        out.append((f"c{nxt}", False))
        taken.add(f"c{nxt}")
    return out


GOAL_IN_PROGRESS = "这个目标已经在学了：在学习路径里改分块"


def _map_progress(state: WikiState, m: GoalMap, kv: AspectKView) -> bool:
    """Has learning on this map begun: a node with a path / page, a region entered (expanded) or
    known (K: `block_known`), an open draft other than its opening (a region's diagnosis), or a
    unit of its reading entered (a 读懂 goal: the unit was analyzed — 「看这一段」 paid for and
    wrote its points — or has a page)? A concept node alone is not
    progress: an older 读懂 goal's reading leaves are on its map from the start."""
    reading = state.reading_of(m.map_id)
    if reading is not None and any(u.analyzed or u.page_id is not None for u in reading.units):
        return True
    if any(n.path_id is not None or n.page_id is not None
           or (n.kind == "region" and (n.state != "collapsed" or block_known(m, n, kv)))
           for n in m.nodes):
        return True
    return any(d.map_id == m.map_id and d.region_id is not None
               and d.draft_id not in state.closed_drafts for d in state.drafts.values())


def _said_gaps(ids: Sequence[str], blocks: Sequence[Block], words: Sequence[str],
               concepts: Sequence[IntakeConcept], *, evidence_ref: str
               ) -> tuple[tuple[SkillGap, ...], tuple[Observation, ...], tuple[Any, ...]]:
    """His own words about a block (S1's `said` with its level; a stated beginner's on every block): the diagnosis's prior for that block and a self-report on its cells, kept only when
    the words are his verbatim (`self_observations`, against `words` — never a model-written
    text). Nothing said: nothing."""
    # one self-report per block (its first quote; a merged block's other quotes stay on its node
    # as his words about it, and are not counted twice as evidence)
    raw = [{"concept": i, "level": b.said_level, "quote": b.said[0],
            "confidence": "high" if b.said_level == "unlearned" else "medium"}
           for i, b in zip(ids, blocks, strict=True) if b.said and b.said_level]
    if not raw:
        return (), (), ()
    gaps, obs = _skill_gaps(raw, concepts, set())
    valid = {cell_id(c.id, a) for c in concepts for a in c.aspects}
    kept, dropped = self_observations(obs, "\n".join(words), valid, evidence_ref=evidence_ref)
    return tuple(gaps), kept, dropped


GOAL_LEAD = re.compile(r"^(?:我?[要想]?学(?:习|点)?|(?i:(?:I (?:want|would like) to )?(?:learn|study|master))\b)\s*")


def same_goal(state: WikiState, *names: str) -> GoalMap | None:
    """A goal not taken back that `names` already name (his words or a title, without 我要学; case and
    spaces do not count). Reading goals are about one material, so they never match."""
    want = {norm_name(GOAL_LEAD.sub("", n.strip())) for n in names if n.strip()}
    for m in state.maps.values():
        gs = state.goal_settings.get(m.map_id)
        if gs is not None and gs.archived or state.reading_of(m.map_id) is not None:
            continue
        if want & {norm_name(GOAL_LEAD.sub("", x.strip())) for x in (m.goal, m.title) if x.strip()}:
            return m
    return None


@traced_entry("blocks", subject="goal")
def create_goal_from_blocks(repo: Repo, gw: CountingGateway, user_id: str, goal: str,
                            blocks: Sequence[Block], *, now: datetime, new_id: Ids,
                            words: Sequence[str] = (), limits: Sequence[str] = (),
                            beginner: str = "", title: str = "",
                            sources: Sequence[SourceToc] = (),
                            source_use: SourceUse = "learn",
                            material_use: GoalUse | None = None,
                            extra: Sequence[Callable[[Any], None]] = (),
                            on_commit: Callable[[Any, DraftResult], None] | None = None
                            ) -> DraftResult:
    """A goal from S1's blocks (S1): the ones the
    learner confirmed in chat (the assistant's goal_new row). No intake call. The
    blocks become the map (`block_goal`: graph nodes, K concepts, top-level regions, the goal
    record, the same goal's replace / GOAL_IN_PROGRESS rules), then the first probe round over
    the blocks (top-level regions only; a block not to diagnose is never asked); the draft
    carries `map_id`. `material_use`: how the goal uses its materials (`GoalMap.material_use`;
    None = follow). The blocks' section labels (`Block.sections` / `exercises`, resolved against
    `sources` by `block_links`; an unknown label is only logged) are the result's `links` (by
    "blocks"). WikiInvalid: no block, or two blocks that are one node."""
    if not blocks:
        raise WikiInvalid("至少要有一块")
    p = block_goal(repo, gw, user_id, goal, blocks, now=now, new_id=new_id, words=words,
                   limits=limits, beginner=beginner, title=title, sources=sources,
                   source_use=source_use, material_use=material_use)
    w, m, draft = p.w, p.map, p.draft
    r = _probe(w, draft, m, ())
    m = _decision_log(m, r)
    w.add(GoalMapSaved(record=m, action="planned"))
    named, unknown = block_links(blocks, sources)
    if unknown:
        log.info("block sections not in the materials for %s: %s", user_id, unknown)
    links = tuple(NodeSectionLink(node_id=p.ids[at], section_id=sid, source_id=src, role=role,
                                  by="blocks") for at, sid, src, role in named)
    out = dataclasses.replace(_open_or_finish(w, draft, m, r), links=links)
    w.commit(repo, _with_result(extra, on_commit, out))
    return out


@dataclass(frozen=True)
class BlockGoal:
    """What `block_goal` prepared, uncommitted: the request's work (`w`: the K, name and graph
    events so far), the map (not saved yet: the caller logs the opening round's decisions on it
    first), the opening draft over its blocks (not stored yet) and each block's node id (in block
    order)."""

    w: _Work
    map: GoalMap
    draft: Draft
    ids: tuple[str, ...] = ()


@traced_entry("blocks", subject="goal")
def block_goal(repo: Repo, gw: CountingGateway | None, user_id: str, goal: str,
               blocks: Sequence[Block], *, now: datetime, new_id: Ids,
               words: Sequence[str] = (), limits: Sequence[str] = (), beginner: str = "",
               title: str = "", sources: Sequence[SourceToc] = (),
               source_use: SourceUse = "learn", material_use: GoalUse | None = None,
               map_id: str | None = None) -> BlockGoal:
    """The blocks part of a goal, shared by `create_goal_from_blocks` and the reading flow's
    prerequisite blocks (wikiapp/reading.py). No call. Each
    block is a graph node (new, or the node it reuses by `existing_id` only: `_block_ids`) and a
    K concept (so the opening diagnosis can ask about it); a reused node takes the block's name
    (a node rename, `GraphSaved("user_edit")` as the map card's 改名: the map and the wiki say the
    same); the map's regions are the blocks in this order, top-level (`parent=None`), with no
    members yet (`scope` = its covers joined by 、) — a block is split into pages only when it is
    entered (`enter_region`: siblings + one level); each region keeps its block's level word
    (`MapNode.level`, "" = none). Targets: the blocks marked
    target, none marked → all. The goal record: `words`, `limits` and `beginner` (a stated
    beginner's words, D07: map_edits' 加一块 reads it) on the map, each
    block's `diagnose` / `said` on its node; his words about a block are a self-report in this
    commit (`_said_gaps`). `title`: S1's topic name ("" → the goal text).
    `map_id`: the map's id (default `map-{goal_key(goal, targets)}`). The same big goal again (that
    map exists): a map nobody has started learning (`_map_progress`) is REPLACED by these blocks
    (a new GoalMapSaved "planned" for the same map id; its opening, if still open, is closed as
    skipped); a map with progress → WikiConflict GOAL_IN_PROGRESS (its blocks are edited on
    学习路径). `sources` / `source_use`: the materials the goal is made from (their ids are
    recorded on the draft and the map); `material_use`: how the goal uses them
    (`GoalMap.material_use`; None = follow with materials, understand for a 读懂 goal). No blocks
    (a reading with no prerequisites): a map with no nodes. WikiInvalid: two blocks that are one node."""
    snap = repo.load(user_id)
    w = _Work(snap, gw, user_id, now=now, new_id=new_id)
    ids = _block_ids(snap.state, snap.k, goal, blocks)
    if len({i for i, _ in ids}) != len(ids):
        raise WikiInvalid("有两块其实是同一个点，请合并它们")
    marked = [i for (i, _), b in zip(ids, blocks, strict=True) if b.target]
    targets = tuple(marked or (i for i, _ in ids))
    map_id = map_id or f"map-{goal_key(goal, targets)}"
    old = snap.state.maps.get(map_id)
    settings = snap.state.goal_settings.get(map_id)
    if settings is not None and settings.archived:   # taken back, asked for again: the id is the words'
        w.add(GoalSettingsSet(settings=settings.model_copy(update={"archived": False})))
    if old is not None:
        if _map_progress(snap.state, old, AspectKView(snap.k, now)):
            raise WikiConflict(GOAL_IN_PROGRESS)
        opening = _open_draft(snap.state, map_id, None)
        if opening is not None:              # the replaced map's diagnosis: closed, never answered
            w.add(DraftClosed(draft_id=opening.draft_id, outcome="skipped", map_id=map_id))
    draft_id = new_id("dr")
    source_ids = tuple(t.source_id for t in sources)
    names = {c: n.name for c, n in snap.state.names.items()} | \
        {n.id: n.name for n in snap.state.graph.nodes}
    renamed = {i: b.name for (i, reused), b in zip(ids, blocks, strict=True)
               if reused and names.get(i) != b.name}
    if renamed and any(n.id in renamed for n in w.state.graph.nodes):
        g = w.state.graph
        aspect, wiki = graph_events(w.state, w.k, g.updated(nodes=[
            n.model_copy(update={"name": renamed[n.id]}) if n.id in renamed else n
            for n in g.nodes]), "user_edit", now=now, new_id=new_id)
        w.add_aspect(aspect)
        w.add_events(wiki)

    def aspects(i: str) -> tuple[Aspect, ...]:       # a new node: the aspects K will give it
        return snap.k.aspects(i) if i in snap.k.concept_ids() else DEFAULT_ASPECTS

    concepts = tuple(IntakeConcept(      # the blocks call's atomic
        id=i, name=b.name, aspects=aspects(i), definition=b.definition or b.summary, target=i in targets,
        reused=reused, atomic=b.atomic)
                     for (i, reused), b in zip(ids, blocks, strict=True))
    regions = tuple(IntakeRegion(id=i, name=b.name, members=(), scope="、".join(b.covers),
                                 target=i in targets, reused=reused)
                    for (i, reused), b in zip(ids, blocks, strict=True))
    # the learner's own words count as evidence (「完全零基础」 must not be asked six times),
    # checked against his words, never a model-written text. No call.
    gaps, observations, gap_dropped = _said_gaps(
        [i for i, _ in ids], blocks, words, concepts, evidence_ref=f"goal:{draft_id}")
    res = IntakeResult(goal=goal, title=title.strip() or goal, concepts=concepts, targets=targets,
                       observations=observations, dropped=gap_dropped, resolutions=(),
                       regions=regions, skill_gaps=gaps)
    kv_before = AspectKView(snap.k, now)
    if concepts:                            # no blocks: nothing to name (never an empty event)
        _intake_events(w, res)              # K concepts, names, his self-reports
    _goal_graph(w, res, {i: i for i, _ in ids})
    nodes = [_prior_region(snap.state, MapNode(
        id=r.id, kind="region", name=r.name, scope=r.scope, target=r.target, reused=r.reused,
        members=r.members, level=b.level, diagnose=b.diagnose, said=b.said))
        for r, b in zip(regions, blocks, strict=True)]
    m = GoalMap(map_id=map_id, goal=goal, created_at=now, title=res.title, nodes=tuple(nodes),
                sources=source_ids, words=tuple(words), limits=tuple(limits),
                beginner=beginner.strip(),
                material_use=(material_use or ("understand" if source_use == "understand"
                                               else "follow")) if sources else "")
    draft = _draft(draft_id, goal, res, map_id=map_id,
                   evidenced=_evidenced(kv_before, [i for i, _ in ids]), levels=_levels(res),
                   sources=source_ids, source_use=source_use if sources else None)
    return BlockGoal(w=w, map=m, draft=draft, ids=tuple(i for i, _ in ids))


def plan_goal_blocks(snap: Snapshot, gw: CountingGateway, user_id: str, goal: str,
                     words: Sequence[str] = (), *, now: datetime,
                     sources: Sequence[SourceToc] = (), use: SourceUse = "learn",
                     mode: MaterialMode = "follow", notes: str = "",
                     progress: Callable[[str], None] | None = None,
                     new_id: Ids | None = None,
                     embedder: Embedder | None = None) -> BlocksResult:
    """S1 「定目标」 (`goals.blocks.plan_blocks`) over what the wiki has, asked through the planner's
    bounded loop. A block the model named without an id that is the same thing as an existing node
    becomes that node (`PlannerLLM.resolve`). Nothing is written. Calls and errors propagate
    (`IntakeError`, gateway errors)."""
    goal, replaced = _source_goal(goal, sources, use)
    words = (*replaced, *words)
    llm = PlannerLLM(require(gw, user_id), snap, user_id, now=now, goal=goal, sources=sources,
                     embedder=embedder)
    answering = (lambda: progress(READING_PLAN_STEP)) if progress and use == "understand" else None
    with on_reply_started(answering) if answering else nullcontext():
        res = plan_blocks(llm, goal, words, existing_refs(snap.state, snap.k),
                          language=snap.state.language,
                          shown=related_nodes(snap.state, goal, words=words, embedder=embedder),
                          annotations=_annotations(snap.state, AspectKView(snap.k, now)),
                          topics=_topics(snap.state), graph_relations=_graph_relations(snap.state),
                          sources=sources, use=use, mode=mode, notes=notes,
                          progress=progress, new_id=new_id)
    new = [b for b in res.blocks if not b.existing_id]
    found = dict(zip((b.name for b in new), llm.resolve(
        [(b.name, b.definition or b.summary) for b in new],
        exclude={b.existing_id for b in res.blocks}), strict=True))
    return res.model_copy(update={"blocks": tuple(
        b.model_copy(update={"existing_id": cid, "name": concept_name(snap.state, cid, user_id=user_id)})
        if (cid := found.get(b.name)) else b for b in res.blocks)})
