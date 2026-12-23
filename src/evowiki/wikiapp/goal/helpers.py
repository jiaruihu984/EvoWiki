"""Graph and source helpers for goal creation and node entry."""

import hashlib
from collections.abc import Sequence

from evowiki.goals.intake import IntakeResult, SourceToc, SourceUse
from evowiki.goals.regions import GoalMap, MapNode
from evowiki.nodes.model import NodeRec, Relation
from evowiki.plain_text import norm_name
from evowiki.wikiapp.events import Draft
from evowiki.wikiapp.graph_sync import add_relations, graph_events, same_structure
from evowiki.wikiapp.state import WikiState

from .common import _latest_nodes, _Work, log

# --- map: regions are graph nodes -----------------------------------------------------------

def _local_id(map_id: str, name: str) -> str:
    return "rg-" + hashlib.sha256(f"{map_id}\n{name}".encode()).hexdigest()[:10]


def _goal_graph(w: _Work, res: IntakeResult, final: dict[str, str], *,
                parent: tuple[str, str] | None = None, layout_map: GoalMap | None = None) -> None:
    """Write this goal's nodes and relations into the graph (`GraphSaved(action="goal_nodes")`
    with its K and name events; nothing when the graph does not change or the user is not
    converted yet): every intake node is a node (named as its K definition; a new node takes the
    model's definition), every region (`final` ids) a node; the intake's relations go in with their
    kinds and phrases (part_of / recommended / kind_of / related, source "intake", unverified), then what an
    older result implies (members `part_of` their region, region and node prerequisites
    `prerequisite`, phrase ""; a relation already there keeps its phrase). `parent` (id, name): a
    region being expanded by a scoped intake — every first-level node of the outline (a node
    with no parent in the result) `part_of` it; deeper nodes keep their own parents. A member or prerequisite
    the graph lacks is added from the recorded names; what the graph cannot hold (unknown id,
    cycle) is skipped and logged."""
    g = w.state.graph
    nodes = {n.id: n for n in g.nodes}

    def put(node_id: str, name: str, *, rename: bool) -> None:
        old = nodes.get(node_id)
        if old is None and name.strip():
            nodes[node_id] = NodeRec(id=node_id, name=name)
        elif old is not None and rename and name.strip() and old.name != name:
            nodes[node_id] = old.model_copy(update={"name": name})

    for c in res.concepts:
        put(c.id, c.name, rename=True)
        if c.definition and nodes.get(c.id) is not None and not nodes[c.id].definition:
            nodes[c.id] = nodes[c.id].model_copy(update={"definition": c.definition})
    for r in res.regions:
        put(final[r.id], r.name, rename=False)
    if parent is not None:
        put(parent[0], parent[1], rename=False)

    def rel(kind, src: str, dst: str, phrase: str = "") -> Relation:
        for end in (src, dst):
            if end not in nodes and end in w.state.names:
                put(end, w.state.names[end].name, rename=False)
        return Relation(kind=kind, src=src, dst=dst, phrase=phrase, source="intake")

    rels = [rel(r.kind, final.get(r.src, r.src), final.get(r.dst, r.dst), r.phrase)
            for r in res.relations]
    rels += [rel("part_of", m, final[r.id]) for r in res.regions for m in r.members]
    rels += [rel("prerequisite", final[p], final[r.id]) for r in res.regions for p in r.prereqs
             if final.get(p, p) != final[r.id]]
    rels += [rel("prerequisite", p, c.id) for c in res.concepts for p in c.prereqs]
    if parent is not None:
        has_parent = {r.src for r in res.relations if r.kind == "part_of"}
        rels += [rel("part_of", c.id, parent[0]) for c in res.concepts
                 if c.id != parent[0] and c.id not in has_parent]
    graph, skipped = add_relations(g.updated(nodes=nodes.values()), rels)
    for x in skipped:
        log.warning("goal nodes for %s skipped %s", w.user_id, x)
    if same_structure(graph, g):
        return
    layout_state = (w.state.model_copy(update={"maps": {**w.state.maps, layout_map.map_id: layout_map}})
                    if layout_map is not None else w.state)
    aspect, wiki = graph_events(layout_state, w.k, graph, "goal_nodes", now=w.now, new_id=w.new_id)
    w.add_aspect(aspect)
    w.add_events(wiki)


def _same_name(a: str, b: str) -> bool:
    return bool(norm_name(a)) and norm_name(a) == norm_name(b)


def _prior_region(state: WikiState, node: MapNode) -> MapNode:
    """What another map already decided for this region id: being learned with its path / page
    (known is K's, never carried over)."""
    prior = _latest_nodes(state).get(node.id)
    if prior is None or prior[1].kind != "region":
        return node
    pn = prior[1]
    if pn.path_id is not None or pn.page_id is not None:
        return node.model_copy(update={"state": "expanded", "path_id": pn.path_id,
                                       "page_id": pn.page_id})
    return node


def _open_draft(state: WikiState, map_id: str, region_id: str | None) -> Draft | None:
    return next((d for d in state.drafts.values()
                 if d.map_id == map_id and d.region_id == region_id
                 and d.draft_id not in state.closed_drafts), None)


def _source_goal(goal: str, sources: Sequence[SourceToc], use: SourceUse
                 ) -> tuple[str, tuple[str, ...]]:
    """The goal text S1 works on, and the words of his it replaced: with materials, understand is
    always 「读懂《标题》」 and learn with no text 「按《标题》学」 (titles joined by 、); what he did
    write stays his words (`GoalMap.words`)."""
    if not sources:
        return goal, ()
    titles = "、".join(t.title for t in sources)
    if use == "understand":
        text = f"读懂《{titles}》"
    elif not goal.strip():
        text = f"按《{titles}》学"
    else:
        return goal, ()
    return text, ((goal.strip(),) if goal.strip() else ())
