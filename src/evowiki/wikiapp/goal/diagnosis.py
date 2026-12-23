"""Probe selection, opening decisions and diagnosis logs."""

from collections.abc import Sequence

from evowiki.belief.aspects import AspectKView
from evowiki.goals.contracts import cell_id
from evowiki.goals.probe import (
    NodeDecision,
    ProbeNode,
    ProbeRound,
    decision_lines,
    failed_nodes,
    next_round,
    question_line,
)
from evowiki.goals.regions import GoalMap, MapNode, block_known, covered
from evowiki.wikiapp.events import Draft, GoalMapSaved
from evowiki.wikiapp.repo import WikiConflict
from evowiki.wikiapp.state import WikiState

from .common import TO_LEARN, _Work

# --- probe -----------------------------------------------------------------------------------

def _node_cells(kv: AspectKView, ids) -> tuple[str, ...]:
    return tuple(cell_id(c, a) for c in ids for a in kv.aspects(c))


def _k_prior(kv: AspectKView, ev: set[str], ids: Sequence[str]):
    """What K's evidence from before the draft says about a node covering `ids` when every one
    of them had evidence: teach when a cell with evidence is still to learn (gap / shaky), else
    known (cells without evidence say nothing); None when not all had evidence (it may be
    asked)."""
    ids = [c for c in ids if kv.aspects(c)]
    if not ids or not all(c in ev for c in ids):
        return None
    bands = [b.band for c in ids for a in kv.aspects(c)
             if (b := kv.cell(cell_id(c, a))).direct > 0 or b.declared is not None]
    return "teach" if any(b in TO_LEARN for b in bands) else "known"


