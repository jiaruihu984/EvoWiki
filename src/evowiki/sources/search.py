"""Hybrid retrieval over source chunks: exact pgvector cosine + in-process BM25 (bm25s over jieba
tokens), merged by reciprocal rank fusion. A small LRU keyed by the sources' search versions
avoids reloading and tokenizing unchanged material. Every query is scoped by user_id and skips deleted
sources."""

import heapq
import logging
import threading
import warnings
from collections import OrderedDict
from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from time import perf_counter

import bm25s
import numpy as np
import psycopg
from psycopg_pool import ConnectionPool

from evowiki.retrieval.embed import Embedder, PassageEmbedder
from evowiki.sources import store
from evowiki.sources.models import ChunkRow
from evowiki.store.db import fetch_all, fetch_one


@dataclass(frozen=True)
class SourceHit:
    chunk_id: str
    source_id: str
    section_id: str
    page: int | None
    text: str
    score: float


# --- tokenization ---------------------------------------------------------------------------

_jieba = None
_jieba_lock = threading.Lock()


def _get_jieba():
    """Lazy: loading the dictionary costs about a second, paid on the first search only."""
    global _jieba
    if _jieba is None:
        with _jieba_lock:
            if _jieba is None:
                with warnings.catch_warnings():  # jieba's regexes trip SyntaxWarning on 3.12+
                    warnings.simplefilter("ignore", SyntaxWarning)
                    import jieba

                jieba.setLogLevel(logging.WARNING)
                jieba.initialize()
                _jieba = jieba
    return _jieba


def tokenize(text: str) -> list[str]:
    """jieba words, lower-cased; punctuation and whitespace dropped, single CJK characters kept."""
    out = []
    for tok in _get_jieba().lcut(text):
        t = tok.strip().lower()
        # Math symbols (∑, ≤, ...) are dropped on purpose; the vector path covers them.
        if t and any(ch.isalnum() for ch in t):
            out.append(t)
    return out


# --- the two retrievers ---------------------------------------------------------------------

MIN_VECTOR_SCORE = 0.25


def vector_hits(conn: psycopg.Connection, user_id: str, query_vec: Sequence[float], *,
                source_ids: list[str] | None, k: int, embedder: Embedder) -> list[SourceHit]:
    """Exact cosine among chunks embedded by this same (embedder_id, model_version, dim).
    Chunks whose vectors are not in yet (the import adds them after the source is usable) are
    left to BM25."""
    if len(query_vec) != embedder.dim:
        raise ValueError(f"query vector has {len(query_vec)} dimensions, "
                         f"embedder declares {embedder.dim}")
    if k <= 0 or (source_ids is not None and not source_ids):
        return []
    q = np.asarray(query_vec, dtype=np.float32)
    rows = fetch_all(
        conn,
        "select c.chunk_id, c.source_id, c.section_id, c.page, c.text, "
        "1 - (c.embedding <=> %(q)s) as sim "
        "from source_chunk c join source s using (source_id) "
        "where s.user_id = %(uid)s and s.deleted_at is null "
        "and (%(sids)s::text[] is null or c.source_id = any(%(sids)s::text[])) "
        "and c.embedding is not null "
        "and c.embedder_id = %(eid)s and c.model_version = %(ver)s and c.dim = %(dim)s "
        "order by c.embedding <=> %(q)s, c.chunk_id limit %(k)s",
        {"q": q, "uid": user_id, "sids": source_ids, "eid": embedder.id,
         "ver": embedder.model_version, "dim": embedder.dim, "k": k})
    return [SourceHit(chunk_id=r["chunk_id"], source_id=r["source_id"],
                      section_id=r["section_id"], page=r["page"], text=r["text"],
                      score=float(r["sim"])) for r in rows]


def _index(corpus: list[list[str]]) -> bm25s.BM25 | None:
    if not any(corpus):  # bm25s cannot index a corpus with no tokens at all
        return None
    retriever = bm25s.BM25(method="lucene")
    retriever.index(corpus, show_progress=False)
    return retriever


