from datetime import UTC, datetime

import pytest

from evowiki.retrieval.embed import HashingEmbedder
from evowiki.sources import store
from evowiki.sources.models import ChunkRow, SectionRow, SourceRow
from evowiki.sources.search import (
    SourceHit,
    bm25_hits,
    diagnose_search,
    lexical_sources,
    rrf,
    search_sources,
    tokenize,
    vector_hits,
)
from tests.runtime.helpers import make_user

NOW = datetime(2026, 10, 21, 9, 0, tzinfo=UTC)
EMB = HashingEmbedder()

S1 = ["矩阵的特征值满足特征方程。", "线性变换把向量映射到向量。", "行列式等于特征值的乘积。"]
S2 = ["谱定理说明对称矩阵可以正交对角化。", "Hermitian matrices have real eigenvalues."]


def _src(sid: str, user: str) -> SourceRow:
    return SourceRow(source_id=sid, user_id=user, kind="md", title=sid, sha256=sid, bytes=1,
                     pages=None, status="ready", error=None, unreadable_pages=(), toc_mode=None,
                     progress={}, origin=None, created_at=NOW, updated_at=NOW, deleted_at=None)


def _chunks(sid: str, texts: list[str]) -> list[ChunkRow]:
    return [ChunkRow(chunk_id=f"{sid}-c{i}", section_id=f"{sid}-sec", source_id=sid, ord=i,
                     page=i + 1, text=t) for i, t in enumerate(texts)]


def _seed(conn, sid: str, user: str, texts: list[str]) -> None:
    store.insert_source(conn, _src(sid, user), b"x", "text/markdown")
    store.replace_sections(conn, user, sid, [SectionRow(
        section_id=f"{sid}-sec", source_id=sid, parent_id=None, ord=0, depth=0, title="节",
        page_from=1, page_to=len(texts), text="\n".join(texts), tokens=10, summary=None,
        read_by="text")])
    chunks = _chunks(sid, texts)
    store.replace_chunks(conn, user, sid, chunks, EMB.embed_documents(texts), EMB)


@pytest.fixture
def seeded(pool):
    make_user(pool, "u1")
    make_user(pool, "u2")
    with pool.connection() as conn:
        _seed(conn, "s1", "u1", S1)
        _seed(conn, "s2", "u1", S2)
        conn.commit()
    return pool


def _hit(cid: str) -> SourceHit:
    return SourceHit(chunk_id=cid, source_id="s", section_id="x", page=None, text=cid, score=0.0)


def test_tokenize_mixed_text():
    toks = tokenize("特征值和Eigenvalue")
    assert "特征值" in toks and "eigenvalue" in toks
    assert "和" in toks  # single CJK characters are kept


def test_tokenize_drops_punctuation_and_space():
    toks = tokenize("矩阵 A ， 向量！ e.g.")
    assert toks and all(t.strip() and any(ch.isalnum() for ch in t) for t in toks)
    assert "a" in toks and "矩阵" in toks


def test_bm25_finds_rare_term():
    chunks = _chunks("s1", S1) + _chunks("s2", S2)
    hits = bm25_hits(chunks, "Hermitian", k=3)
    assert [h.chunk_id for h in hits] == ["s2-c1"]
    assert hits[0].score > 0 and hits[0].page == 2


def test_bm25_empty_inputs():
    assert bm25_hits([], "特征值", k=3) == []
    assert bm25_hits(_chunks("s1", S1), "！！", k=3) == []
    assert bm25_hits(_chunks("s1", S1), "毫不相干xyz", k=3) == []


def test_bm25_symbol_only_corpus_and_query():
    sym = _chunks("s9", ["∑ ≤ ∫", "（）", "→ ⊗"])
    assert bm25_hits(sym, "特征值", k=3) == []
    assert bm25_hits(sym, "∑", k=3) == []
    mixed = sym + _chunks("s8", ["特征值"])
    assert [h.chunk_id for h in bm25_hits(mixed, "特征值", k=3)] == ["s8-c0"]