def _probe_nodes(w: _Work, draft: Draft, m: GoalMap | None) -> list[ProbeNode]:
    """What a draft diagnoses (the KST items, goals/probe): the map's top-level regions followed
    by their members as concept items — only the TOP-LEVEL regions are region items: a region
    nested under another (the `_build_map` parent fix) is a concept item with its own cells and
    its parts follow it, so a parent and its sub-region are never asked as two regions (the 黑壳虾
    run) — a region's concepts once entered, or the flat goal's concepts. Prerequisites (the surmise relation, among the items): only VERIFIED graph
    prerequisites (relation layers: a wrong prerequisite makes KST infer
    mastery wrongly) — the graph's, the intake's, the map's and K's stored prereqs all pass the
    same filter, so an intake / map / K prereq counts only when the graph has that edge as a
    verified prerequisite; `recommended` never enters. A region K shows known
    (`block_known`) and its members count as known (K prior); a node K had evidence for before the draft has a K prior and is never
    asked. `builds_on`: the unverified ones (the graph's `recommended` edges and unverified
    prerequisites, the intake's / map's prereqs the graph does not verify) — the probe uses them
    only downward, after a failure (goals/probe.py §Failed below).
    An entered block the opening decided *teach* because it failed there (不会/没学过, 不知道,
    wrong: probe.failed_nodes, on the block or a block above it) passes that decision to every point under it, the ones its lazy split made since
    included (有证据就不再问: 「怎么进入了还问啊，我都说了我不会了」): they
    are all fixed, so entering it asks nothing and plans its pages at once.
    The goal record (S1): a block with `diagnose` False (a stated beginner's; an older 读懂
    goal's reading block) is decided *teach* with every point under it, at the opening and when entered: it is
    never asked about."""
    kv = w.kview()
    ev = set(draft.evidenced)
    names = {c.id: c.name for c in draft.concepts} | {c: n.name for c, n in w.state.names.items()}
    intake_pre = {c.id: c.prereqs for c in draft.concepts}
    p0 = {lv.node: lv.p0 for lv in draft.levels}
    opening = (_opening_decisions(w.state, m) if m is not None and draft.region_id is not None
               else {})

    trusted = w.state.graph.trusted_pairs()             # verified prerequisites only
    graph_pre: dict[str, list[str]] = {}
    for p, c in sorted(trusted):
        graph_pre.setdefault(c, []).append(p)
    soft_pre: dict[str, list[str]] = {}                  # recommended / unverified prerequisites
    for rel in w.state.graph.relations:
        if rel.kind in ("recommended", "prerequisite") and (rel.src, rel.dst) not in trusted:
            soft_pre.setdefault(rel.dst, []).append(rel.src)
    block_teach = False
    if m is not None and draft.region_id is not None:
        up, cur = [], m.node(draft.region_id)        # the draft's node and the blocks above it
        while cur is not None and cur.id not in up:
            up.append(cur.id)
            cur = m.node(cur.parent) if cur.parent is not None else None
        if any(opening.get(u) == "teach" for u in up):
            first = _opening(w.state, m)
            failed = failed_nodes(first.rounds) if first is not None else set()
            block_teach = any(opening.get(u) == "teach" and u in failed for u in up)
        # the goal record (S1): a block not to diagnose is taught as it is, its points too; so
        # is a block he marked 不会 in the opening's 摸底 grid (ask_rough)
        block_teach = block_teach or any(not n.diagnose for u in up
                                         if (n := m.node(u)) is not None)
        first_rough = _opening_rough(w.state, m)
        block_teach = block_teach or any(first_rough.get(u) == "dont" for u in up)

    def surmise(cid: str, ps: Sequence[str]) -> tuple[str, ...]:
        return tuple(p for p in dict.fromkeys(ps) if (p, cid) in trusted)

    def prereqs(cid: str, extra: Sequence[str] = ()) -> tuple[str, ...]:
        k_pre = w.k.prereqs(cid) if cid in w.k.concept_ids() else ()
        return surmise(cid, (*extra, *graph_pre.get(cid, ()), *intake_pre.get(cid, ()), *k_pre))

    def builds_on(cid: str, extra: Sequence[str] = ()) -> tuple[str, ...]:
        ps = (*extra, *soft_pre.get(cid, ()), *intake_pre.get(cid, ()))
        return tuple(p for p in dict.fromkeys(ps) if p != cid and (p, cid) not in trusted)

    def concept(cid: str, name: str, *, target: bool = False, scope: str = "",
                extra: Sequence[str] = (), known: bool = False,
                teach: bool = False) -> ProbeNode:
        cells = _node_cells(kv, [cid])
        decided = opening.get(cid) or ("teach" if block_teach or teach else None)
        return ProbeNode(id=cid, name=name, cells=cells, target=target, scope=scope,
                         prereqs=prereqs(cid, extra), builds_on=builds_on(cid, extra),
                         evidenced=(cid,) if cid in ev or decided else (),
                         k_prior="known" if known else _k_prior(kv, ev, [cid]),
                         decided=decided, p0=p0.get(cid))

    if m is None:
        return [concept(c.id, c.name, target=c.target) for c in draft.concepts]
    members: list[ProbeNode] = []
    if draft.region_id is None:
        nodes = list(m.children(None))
        regions = [n for n in nodes if n.kind == "region"]
        seen = {n.id for n in nodes}

        def walk(r: MapNode, known: bool, teach: bool) -> None:
            for c in r.members:
                if c in seen:
                    continue
                seen.add(c)
                mn = m.node(c)
                members.append(concept(c, names.get(c, c), extra=mn.prereqs if mn else (),
                                       target=bool(mn and mn.target), known=known,
                                       teach=teach))
                if mn is not None and mn.kind == "region":      # a nested region's parts too
                    walk(mn, known or block_known(m, mn, kv), teach or not mn.diagnose)
        for r in regions:
            walk(r, block_known(m, r, kv), not r.diagnose or draft.rough.get(r.id) == "dont")
    else:
        region = _draft_region(m, draft)
        if region.members:                  # its knowledge points, wherever they sit on the map
            nodes = [m.node(c) or MapNode(id=c, kind="concept", name=names.get(c, c),
                                          state="expanded") for c in region.members]
        else:                                 # an older map's region: its expansion
            nodes = list(m.children(draft.region_id))
            if not nodes or any(c.id == region.id for c in draft.concepts):
                nodes.append(region)          # that region is a K concept itself
    item_ids = {n.id for n in nodes} | {p.id for p in members}
    out = []
    for n in nodes:
        if n.kind == "concept":
            out.append(concept(n.id, n.name, target=n.target, scope=n.scope, extra=n.prereqs))
            continue
        cells = _node_cells(kv, covered(m, n))
        concepts = tuple(dict.fromkeys(c.rpartition(".")[0] for c in cells))
        known = block_known(m, n, kv)
        evidenced = concepts if known else tuple(c for c in concepts if c in ev)
        if known:
            prior = "known"
        elif any(c in item_ids for c in n.members):    # its members are items of their own
            prior = _k_prior(kv, ev, [n.id]) if n.id in w.k.concept_ids() else None
        else:
            prior = _k_prior(kv, ev, concepts)
        out.append(ProbeNode(id=n.id, name=n.name, cells=cells, scope=n.scope, region=True,
                             target=n.target,
                             prereqs=surmise(n.id, (*n.prereqs, *graph_pre.get(n.id, ()))),
                             builds_on=builds_on(n.id, n.prereqs),
                             members=tuple((c, names.get(c, c)) for c in n.members),
                             evidenced=evidenced, k_prior=prior, p0=p0.get(n.id),
                             # the goal record (S1): a block not to diagnose is taught as it
                             # is; so is one he marked 不会 in the 摸底 grid
                             decided=None if known or (n.diagnose
                                                       and draft.rough.get(n.id) != "dont")
                             else "teach"))
    return [*out, *members]