def _top_positive(scores: np.ndarray, k: int, doc_id: Callable[[int], str]) -> list[int]:
    positive = np.flatnonzero(scores > 0)
    if k <= 0 or not positive.size:
        return []
    if positive.size > k:
        values = scores[positive]
        cutoff = np.partition(values, -k)[-k]
        higher = positive[values > cutoff].tolist()
        tied = positive[values == cutoff].tolist()
        order = higher + heapq.nsmallest(k - len(higher), tied, key=doc_id)
    else:
        order = positive.tolist()
    return sorted(order, key=lambda i: (-float(scores[i]), doc_id(i)))


def _chunk_hits(chunks: Sequence[ChunkRow], scores: np.ndarray, k: int) -> list[SourceHit]:
    order = _top_positive(scores, k, lambda i: chunks[i].chunk_id)
    return [SourceHit(chunk_id=chunks[i].chunk_id, source_id=chunks[i].source_id,
                      section_id=chunks[i].section_id, page=chunks[i].page, text=chunks[i].text,
            score=float(scores[i])) for i in order]


def _ranked(chunks: Sequence[ChunkRow], retriever: bm25s.BM25, q: list[str],
            k: int) -> list[SourceHit]:
    return _chunk_hits(chunks, retriever.get_scores(q), k)


def bm25_rank(docs: Sequence[tuple[str, str]], query: str, *, k: int) -> list[tuple[str, float]]:
    """BM25 over (id, text) pairs, built fresh; zero-score docs are not hits; ties by id."""
    q = tokenize(query)
    if not docs or not q or k <= 0:
        return []
    retriever = _index([tokenize(t) for _, t in docs])
    if retriever is None:
        return []
    scores = retriever.get_scores(q)
    order = _top_positive(scores, k, lambda i: docs[i][0])
    return [(docs[i][0], float(scores[i])) for i in order]


def bm25_hits(chunks: Sequence[ChunkRow], query: str, *, k: int) -> list[SourceHit]:
    """BM25 over the given chunks, built fresh. Chunks with zero score are not hits."""
    by_id = {c.chunk_id: c for c in chunks}
    return [SourceHit(chunk_id=i, source_id=by_id[i].source_id, section_id=by_id[i].section_id,
                      page=by_id[i].page, text=by_id[i].text, score=s)
            for i, s in bm25_rank([(c.chunk_id, c.text) for c in chunks], query, k=k)]


# --- fusion ---------------------------------------------------------------------------------

def rrf_ids(lists: Sequence[Sequence[str]], *, k: int, c: int = 60) -> list[tuple[str, float]]:
    """Reciprocal rank fusion: score = sum of 1/(c + rank), rank from 1.
    Ties break by id so the result is deterministic."""
    score: dict[str, float] = {}
    for ids in lists:
        for rank, i in enumerate(ids, start=1):
            score[i] = score.get(i, 0.0) + 1.0 / (c + rank)
    order = sorted(score, key=lambda i: (-score[i], i))
    return [(i, score[i]) for i in order[:k]]


def rrf(lists: Sequence[Sequence[SourceHit]], *, k: int, c: int = 60) -> list[SourceHit]:
    """`rrf_ids` by chunk_id; each hit keeps the first copy seen."""
    first: dict[str, SourceHit] = {}
    for hits in lists:
        for h in hits:
            first.setdefault(h.chunk_id, h)
    return [replace(first[i], score=s)
            for i, s in rrf_ids([[h.chunk_id for h in hits] for hits in lists], k=k, c=c)]


@dataclass(frozen=True)
class SearchDiagnostics:
    cache_hit: bool
    source_count: int
    chunk_count: int
    vector_hits: int
    lexical_hits: int
    elapsed_ms: float
    embedder_id: str
    model_version: str
    dim: int


@dataclass(frozen=True)
class SearchResult:
    hits: list[SourceHit]
    diagnostics: SearchDiagnostics


