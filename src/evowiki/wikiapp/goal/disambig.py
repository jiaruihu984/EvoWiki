"""Zero-LLM blocking + single-batch micro-disambiguation over live `WikiState`."""

from __future__ import annotations

import math
from collections.abc import Collection, Sequence

from evowiki.goals.disambig import (
    DISAMBIG_COSINE,
    TOP_K_CANDIDATES,
    CandidateNode,
    DisambigDecision,
    PendingNode,
    disambiguate_batch,
)
from evowiki.goals.language import Language
from evowiki.goals.observe import JsonLLM
from evowiki.plain_text import norm_name
from evowiki.retrieval.embed import Embedder
from evowiki.sources.search import bm25_rank, tokenize
from evowiki.wikiapp.state import WikiState


def _unit(v: Sequence[float]) -> list[float]:
    n = math.sqrt(sum(x * x for x in v)) or 1.0
    return [x / n for x in v]


def _live_node_catalog(state: WikiState) -> dict[str, tuple[str, str, str]]:
    """Map every live node id -> (name, definition, goal_context).

    `goal_context` lists the titles of non-archived goals containing that node so cross-domain
    homonyms (e.g. Java lock vs DB lock, Betta vs Shrimp breeding) are unambiguously distinguished.
    """
    goal_titles_by_node: dict[str, list[str]] = {}
    for mid in state.map_order:
        m = state.maps.get(mid)
        gs = state.goal_settings.get(mid)
        if m is None or getattr(m, "archived", False) or (gs is not None and gs.archived):
            continue
        title = (m.title or m.goal).strip()
        for n in m.nodes:
            if title and title not in goal_titles_by_node.setdefault(n.id, []):
                goal_titles_by_node[n.id].append(title)

    catalog: dict[str, tuple[str, str, str]] = {}
    for cid, named in state.names.items():
        rec = state.graph.node(cid)
        name = rec.name if rec is not None else named.name
        defn = rec.definition if rec is not None else ""
        ctx = "、".join(goal_titles_by_node.get(cid, ())[:3])
        catalog[cid] = (name, defn, ctx)
    for rec in state.graph.nodes:
        if rec.id not in catalog:
            ctx = "、".join(goal_titles_by_node.get(rec.id, ())[:3])
            catalog[rec.id] = (rec.name, rec.definition, ctx)
    return catalog


def find_blocking_candidates(
    state: WikiState,
    pending: Sequence[PendingNode],
    *,
    embedder: Embedder | None = None,
    exclude: Collection[str] = (),
    top_k: int = TOP_K_CANDIDATES,
    cosine_threshold: float = DISAMBIG_COSINE,
) -> dict[str, tuple[CandidateNode, ...]]:
    """Pure zero-LLM blocking: exact normalized name + BM25 over names + optional cosine similarity.

    Returns at most `top_k` (default 3) candidate nodes per pending node. Pending nodes with zero
    hits map to `()` and require zero LLM calls. `exclude`: nodes that can never be the answer.
    """
    catalog = {i: v for i, v in _live_node_catalog(state).items() if i not in exclude}
    if not catalog or not pending:
        return {p.key: () for p in pending}

    ids = list(catalog)
    by_norm: dict[str, list[str]] = {}
    bm25_docs: list[tuple[str, str]] = []
    for cid in ids:
        name, _, _ = catalog[cid]
        nk = norm_name(name)
        if nk:
            by_norm.setdefault(nk, []).append(cid)
        bm25_docs.append((cid, name))

    doc_vecs: list[list[float]] | None = None
    if embedder is not None:
        doc_texts = [
            " ".join(x for x in (catalog[cid][0], catalog[cid][1]) if x)
            for cid in ids
        ]
        doc_vecs = [_unit(v) for v in embedder.embed_documents(doc_texts)]

    out: dict[str, tuple[CandidateNode, ...]] = {}
    for p in pending:
        scored: dict[str, tuple[float, str]] = {}

        # 1. Exact normalized name match (highest priority)
        nk = norm_name(p.name)
        if nk and nk in by_norm:
            for cid in by_norm[nk]:
                scored[cid] = (2.0, "exact_name")

        # 2. BM25 over node names (terms of length >= 2 to prevent noisy single-char collisions)
        terms = " ".join(t for t in tokenize(p.name) if len(t) > 1)
        if terms:
            bm_hits = bm25_rank(bm25_docs, terms, k=max(top_k * 2, 6))
            max_bm = max((s for _, s in bm_hits), default=0.0) or 1.0
            for cid, raw_score in bm_hits:
                norm_score = raw_score / max_bm
                # Only surface meaningful lexical overlap
                if norm_score >= 0.55:
                    prev = scored.get(cid)
                    if prev is None or norm_score > prev[0]:
                        scored[cid] = (norm_score, "bm25")

        # 3. Optional dense cosine similarity >= calibrated threshold (default 0.78)
        if embedder is not None and doc_vecs is not None:
            q_text = " ".join(x for x in (p.name, p.definition) if x)
            q_vec = _unit(embedder.embed_query(q_text))
            for cid, dv in zip(ids, doc_vecs, strict=True):
                sim = sum(a * b for a, b in zip(q_vec, dv, strict=True))
                if sim >= cosine_threshold:
                    prev = scored.get(cid)
                    if prev is None or sim > prev[0]:
                        scored[cid] = (sim, "semantic")

        ranked = sorted(scored.items(), key=lambda kv: (-kv[1][0], kv[0]))[:top_k]
        out[p.key] = tuple(
            CandidateNode(
                id=cid,
                name=catalog[cid][0],
                definition=catalog[cid][1],
                goal_context=catalog[cid][2],
                score=round(score, 4),
                match_kind=kind,  # type: ignore[arg-type]
            )
            for cid, (score, kind) in ranked
        )
    return out


def resolve_new_nodes(
    state: WikiState,
    pending: Sequence[PendingNode],
    *,
    llm: JsonLLM,
    goal: str,
    embedder: Embedder | None = None,
    exclude: Collection[str] = (),
    top_k: int = TOP_K_CANDIDATES,
    cosine_threshold: float = DISAMBIG_COSINE,
    language: Language = "zh",
) -> dict[str, DisambigDecision]:
    """Two-stage post-planning dedup: zero-LLM blocking + at most ONE batched micro-disambiguation.

    - Nodes with 0 blocking candidates are immediately accepted as `"new"` with ZERO LLM calls.
    - Nodes with >= 1 candidate are disambiguated together in a single `planner` call.
    """
    candidates = find_blocking_candidates(
        state,
        pending,
        embedder=embedder,
        exclude=exclude,
        top_k=top_k,
        cosine_threshold=cosine_threshold,
    )
    results: dict[str, DisambigDecision] = {}
    need_llm: list[tuple[PendingNode, tuple[CandidateNode, ...]]] = []
    for p in pending:
        cands = candidates.get(p.key, ())
        if not cands:
            results[p.key] = DisambigDecision(
                key=p.key, action="new", reason="no_blocking_candidates",
            )
        else:
            need_llm.append((p, cands))

    if need_llm:
        live_ids = set(state.names) | {n.id for n in state.graph.nodes}
        batch = disambiguate_batch(
            llm,
            goal=goal,
            items=need_llm,
            live_ids=live_ids,
            language=language,
        )
        results.update(batch)
    return results
