"""Which existing nodes a decomposition call is shown: the prompt's 「知识图谱里已经有这些节点」 rows
list what is related to this goal, not the whole wiki (bug: a `python` goal listing eleven
percolation nodes with their evidence came back as seven percolation blocks). What the code knows
is unchanged: ids, `existing_id` and the same-name dedupe still see every node, only the rows shrink.

Related = the goal's words retrieved over each node's text: the meaning (cosine, the service's
embedder) or his words naming it (BM25 over the names, `sources.search.bm25_rank`), plus one hop of the graph around a
hit (its parents and parts: a block and its points come together), plus the other blocks of a goal one
block of it hit, with their parts (a short name against a goal word sits at the threshold either way),
plus `keep` — what the call must see whatever the words say (entering a block: its goal's map and the
block's own neighbours).

RELATED_COSINE is a retrieval setting measured on paraphrase-multilingual-mpnet-base-v2, not a
content rule, set low on purpose: a missed row loses evidence and makes a duplicate node, a wrong
extra row costs little, since the model still decides whether to reuse it
(python → Python 基础语法 0.82, the percolation nodes at most 0.18; 复杂网络的级联失效 → 巨分量 0.68,
无标度网络 0.67, 定向与相依扩展 0.45, 攻击与稳健性 0.44, but 巨分量与阈值 0.26)."""

import math
from collections.abc import Collection, Mapping, Sequence

from evowiki.goals.intake import IntakeScope
from evowiki.goals.regions import GoalMap, MapNode
from evowiki.retrieval.embed import Embedder, embedder_from_env
from evowiki.sources.search import bm25_rank, tokenize
from evowiki.wikiapp.state import WikiState

RELATED_COSINE = 0.4
RECALL_MAX = 25              # Top 15–25 hybrid semantic + BM25 seed concepts (G6.1 O(1) invariant)
MAX_SUBGRAPH_NODES = 45      # Hard ceiling after 1-hop expansion (G6.1 O(1) invariant)
MAX_GOAL_SUMMARY_LINES = 40  # Compact existing-goal title directory ceiling (G6.1 O(1) invariant)


def _unit(v: Sequence[float]) -> list[float]:
    n = math.sqrt(sum(x * x for x in v)) or 1.0
    return [x / n for x in v]


def _node_texts(state: WikiState) -> dict[str, str]:
    """Every node with what it is about: its name, definition and the names of its parents."""
    g = state.graph
    out = {c: n.name for c, n in state.names.items()}
    for rec in g.nodes:
        ups = [p.name for i in g.parents(rec.id) if (p := g.node(i)) is not None]
        out[rec.id] = " ".join(x for x in (rec.name, rec.definition, *ups) if x)
    return out


def _prereq_neighbors(state: WikiState, node_id: str) -> tuple[str, ...]:
    """Direct 1-hop prerequisite neighbors (prereqs and dependents) of `node_id`."""
    out: list[str] = []
    for r in state.graph.relations:
        if r.kind != "prerequisite":
            continue
        if r.dst == node_id and r.src != node_id:
            out.append(r.src)
        elif r.src == node_id and r.dst != node_id:
            out.append(r.dst)
    return tuple(dict.fromkeys(out))


def related_nodes_ranked(state: WikiState, query: str, *, words: Sequence[str] = (),
                         keep: Collection[str] = (), embedder: Embedder | None = None,
                         recall_max: int = RECALL_MAX,
                         max_nodes: int = MAX_SUBGRAPH_NODES) -> tuple[str, ...]:
    """Bounded local-subgraph node ids for `query` in strict priority/relevance order (G6.1/C6):
    1. Hybrid semantic cosine (>= RELATED_COSINE) + BM25 over node names, capped at top `recall_max`
       (default 25) highest-scoring seeds.
    2. 1-hop expansion along `part_of` (parents/children) and `prerequisite` edges around seeds,
       plus same-map sibling top blocks (and their children) when a block hits.
    3. Hard O(1) ceiling `max_nodes` (default 45): keeps `keep` first, then top seeds by relevance
       score, then 1-hop neighbors, then sibling map blocks. An embedder error propagates (fail
       closed)."""
    texts = _node_texts(state)
    if not texts:
        dedup_keep = list(dict.fromkeys(keep))
        return tuple(dedup_keep[:max_nodes] if max_nodes > 0 else dedup_keep)
    ids = list(texts)
    emb = embedder if embedder is not None else embedder_from_env()
    q = _unit(emb.embed_query(query))
    vectors = emb.embed_documents([texts[i] for i in ids])
    cos_scores: dict[str, float] = {}
    for i, v in zip(ids, vectors, strict=True):
        sim = sum(a * b for a, b in zip(q, _unit(v), strict=True))
        if sim >= RELATED_COSINE:
            cos_scores[i] = sim
    # he named the node: over names only, in words of two characters or more (「是什么」 in a
    # definition, 与 in a name would match nearly every node)
    g = state.graph
    names = [(i, rec.name if (rec := g.node(i)) is not None else state.names[i].name) for i in ids]
    terms = " ".join(t for t in tokenize(" ".join((query, *words))) if len(t) > 1)
    bm25_hits = bm25_rank(names, terms, k=len(ids))
    max_bm25 = max((s for _, s in bm25_hits), default=0.0) or 1.0
    bm25_scores = {i: (s / max_bm25) for i, s in bm25_hits}

    # Combine cosine + normalized BM25 and cap seeds to `recall_max` (15-25)
    seed_pool = set(cos_scores) | set(bm25_scores)
    ranked_seeds = sorted(
        seed_pool,
        key=lambda i: (-(cos_scores.get(i, 0.0) + bm25_scores.get(i, 0.0)), i),
    )
    if recall_max > 0:
        ranked_seeds = ranked_seeds[:recall_max]
    hits = set(ranked_seeds)

    # Assemble bounded output in strict priority order: keep -> ranked seeds -> 1-hop -> map peers
    selected: list[str] = []
    seen: set[str] = set()

    def _add(nid: str) -> bool:
        if nid in seen:
            return True
        if max_nodes > 0 and len(selected) >= max_nodes:
            return False
        seen.add(nid)
        selected.append(nid)
        return True

    for nid in keep:
        if not _add(nid):
            return tuple(selected)
    for nid in ranked_seeds:
        if not _add(nid):
            return tuple(selected)
    # 1-hop part_of (parents/children) + prerequisite neighbors around seeds
    for nid in ranked_seeds:
        if g.node(nid) is not None:
            for nb in (*g.parents(nid), *g.children(nid), *_prereq_neighbors(state, nid)):
                if not _add(nb):
                    return tuple(selected)
    # A map with a top-level block hit brings its peer blocks & children (bounded by max_nodes)
    for m in state.maps.values():
        tops = [n.id for n in m.nodes if n.parent is None]
        if set(tops) & hits:
            for top_id in tops:
                if not _add(top_id):
                    return tuple(selected)
                if g.node(top_id) is not None:
                    for ch in g.children(top_id):
                        if not _add(ch):
                            return tuple(selected)
    return tuple(selected)