class _Lru:
    """A thread-safe LRU of at most `size` entries. No TTL: keys carry the sources' search
    versions (migrations 0123/0124), which every write to the corpus or its vectors advances."""

    def __init__(self, size: int):
        self._size = size
        self._entries: OrderedDict[tuple, object] = OrderedDict()
        self._lock = threading.Lock()

    def get(self, key: tuple):
        with self._lock:
            if key in self._entries:
                self._entries.move_to_end(key)
                return self._entries[key]
        return None

    def put(self, key: tuple, value) -> None:
        with self._lock:
            self._entries[key] = value
            self._entries.move_to_end(key)
            while len(self._entries) > self._size:
                self._entries.popitem(last=False)

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()


_lexical_cache = _Lru(8)          # scope + versions -> (chunks, BM25 index)
_source_tokens = _Lru(256)        # scope + one source + its version -> (chunks, tokens)
_complete_vector_cache = _Lru(8)  # scope + versions + vector space -> coverage counts
_RERANK_MAX_CHUNKS = 4096
_RERANK_MAX_TEXT_BYTES = 8 * 2**20


def _scope_key(conn: psycopg.Connection, user_id: str,
               source_ids: list[str] | None, *, vectors: bool = False
               ) -> tuple[list[str], tuple, dict[str, str]]:
    # The write-side statement triggers advance these versions transactionally. Warm
    # queries read only source metadata, never chunk bodies or fingerprints of the corpus.
    versions = fetch_all(conn,
        "select source_id, title, search_version, embedding_search_version from source "
        "where user_id = %s and deleted_at is null "
        "and (%s::text[] is null or source_id = any(%s)) order by source_id",
        (user_id, source_ids, source_ids))
    wanted = [r["source_id"] for r in versions]
    titles = {r["source_id"]: r["title"] for r in versions}
    scope = (conn.info.host, conn.info.port, conn.info.dbname, user_id)
    key = (scope, tuple(
        (r["source_id"], r["search_version"], r["embedding_search_version"] if vectors else 0)
        for r in versions))
    return wanted, key, titles


def _cached_corpus(conn: psycopg.Connection, user_id: str,
                   source_ids: list[str] | None, *, text_bytes_limit: int | None = None
                   ) -> tuple[list[str], list[ChunkRow], bm25s.BM25 | None, bool, dict[str, str]]:
    wanted, key, titles = _scope_key(conn, user_id, source_ids)
    if not wanted:
        return [], [], None, False, {}
    cached = _lexical_cache.get(key)
    if cached is not None:
        chunks, retriever = cached
        return wanted, chunks, retriever, True, titles
    if text_bytes_limit is not None:
        size = fetch_one(conn, "select coalesce(sum(octet_length(text)), 0) as bytes "
                         "from source_chunk where source_id = any(%s)", (wanted,))
        if size["bytes"] > text_bytes_limit:
            return wanted, [], None, False, titles
    # chunks and tokens are cached per source, so another subset of the same sources only
    # rebuilds the index (BM25 statistics are over the subset), not the DB read and jieba
    scope, versions = key
    parts = {sid: _source_tokens.get((scope, sid, version)) for sid, version, _ in versions}
    missing = [sid for sid, part in parts.items() if part is None]
    if missing:
        loaded: dict[str, list[ChunkRow]] = {sid: [] for sid in missing}
        for c in store.chunks_of(conn, user_id, missing):
            loaded[c.source_id].append(c)
        for sid, version, _ in versions:
            if sid in loaded:
                parts[sid] = (loaded[sid], [tokenize(c.text) for c in loaded[sid]])
                _source_tokens.put((scope, sid, version), parts[sid])
    chunks = [c for sid in wanted for c in parts[sid][0]]
    retriever = _index([t for sid in wanted for t in parts[sid][1]])
    _lexical_cache.put(key, (chunks, retriever))
    return wanted, chunks, retriever, False, titles