REGION_GONE = "这一块已经不在学习地图上了，这次摸底没法接着做"


def _draft_region(m: GoalMap, draft: Draft) -> MapNode:
    """A region draft's region on its map; gone (an older map edit removed it) → WikiConflict
    (fail closed: map_edits refuses to drop / rename / reorder a region whose diagnosis is
    open, so only older data gets here)."""
    region = m.node(draft.region_id or "")
    if region is None:
        raise WikiConflict(REGION_GONE)
    return region


def _opening(state: WikiState, m: GoalMap) -> Draft | None:
    """The map's opening diagnosis (the draft over its regions), if it asked anything: the latest
    one (a map replaced by the same goal's new blocks has a newer opening)."""
    return next((d for d in reversed(list(state.drafts.values()))
                 if d.map_id == m.map_id and d.region_id is None and d.rounds), None)


def _opening_rough(state: WikiState, m: GoalMap) -> dict[str, str]:
    """The 摸底 grid's marks of the map's opening diagnosis (the latest one with marks)."""
    d = next((d for d in reversed(list(state.drafts.values()))
              if d.map_id == m.map_id and d.region_id is None and d.rough), None)
    return dict(d.rough) if d is not None else {}


def _opening_decisions(state: WikiState, m: GoalMap) -> dict[str, str]:
    """What the map's opening diagnosis decided per node and that an entered region keeps as it
    is (有证据就不再问; teaching corrects it): the decisions of its last round that has any (the
    final ones once it ended), for every node decided from an answer — a quiz, a self-report, K —
    or inferred from answers through the prerequisite structure. Nodes it had no answer on
    (source none, or only the description's prior: a description is not an answer) are left
    open and may be asked. An older map without decisions: nothing."""
    d = _opening(state, m)
    rounds = d.rounds if d is not None else ()
    last: tuple[NodeDecision, ...] = next((r.decisions for r in reversed(rounds)
                                           if r.decisions), ())
    return {x.node: x.decision for x in last if x.source not in ("none", "described")}


def _grid_submitted(draft: Draft) -> bool:
    """The 摸底 grid came back through its 提交 (a typed answer's call is marked: he may still mark the rest)."""
    return any(not c.startswith("typed:") for c in draft.rough_calls)


def _probe(w: _Work, draft: Draft, m: GoalMap | None, rounds: Sequence[ProbeRound]) -> ProbeRound:
    """The next round over the draft's own points: the KST pick (its cell included) or the end.
    No model call: the assistant writes the question in the chat."""
    # marked 掌握 / 熟悉 on the 摸底 grid: verified with a quiz, never self-reported again; a block he left blank on a
    # submitted grid was asked already, its one-by-one self-report would be the same question again
    blank = ([n.id for n in m.children(None) if n.kind == "region" and n.diagnose]
             if m is not None and draft.region_id is None and _grid_submitted(draft) else [])
    return next_round(nodes=_probe_nodes(w, draft, m), k=w.kview(), rounds=rounds,
                      described=_described_of(draft),
                      pick_id=f"{draft.draft_id}:{len(rounds) + 1}",
                      rough=[*blank, *(b for b, v in draft.rough.items() if v != "dont")])


def _described_of(draft: Draft) -> dict[str, str] | tuple[str, ...]:
    """concept id → what the description said; a draft from before probe@v4 has the ids only."""
    if len(draft.described_as) == len(draft.described) and draft.described:
        return dict(zip(draft.described, draft.described_as, strict=True))
    return draft.described


def _names(w: _Work, draft: Draft, m: GoalMap | None) -> dict[str, str]:
    out = {c: n.name for c, n in w.state.names.items()} | {c.id: c.name for c in draft.concepts}
    return out | ({n.id: n.name for n in m.nodes} if m is not None else {})


def _log_lines(m: GoalMap, lines: Sequence[str]) -> GoalMap:
    return m.model_copy(update={"log": (*m.log, *lines)}) if lines else m


def _round_log(w: _Work, draft: Draft, m: GoalMap, r: ProbeRound, answers: Sequence[int],
               round_index: int) -> GoalMap:
    """The map with a log line per answered question (round, kind, target node, result)."""
    names = _names(w, draft, m)
    return _log_lines(m, [question_line(round_index, q, a, names)
                          for q, a in zip(r.questions, answers, strict=True)])


def _decision_log(m: GoalMap, r: ProbeRound) -> GoalMap:
    """The done round's decisions go to the map log. Nothing else on the map changes: whether a
    region is known is K's (`block_known`), the answers already reached K (`_answer_events`)."""
    return _log_lines(m, decision_lines(r)) if r.done else m


def _save_map(w: _Work, before: GoalMap, after: GoalMap, action) -> GoalMap:
    if before != after:
        w.add(GoalMapSaved(record=after, action=action))
    return after