def test_search_survives_symbol_only_chunks(pool):
    make_user(pool, "u1")
    texts = ["∑ ≤ ∫", "→ ⊗"]
    with pool.connection() as conn:
        _seed(conn, "s9", "u1", texts)
        conn.commit()
    hits = search_sources(pool, "u1", "特征值", embedder=EMB, k=5)
    assert hits == []  # symbol-only chunks fall below the cosine threshold


def test_vector_hits_skips_deleted_without_cascade(seeded):
    with seeded.connection() as conn:
        conn.execute("update source set deleted_at = %s where source_id = 's2'", (NOW,))
        hits = vector_hits(conn, "u1", EMB.embed_query(S2[1]), source_ids=None, k=8,
                           embedder=EMB)
        assert hits and all(h.source_id == "s1" for h in hits)
        assert vector_hits(conn, "u1", EMB.embed_query(S2[1]), source_ids=["s2"], k=8,
                           embedder=EMB) == []
        conn.rollback()


def test_vector_finds_exact_sentence(seeded):
    with seeded.connection() as conn:
        q = EMB.embed_query(S1[1])
        hits = vector_hits(conn, "u1", q, source_ids=None, k=3, embedder=EMB)
    assert hits[0].chunk_id == "s1-c1" and hits[0].text == S1[1]
    assert hits[0].score == pytest.approx(1.0, abs=1e-5)
    assert len(hits) == 3


def test_rrf_matches_hand_computation():
    a = [_hit("x"), _hit("y"), _hit("z")]
    b = [_hit("z"), _hit("x")]
    out = rrf([a, b], k=10, c=60)
    expected = {"x": 1 / 61 + 1 / 62, "y": 1 / 62, "z": 1 / 63 + 1 / 61}
    assert [h.chunk_id for h in out] == ["x", "z", "y"]
    for h in out:
        assert h.score == pytest.approx(expected[h.chunk_id])
    assert [h.chunk_id for h in rrf([a, b], k=2)] == ["x", "z"]


def test_rrf_ties_break_by_chunk_id():
    out = rrf([[_hit("b")], [_hit("a")]], k=5)
    assert [h.chunk_id for h in out] == ["a", "b"]


def test_search_sources_hybrid(seeded):
    hits = search_sources(seeded, "u1", "Hermitian eigenvalues", embedder=EMB, k=3)
    assert hits[0].chunk_id == "s2-c1"
    assert len({h.chunk_id for h in hits}) == len(hits) <= 3


def test_search_cache_reuses_index_and_invalidates_content(seeded, monkeypatch):
    from evowiki.sources import search

    search._lexical_cache.clear()
    search._source_tokens.clear()
    first = diagnose_search(seeded, "u1", "Hermitian", embedder=EMB)
    assert not first.diagnostics.cache_hit
    original = store.chunks_of

    def no_reload(*args):
        raise AssertionError("warm search loaded the entire corpus")

    monkeypatch.setattr(store, "chunks_of", no_reload)
    warm = diagnose_search(seeded, "u1", "Hermitian", embedder=EMB)
    assert warm.diagnostics.cache_hit
    assert warm.hits == first.hits
    monkeypatch.setattr(store, "chunks_of", original)
    with seeded.connection() as conn:
        conn.execute("update source_chunk set text = 'replacementword' where chunk_id = 's2-c1'")
        conn.commit()
    changed = diagnose_search(seeded, "u1", "replacementword", embedder=EMB)
    assert not changed.diagnostics.cache_hit
    assert changed.hits[0].text == "replacementword"
    assert changed.diagnostics.lexical_hits == 1




def test_lexical_cache_is_bounded_by_entry_count(seeded, monkeypatch):
    from evowiki.sources import search

    def scoped(sid):
        return diagnose_search(seeded, "u1", "特征值", embedder=EMB, source_ids=[sid])

    monkeypatch.setattr(search, "_lexical_cache", search._Lru(1))
    before = scoped("s1")
    assert scoped("s1").diagnostics.cache_hit
    assert not scoped("s2").diagnostics.cache_hit
    second = scoped("s1")
    assert not second.diagnostics.cache_hit and second.hits == before.hits