def _vector_coverage(conn: psycopg.Connection, user_id: str, source_ids: list[str] | None,
                     embedder: Embedder) -> tuple[int, int, int]:
    counts = fetch_one(
        conn, "select count(distinct s.source_id) as sources, count(c.chunk_id) as chunks,"
        " count(*) filter (where c.embedding is not null and c.embedder_id = %(eid)s"
        " and c.model_version = %(ver)s and c.dim = %(dim)s) as ready"
        " from source s left join source_chunk c using (source_id)"
        " where s.user_id = %(uid)s and s.deleted_at is null"
        " and (%(sids)s::text[] is null or s.source_id = any(%(sids)s))",
        {"eid": embedder.id, "ver": embedder.model_version, "dim": embedder.dim,
         "uid": user_id, "sids": source_ids},
    )
    return counts["sources"], counts["chunks"], counts["ready"]


def _cached_vector_coverage(conn: psycopg.Connection, user_id: str, source_ids: list[str] | None,
                            embedder: Embedder) -> tuple[int, int, int]:
    wanted, scope, _ = _scope_key(conn, user_id, source_ids, vectors=True)
    if not wanted:
        return 0, 0, 0
    key = (scope, embedder.id, embedder.model_version, embedder.dim)
    cached = _complete_vector_cache.get(key)
    if cached is not None:
        return cached
    counts = _vector_coverage(conn, user_id, wanted, embedder)
    _, total, ready = counts
    # Cache only completed scopes. Until coverage is complete every query can see
    # indexing progress. The key advances on both corpus and embedding metadata edits.
    if ready == total:
        _complete_vector_cache.put(key, counts)
    return counts


def _rerank_candidates(conn: psycopg.Connection, user_id: str, query: str, source_ids: list[str],
                       dense: list[SourceHit], embedder: PassageEmbedder
                       ) -> tuple[dict[str, SourceHit], dict[str, str], int, bool]:
    _, chunks, retriever, cache_hit, _ = _cached_corpus(
        conn, user_id, source_ids, text_bytes_limit=_RERANK_MAX_TEXT_BYTES)
    if not chunks:
        return {}, {}, 0, cache_hit
    tokens = tokenize(query)
    lexical = _ranked(chunks, retriever, tokens, 5) if tokens and retriever is not None else []
    positions = {chunk.chunk_id: i for i, chunk in enumerate(chunks)}
    neighbors = [chunks[j] for hit in dense[:3]
                 for j in (positions[hit.chunk_id] - 1, positions[hit.chunk_id] + 1)
                 if 0 <= j < len(chunks)]
    candidates = {hit.chunk_id: hit for hit in dense[:20]}
    for hit in lexical:
        candidates.setdefault(hit.chunk_id, hit)
    for chunk in neighbors:
        candidates.setdefault(chunk.chunk_id, SourceHit(chunk.chunk_id, chunk.source_id,
                                                         chunk.section_id, chunk.page, chunk.text, 0.0))
    pairs = list(dict.fromkeys((hit.source_id, hit.section_id) for hit in candidates.values()))
    titles = store.section_titles(conn, user_id, pairs)
    passages = {cid: embedder.passage_input(titles.get((hit.source_id, hit.section_id), ""),
                                            hit.text)
                for cid, hit in candidates.items()}
    return candidates, passages, len(lexical), cache_hit