def related_nodes(state: WikiState, query: str, *, words: Sequence[str] = (),
                  keep: Collection[str] = (), embedder: Embedder | None = None,
                  recall_max: int = RECALL_MAX,
                  max_nodes: int = MAX_SUBGRAPH_NODES) -> frozenset[str]:
    """Unordered set view of `related_nodes_ranked` for callers that check membership."""
    return frozenset(related_nodes_ranked(
        state, query, words=words, keep=keep, embedder=embedder,
        recall_max=recall_max, max_nodes=max_nodes,
    ))


def entered_nodes(state: WikiState, m: GoalMap | None, node_id: str, scope: IntakeScope,
                  embedder: Embedder | None = None,
                  recall_max: int = RECALL_MAX,
                  max_nodes: int = MAX_SUBGRAPH_NODES) -> frozenset[str]:
    """What a split of `node_id` is shown: this goal's own nodes (the map's, none off any map), the
    node's place in the graph, and what is related to it by `related_nodes` — bounded to `max_nodes`
    so prompt size stays O(1) even on large graphs."""
    g = state.graph
    around = ((*g.ancestors(node_id), *g.children(node_id)) if g.node(node_id) is not None else ())
    own: tuple[MapNode, ...] = m.nodes if m is not None else ()
    # Order `keep` by local importance: the node itself -> direct graph context -> own map nodes
    keep_ordered = list(dict.fromkeys((node_id, *around, *(n.id for n in own))))
    query = " ".join(x for x in (scope.parent_goal, scope.region_name, scope.scope) if x)
    return related_nodes(state, query, keep=keep_ordered, embedder=embedder,
                         recall_max=recall_max, max_nodes=max_nodes)


def compact_goal_directory(state: WikiState, *, max_lines: int = MAX_GOAL_SUMMARY_LINES,
                           exclude_map_id: str | None = None) -> tuple[str, ...]:
    """Compact existing-goal directory (1 line per non-archived goal, newest first, hard cap 40)."""
    lines: list[str] = []
    for mid in reversed(state.map_order):
        if exclude_map_id and mid == exclude_map_id:
            continue
        m = state.maps.get(mid)
        gs = state.goal_settings.get(mid)
        if m is None or getattr(m, "archived", False) or (gs is not None and gs.archived):
            continue
        title = (m.title or m.goal).strip()
        if not title:
            continue
        blocks = sum(1 for n in m.nodes if n.parent is None)
        lines.append(f"- [{mid}] 《{title[:60]}》（{blocks} 块）")
        if max_lines > 0 and len(lines) >= max_lines:
            break
    return tuple(lines)


def compact_subgraph_lines(state: WikiState, node_ids: Collection[str], *,
                           mastery: Mapping[str, float] | None = None,
                           max_nodes: int = MAX_SUBGRAPH_NODES) -> tuple[str, ...]:
    """Compact 1-line-per-node local subgraph view for the planner agent:
    `[concept_id] 名称 | 掌握度 m=0.72 | 先修: ...`."""
    g = state.graph
    prereqs_by_dst: dict[str, list[str]] = {}
    for r in g.relations:
        if r.kind == "prerequisite":
            prereqs_by_dst.setdefault(r.dst, []).append(r.src)
    lines: list[str] = []
    for cid in node_ids:
        if max_nodes > 0 and len(lines) >= max_nodes:
            break
        rec = g.node(cid)
        named = state.names.get(cid)
        name = rec.name if rec is not None else (named.name if named is not None else cid)
        parts = [f"[{cid}] {name}"]
        if mastery is not None and cid in mastery:
            parts.append(f"掌握度 m={mastery[cid]:.2f}")
        pre_ids = prereqs_by_dst.get(cid, ())[:5]
        if pre_ids:
            pre_names = [
                (g.node(p).name if g.node(p) is not None else state.names[p].name if p in state.names else p)
                for p in pre_ids
            ]
            parts.append("先修: " + "、".join(pre_names))
        if rec is not None and rec.definition:
            defn = rec.definition.strip().replace("\n", " ")
            parts.append(defn[:80] + ("…" if len(defn) > 80 else ""))
        lines.append(" | ".join(parts))
    return tuple(lines)