def test_another_subset_of_warm_sources_does_not_reload_them(seeded, monkeypatch):
    diagnose_search(seeded, "u1", "特征值", embedder=EMB)        # both sources, tokens cached

    def no_reload(*args):
        raise AssertionError("a subset of warm sources was reloaded")

    monkeypatch.setattr(store, "chunks_of", no_reload)
    hits = diagnose_search(seeded, "u1", "特征值", embedder=EMB, source_ids=["s1"]).hits
    assert hits and {h.source_id for h in hits} == {"s1"}


def test_empty_search_does_not_embed(pool):
    make_user(pool, "empty-search-user")

    class NoEmbedding:
        id, model_version, dim = "unused", "1", 1

        def embed_query(self, query):
            raise AssertionError("empty search called embedder")

    for query, ids in [("text", None), (" ", None), ("text", [])]:
        result = diagnose_search(pool, "empty-search-user", query,
                                 embedder=NoEmbedding(), source_ids=ids)
        assert result.hits == []
        assert result.diagnostics.chunk_count == 0


def test_search_version_rollback_and_vector_updates(seeded):
    first = diagnose_search(seeded, "u1", "Hermitian", embedder=EMB)
    assert first.hits
    with seeded.connection() as conn:
        before = conn.execute("select search_version from source where source_id='s2'").fetchone()["search_version"]
        conn.execute("update source_chunk set text='rolledbackword' where source_id='s2'")
        changed = conn.execute("select search_version from source where source_id='s2'").fetchone()["search_version"]
        assert changed != before
        conn.rollback()
        assert conn.execute("select search_version from source where source_id='s2'").fetchone()["search_version"] == before
        conn.execute("update source_chunk set embedding=embedding where source_id='s2'")
        assert conn.execute("select search_version from source where source_id='s2'").fetchone()["search_version"] == before
        conn.commit()
    after = diagnose_search(seeded, "u1", "Hermitian", embedder=EMB)
    assert after.hits == first.hits and after.diagnostics.cache_hit
    with seeded.connection() as conn:
        conn.execute("delete from source_chunk where source_id='s2'")
        conn.commit()
    deleted = diagnose_search(seeded, "u1", "Hermitian", embedder=EMB)
    assert not deleted.diagnostics.cache_hit
    assert all(h.source_id != "s2" for h in deleted.hits)


def test_source_ids_filter(seeded):
    hits = search_sources(seeded, "u1", "Hermitian eigenvalues", embedder=EMB,
                          source_ids=["s1"], k=8)
    assert hits == []
    hits = search_sources(seeded, "u1", S1[1], embedder=EMB, source_ids=["s1"], k=8)
    assert hits and {h.source_id for h in hits} == {"s1"}
    with seeded.connection() as conn:
        v = vector_hits(conn, "u1", EMB.embed_query(S2[1]), source_ids=["s1"], k=8,
                        embedder=EMB)
    assert {h.source_id for h in v} == {"s1"}


def test_other_user_sees_nothing(seeded):
    assert search_sources(seeded, "u2", "Hermitian eigenvalues", embedder=EMB) == []
    assert search_sources(seeded, "u2", "特征值", embedder=EMB, source_ids=["s1", "s2"]) == []


def test_deleted_source_not_found(seeded):
    with seeded.connection() as conn:
        store.soft_delete(conn, "u1", "s2", NOW)
        conn.commit()
    hits = search_sources(seeded, "u1", "Hermitian eigenvalues", embedder=EMB, k=8)
    assert hits == []
    hits = search_sources(seeded, "u1", S1[1], embedder=EMB, k=8)
    assert hits and all(h.source_id == "s1" for h in hits)
    assert search_sources(seeded, "u1", "Hermitian", embedder=EMB, source_ids=["s2"]) == []


def test_other_embedder_rows_ignored(seeded):
    other = HashingEmbedder(dim=128)
    with seeded.connection() as conn:
        assert vector_hits(conn, "u1", other.embed_query(S1[0]), source_ids=None, k=5,
                           embedder=other) == []