def diagnose_search(pool: ConnectionPool, user_id: str, query: str, *, embedder: Embedder,
                    source_ids: list[str] | None = None, k: int = 8) -> SearchResult:
    """Run the production retrieval path and report actual work, without calling an LLM."""
    started = perf_counter()
    source_count = chunk_count = 0
    vec, lex = [], []
    cache_hit = dense_only = False
    reranker = None
    candidates: dict[str, SourceHit] = {}
    passages: dict[str, str] = {}
    candidate_lexical_hits = 0
    if k > 0 and any(ch.isalnum() for ch in query) and source_ids != []:
        depth = max(k * 3, 20)
        with pool.connection() as conn:
            # Keep the versions, cached content and vector results in one snapshot when
            # an importer or deletion commits concurrently.
            conn.execute("set transaction isolation level repeatable read")
            passage_embedder = isinstance(embedder, PassageEmbedder)
            ready = 0
            if passage_embedder:
                # While the index is still building, fuse with BM25 so pending chunks stay
                # visible; once it is complete, the passage vectors rank alone.
                source_count, chunk_count, ready = _cached_vector_coverage(
                    conn, user_id, source_ids, embedder)
                dense_only = ready == chunk_count
            if dense_only:
                if ready:
                    if (source_ids is not None and len(source_ids) == 1
                            and chunk_count <= _RERANK_MAX_CHUNKS):
                        from evowiki.retrieval.source_reranker import cached_source_reranker

                        reranker = cached_source_reranker(embedder)
                    vec = vector_hits(conn, user_id, embedder.embed_query(query),
                                      source_ids=source_ids,
                                      k=max(k, 20) if reranker is not None else k,
                                      embedder=embedder)
                    vec = [hit for hit in vec if hit.score >= MIN_VECTOR_SCORE]
                    if reranker is not None:
                        candidates, passages, candidate_lexical_hits, cache_hit = (
                            _rerank_candidates(conn, user_id, query, source_ids, vec, embedder))
            else:
                wanted, chunks, retriever, cache_hit, titles = _cached_corpus(
                    conn, user_id, source_ids)
                source_count, chunk_count = len(wanted), len(chunks)
                if chunks:
                    if not passage_embedder:
                        ready = conn.execute(
                            "select 1 from source_chunk where source_id = any(%s) "
                            "and embedding is not null and embedder_id = %s "
                            "and model_version = %s and dim = %s limit 1",
                            (wanted, embedder.id, embedder.model_version, embedder.dim),
                        ).fetchone() is not None
                    if ready:
                        vec = vector_hits(conn, user_id, embedder.embed_query(query),
                                          source_ids=wanted, k=depth, embedder=embedder)
                        vec = [hit for hit in vec if hit.score >= MIN_VECTOR_SCORE]
                    q = tokenize(query)
                    if q:
                        if retriever is not None:
                            lex = _ranked(chunks, retriever, q, depth)
                        lex = lex + _title_hits(
                            conn, user_id, wanted, titles, chunks,
                            phrases=[query], body_hits=lex, k=depth, phrase_mode=False)
    if dense_only:
        hits = vec[:k]
        if reranker is not None and passages:
            ranked = reranker.rank(query, passages, min(k, 5))
            selected = set(ranked)
            hits = ([candidates[cid] for cid in ranked]
                    + [h for h in vec if h.chunk_id not in selected])[:k]
    else:
        hits = rrf([vec, lex], k=k)
    return SearchResult(hits, SearchDiagnostics(
        cache_hit, source_count, chunk_count, len(vec), len(lex) + candidate_lexical_hits,
        round((perf_counter() - started) * 1000, 3), embedder.id,
        embedder.model_version, embedder.dim))


def search_sources(pool: ConnectionPool, user_id: str, query: str, *, embedder: Embedder,
                   source_ids: list[str] | None = None, k: int = 8) -> list[SourceHit]:
    """Hybrid search over this user's live sources (optionally only `source_ids`)."""
    return diagnose_search(pool, user_id, query, embedder=embedder,
                           source_ids=source_ids, k=k).hits


def phrase_matches(text: str, phrases: Sequence[str]) -> bool:
    """Whether `text` contains every token of at least one non-empty phrase."""
    have = set(tokenize(text))
    if not have:
        return False
    for phrase in phrases:
        need = set(tokenize(phrase))
        if need and need <= have:
            return True
    return False


def _phrase_scores(retriever: bm25s.BM25, n: int, phrases: Sequence[str]) -> np.ndarray:
    best = np.zeros(n)
    for phrase in phrases:
        q = tokenize(phrase)
        need = set(q)
        if not need:
            continue
        scores = retriever.get_scores(q)
        if len(need) > 1:
            # A Lucene BM25 posting has positive score exactly where its token appears.
            for token in need:
                scores[retriever.get_scores([token]) <= 0] = 0
        np.maximum(best, scores, out=best)
    return best


def _phrase_hits(chunks: Sequence[ChunkRow], retriever: bm25s.BM25,
                 phrases: Sequence[str], *, k: int) -> list[SourceHit]:
    return _chunk_hits(chunks, _phrase_scores(retriever, len(chunks), phrases), k)


def _title_hits(conn: psycopg.Connection, user_id: str, wanted: list[str],
                titles: dict[str, str], chunks: Sequence[ChunkRow], *,
                phrases: Sequence[str], body_hits: Sequence[SourceHit],
                k: int, phrase_mode: bool) -> list[SourceHit]:
    """Title-only lexical matches (source titles and section titles) for sources/sections not
    already matched in body chunks. Ranked strictly after `body_hits` so title-only matches never
    outrank stronger body matches."""
    remaining = k - len(body_hits)
    if remaining <= 0 or not wanted or not chunks:
        return []
    first_by_source: dict[str, ChunkRow] = {}
    first_by_section: dict[tuple[str, str], ChunkRow] = {}
    for c in chunks:
        first_by_source.setdefault(c.source_id, c)
        first_by_section.setdefault((c.source_id, c.section_id), c)
    body_chunks = {h.chunk_id for h in body_hits}
    body_sources = {h.source_id for h in body_hits}
    body_sections = {(h.source_id, h.section_id) for h in body_hits}
    candidates: list[tuple[ChunkRow, str]] = []
    for sid in wanted:
        if sid not in body_sources and sid in first_by_source:
            title = titles.get(sid, "").strip()
            if title and first_by_source[sid].chunk_id not in body_chunks:
                candidates.append((first_by_source[sid], title))
    sec_rows = fetch_all(
        conn,
        "select t.source_id, t.section_id, t.title from source_section t "
        "join source s using (source_id) "
        "where s.user_id = %s and s.deleted_at is null and t.source_id = any(%s) "
        "order by t.source_id, t.ord, t.section_id",
        (user_id, wanted))
    for r in sec_rows:
        key = (r["source_id"], r["section_id"])
        if key not in body_sections and key in first_by_section:
            stitle = (r["title"] or "").strip()
            if stitle and first_by_section[key].chunk_id not in body_chunks:
                candidates.append((first_by_section[key], stitle))
    if not candidates:
        return []
    retriever = _index([tokenize(t) for _, t in candidates])
    if retriever is None:
        return []
    if phrase_mode:
        scores = _phrase_scores(retriever, len(candidates), phrases)
    else:
        q = tokenize(phrases[0]) if phrases else []
        if not q:
            return []
        scores = retriever.get_scores(q)
    best_by_chunk: dict[str, tuple[ChunkRow, float]] = {}
    for (chunk, _), raw in zip(candidates, scores, strict=True):
        s = float(raw)
        if s <= 0:
            continue
        prev = best_by_chunk.get(chunk.chunk_id)
        if prev is None or s > prev[1]:
            best_by_chunk[chunk.chunk_id] = (chunk, s)
    if not best_by_chunk:
        return []
    ranked = sorted(best_by_chunk.values(), key=lambda x: (-x[1], x[0].chunk_id))[:remaining]
    if body_hits:
        min_body = min(h.score for h in body_hits)
        max_title = max(s for _, s in ranked)
        scale = (min_body * 0.5) / max_title if max_title > 0 else 0.0
        ranked = [(c, s * scale) for c, s in ranked]
    return [SourceHit(chunk_id=c.chunk_id, source_id=c.source_id, section_id=c.section_id,
                      page=c.page, text=c.text, score=s) for c, s in ranked]


def lexical_sources(pool: ConnectionPool, user_id: str, phrases: Sequence[str], *,
                    source_ids: list[str] | None = None, k: int = 20) -> list[SourceHit]:
    """`phrase_hits` over this user's live sources (optionally only `source_ids`), including
    source/section title-only matches ranked strictly after body matches."""
    if k <= 0 or not phrases or source_ids == []:
        return []
    with pool.connection() as conn:
        conn.execute("set transaction isolation level repeatable read")
        wanted, chunks, retriever, _, titles = _cached_corpus(conn, user_id, source_ids)
        body = [] if retriever is None else _phrase_hits(chunks, retriever, phrases, k=k)
        extra = _title_hits(conn, user_id, wanted, titles, chunks,
                            phrases=phrases, body_hits=body, k=k, phrase_mode=True)
    return body + extra