def test_chunks_without_vectors_are_found_by_bm25_then_by_vector(pool, monkeypatch):
    from evowiki.sources.search import search_sources, vector_hits
    make_user(pool, "u1")
    with pool.connection() as conn:
        store.insert_source(conn, _src("s3", "u1"), b"x", "text/markdown")
        store.replace_sections(conn, "u1", "s3", [SectionRow(
            section_id="s3-sec", source_id="s3", parent_id=None, ord=0, depth=0, title="节",
            page_from=1, page_to=3, text="\n".join(S1), tokens=10, summary=None,
            read_by="text")])
        store.put_chunks(conn, "u1", "s3", _chunks("s3", S1))      # no vectors yet
        assert vector_hits(conn, "u1", EMB.embed_query("特征值"), source_ids=None, k=5,
                           embedder=EMB) == []
    with monkeypatch.context() as m:
        m.setattr(EMB, "embed_query", lambda _: pytest.fail("No indexed vector in this scope"))
        hits = search_sources(pool, "u1", "特征方程", embedder=EMB)
    assert hits and hits[0].chunk_id == "s3-c0"
    with pool.connection() as conn:
        todo = store.unembedded_chunks(conn, "u1", "s3")
        assert [c.chunk_id for c in todo] == ["s3-c0", "s3-c1", "s3-c2"]
        store.set_chunk_embeddings(conn, "u1", "s3", [
            (c.chunk_id, v) for c, v in zip(todo, EMB.embed_documents(S1), strict=True)], EMB)
        assert store.unembedded_chunks(conn, "u1", "s3") == []
        got = vector_hits(conn, "u1", EMB.embed_query(S1[1]), source_ids=None, k=1,
                          embedder=EMB)
    assert [h.chunk_id for h in got] == ["s3-c1"]
    # The lexical cache stays warm across an embedding backfill.
    result = diagnose_search(pool, "u1", S1[1], embedder=EMB)
    assert result.diagnostics.cache_hit and result.diagnostics.vector_hits == 1


# --- tokenize once per call -------------------------------------------------------------------


def test_lexical_title_only_match_and_body_priority_controls(pool, monkeypatch):
    """a unique term only in a source or section title must match on the lexical path
    (no vector embedder needed), while body matches still rank ahead of title-only matches and
    unrelated terms return empty."""
    from dataclasses import replace

    make_user(pool, "u1")
    make_user(pool, "u2")
    with pool.connection() as conn:
        # s_title: "Photosynthesis" appears ONLY in source title, not in body
        store.insert_source(conn, replace(_src("s_title", "u1"), title="Photosynthesis"),
                            b"x", "text/markdown")
        store.replace_sections(conn, "u1", "s_title", [SectionRow(
            section_id="s_title-sec", source_id="s_title", parent_id=None, ord=0, depth=0,
            title="Overview", page_from=1, page_to=1,
            text="Plants convert sunlight into chemical energy.", tokens=10,
            summary=None, read_by="text")])
        store.put_chunks(conn, "u1", "s_title", [
            ChunkRow("s_title-c0", "s_title-sec", "s_title", 0, 1,
                     "Plants convert sunlight into chemical energy.")])

        # s_sec_title: "Chloroplast" appears ONLY in section heading (e.g. md heading stripped from text)
        store.insert_source(conn, replace(_src("s_sec", "u1"), title="Leaf Anatomy"),
                            b"x", "text/markdown")
        store.replace_sections(conn, "u1", "s_sec", [SectionRow(
            section_id="s_sec-sec", source_id="s_sec", parent_id=None, ord=0, depth=0,
            title="Chloroplast", page_from=1, page_to=1,
            text="Green organelle containing pigment membranes.", tokens=10,
            summary=None, read_by="text")])
        store.put_chunks(conn, "u1", "s_sec", [
            ChunkRow("s_sec-c0", "s_sec-sec", "s_sec", 0, 1,
                     "Green organelle containing pigment membranes.")])

        # s_body: strong body match for Photosynthesis, unrelated title
        store.insert_source(conn, replace(_src("s_body", "u1"), title="Biology Notes"),
                            b"x", "text/markdown")
        store.replace_sections(conn, "u1", "s_body", [SectionRow(
            section_id="s_body-sec", source_id="s_body", parent_id=None, ord=0, depth=0,
            title="Energy", page_from=1, page_to=1,
            text="Photosynthesis converts light energy. Photosynthesis drives plant growth.",
            tokens=12, summary=None, read_by="text")])
        store.put_chunks(conn, "u1", "s_body", [
            ChunkRow("s_body-c0", "s_body-sec", "s_body", 0, 1,
                     "Photosynthesis converts light energy. Photosynthesis drives plant growth.")])

        # s_other: completely unrelated
        store.insert_source(conn, replace(_src("s_other", "u1"), title="Chemistry Notes"),
                            b"x", "text/markdown")
        store.replace_sections(conn, "u1", "s_other", [SectionRow(
            section_id="s_other-sec", source_id="s_other", parent_id=None, ord=0, depth=0,
            title="Acids", page_from=1, page_to=1,
            text="Acids and bases react to form salt and water.", tokens=10,
            summary=None, read_by="text")])
        store.put_chunks(conn, "u1", "s_other", [
            ChunkRow("s_other-c0", "s_other-sec", "s_other", 0, 1,
                     "Acids and bases react to form salt and water.")])
        conn.commit()

    # 1. Title-only lexical match (no vector embedder)
    title_only = lexical_sources(pool, "u1", ["Photosynthesis"], source_ids=["s_title"])
    assert [h.source_id for h in title_only] == ["s_title"]
    assert title_only[0].chunk_id == "s_title-c0"

    # 2. Section-title-only lexical match (Markdown heading stripped from body)
    sec_only = lexical_sources(pool, "u1", ["Chloroplast"], source_ids=["s_sec"])
    assert [h.source_id for h in sec_only] == ["s_sec"]
    assert sec_only[0].section_id == "s_sec-sec"

    # 3. Controls: body match works; unrelated term returns empty
    assert [h.source_id for h in lexical_sources(pool, "u1", ["Plants"], source_ids=["s_title"])] == ["s_title"]
    assert lexical_sources(pool, "u1", ["QuantumMechanics"]) == []
    assert lexical_sources(pool, "u2", ["Photosynthesis"]) == []

    # 4. Ranking control: strong body match MUST rank ahead of title-only match, unrelated excluded
    both = lexical_sources(pool, "u1", ["Photosynthesis"])
    assert [h.source_id for h in both] == ["s_body", "s_title"]
    assert both[0].score > both[1].score > 0

    # 5. diagnose_search lexical path (no vectors, embed_query forbidden)
    with monkeypatch.context() as m:
        m.setattr(EMB, "embed_query", lambda _: pytest.fail("No indexed vector in this scope"))
        res_only = diagnose_search(pool, "u1", "Photosynthesis", embedder=EMB, source_ids=["s_title"])
        assert [h.source_id for h in res_only.hits] == ["s_title"]
        res_all = diagnose_search(pool, "u1", "Photosynthesis", embedder=EMB)
        assert [h.source_id for h in res_all.hits] == ["s_body", "s_title"]
        assert diagnose_search(pool, "u1", "QuantumMechanics", embedder=EMB).hits == []

    # 6. Title rename and soft-delete immediately reflect in lexical search
    with pool.connection() as conn:
        store.rename(conn, "u1", "s_title", "Botany Primer")
        conn.commit()
    assert lexical_sources(pool, "u1", ["Photosynthesis"], source_ids=["s_title"]) == []
    assert [h.source_id for h in lexical_sources(pool, "u1", ["Botany"], source_ids=["s_title"])] == ["s_title"]
    with pool.connection() as conn:
        store.soft_delete(conn, "u1", "s_title", NOW)
        conn.commit()
    assert lexical_sources(pool, "u1", ["Botany"], source_ids=["s_title"]) == []
