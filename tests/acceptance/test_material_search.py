"""Import and retrieve actual textbook pages through the production HTTP routes.

The service uses Postgres and the real parser/indexer; only embeddings are deterministic.
"""

from contextlib import contextmanager
from dataclasses import replace
from io import BytesIO

from reportlab.pdfgen import canvas

from evowiki.retrieval.embed import HashingEmbedder, QwenSourceEmbedder
from evowiki.sources import search, store
from evowiki.sources.models import ChunkRow
from evowiki.sources.reembed import reembed_stale
from tests.service.conftest import H, client, parse_sse, services, signup  # noqa: F401


def _textbook(marker: str) -> bytes:
    output = BytesIO()
    pdf = canvas.Canvas(output)
    pdf.setTitle("Linear algebra")
    for page, (title, body) in enumerate([
        ("1 Vectors", "Vectors have coordinates and addition is defined coordinate by coordinate."),
        ("2 Eigenvalues", f"{marker} is the distinctive eigenvalue example in this edition."),
    ], start=1):
        key = f"chapter-{page}"
        pdf.bookmarkPage(key)
        pdf.addOutlineEntry(title, key, level=0)
        pdf.drawString(60, 780, title)
        for line in range(8):
            pdf.drawString(60, 740 - line * 20, body)
        pdf.showPage()
    pdf.save()
    return output.getvalue()


def _upload(http, uid: str, body: bytes) -> dict:
    response = http.post("/wiki/sources", headers=H(uid),
                           files={"file": ("线性代数教材.pdf", body, "application/pdf")})
    assert response.status_code == 201, response.text
    source = response.json()
    progress = http.get(f"/wiki/sources/{source['id']}/progress", headers=H(uid))
    assert progress.status_code == 200, progress.text
    events = parse_sse(progress.text)
    assert events[-1][0] == "done" and events[-1][1]["status"] == "ready", events
    detail = http.get(f"/wiki/sources/{source['id']}", headers=H(uid))
    assert detail.status_code == 200, detail.text
    return detail.json()


def _search(http, uid: str, query: str, **scope) -> dict:
    response = http.post("/wiki/sources/search", headers=H(uid),
                           json={"query": query, "k": 20, **scope})
    assert response.status_code == 200, response.text
    return response.json()


def test_import_search_delete_and_reimport_textbook_without_stale_passages(client):  # noqa: F811
    for uid in ("reader", "other-reader"):
        signup(client, uid)
    old_word, new_word = "SpectralOldEdition", "SpectralNewEdition"
    old_pdf = _textbook(old_word)
    old = _upload(client, "reader", old_pdf)
    other = _upload(client, "other-reader", old_pdf)
    # Same owner and same filename, with unrelated contents, must not redirect citations.
    decoy = _upload(client, "reader", _textbook("UnrelatedEdition"))
    assert len({old["id"], other["id"], decoy["id"]}) == 3

    found = _search(client, "reader", old_word)
    best = found["hits"][0]
    section = next(s for s in old["sections"] if s["title"] == "2 Eigenvalues")
    assert best["source_id"] == old["id"]
    assert best["section_id"] == section["id"]
    assert best["page"] == 2 and old_word in best["text"]
    assert other["id"] not in {hit["source_id"] for hit in found["hits"]}
    assert _search(client, "other-reader", old_word,
                   source_ids=[old["id"]])["hits"] == []

    # Searching above warms both retrieval paths before deleting and importing a new edition.
    assert client.delete(f"/wiki/sources/{old['id']}", headers=H("other-reader")).status_code == 404
    assert client.delete(f"/wiki/sources/{old['id']}", headers=H("reader")).status_code == 204
    assert _search(client, "reader", old_word, source_ids=[old["id"]])["hits"] == []
    replacement = _upload(client, "reader", _textbook(new_word))
    assert replacement["id"] != old["id"]
    current = _search(client, "reader", new_word)["hits"]
    assert current[0]["source_id"] == replacement["id"]
    assert current[0]["page"] == 2 and new_word in current[0]["text"]
    for hit in _search(client, "reader", old_word)["hits"]:
        assert hit["source_id"] not in {old["id"], other["id"]}
        assert old_word not in hit["text"]
    # Deletion was local to the owner: the other reader's copy remains searchable.
    assert _search(client, "other-reader", old_word)["hits"][0]["source_id"] == other["id"]


def test_qwen_index_change_keeps_source_identity_and_searchable_chunks(client, monkeypatch):  # noqa: F811
    svc = client.app.state.services
    signup(client, "reader")
    signup(client, "other")
    marker = "DistinctEigenvalueEdition"
    source = _upload(client, "reader", _textbook(marker))
    other = _upload(client, "other", _textbook(marker))
    original = _search(client, "reader", marker)["hits"][0]
    source_id = source["id"]
    with svc.pool.connection() as conn:
        raw_file = store.get_file(conn, "reader", source_id)

    class MockQwen(QwenSourceEmbedder):
        fake = HashingEmbedder(dim=QwenSourceEmbedder.dim)
        query_calls = 0

        def embed_documents(self, texts):
            return self.fake.embed_documents(texts)

        def embed_documents_with_windows(self, texts):
            return self.embed_documents(texts), [False] * len(texts)

        def embed_query(self, text):
            self.query_calls += 1
            return self.fake.embed_query(text)

    qwen = MockQwen()
    monkeypatch.setattr(svc, "source_embedder", qwen)
    stale = _search(client, "reader", marker)["diagnostics"]
    assert stale["vector_hits"] == qwen.query_calls == 0
    assert stale["lexical_hits"] > 0
    assert _search(client, "reader", marker, source_ids=[other["id"]])["hits"] == []
    assert qwen.query_calls == 0

    with svc.pool.connection() as conn:
        store.set_chunk_embeddings(conn, "reader", source_id,
                                   [(original["chunk_id"], qwen.embed_documents([original["text"]])[0])],
                                   qwen)
    partial = _search(client, "reader", marker)
    assert partial["diagnostics"]["vector_hits"] == 1
    assert partial["diagnostics"]["lexical_hits"] > 0
    assert partial["hits"][0]["chunk_id"] == original["chunk_id"]

    assert reembed_stale(svc.pool, qwen) > 0
    assert reembed_stale(svc.pool, qwen) == 0
    coverage = search._vector_coverage
    coverage_checks = []

    def count_coverage(*args):
        coverage_checks.append(True)
        return coverage(*args)

    monkeypatch.setattr(search, "_vector_coverage", count_coverage)
    dense = _search(client, "reader", marker)
    assert dense["diagnostics"]["embedder_id"] == qwen.id
    assert dense["diagnostics"]["vector_hits"] > 0
    assert dense["diagnostics"]["lexical_hits"] == 0
    assert _search(client, "reader", marker)["hits"] == dense["hits"]
    assert len(coverage_checks) == 1
    with svc.pool.connection() as conn:
        conn.execute("update source_chunk set model_version='rolled-back' where chunk_id=%s",
                     (original["chunk_id"],))
        conn.rollback()
    assert _search(client, "reader", marker)["diagnostics"]["lexical_hits"] == 0
    assert len(coverage_checks) == 1
    with svc.pool.connection() as conn:
        store.set_chunk_embeddings(conn, "reader", source_id,
                                   [(original["chunk_id"], [1.0] + [0.0] * 1023)], qwen,
                                   windowed={original["chunk_id"]})
    assert _search(client, "reader", marker)["diagnostics"]["lexical_hits"] == 0
    assert len(coverage_checks) == 2
    with svc.pool.connection() as conn:
        conn.execute("update source_chunk set embedder_id=null,model_version=null,dim=null,"
                     "embedding=null where chunk_id=%s", (original["chunk_id"],))
    assert _search(client, "reader", marker)["diagnostics"]["vector_hits"] == len(dense["hits"]) - 1
    assert len(coverage_checks) == 3
    assert all(h["source_id"] == source_id for h in dense["hits"])
    best = dense["hits"][0]
    assert (best["chunk_id"], best["section_id"], best["page"], best["text"]) == (
        original["chunk_id"], original["section_id"], original["page"], original["text"])
    with svc.pool.connection() as conn:
        assert store.get_file(conn, "reader", source_id) == raw_file
        assert store.unembedded_sections(conn, "reader", source_id, qwen) == []


def test_qwen_heading_updates_only_its_section_and_keeps_citations(client, monkeypatch):  # noqa: F811
    svc = client.app.state.services
    signup(client, "reader")
    marker = "OriginalRawEvidence"
    source = _upload(client, "reader", _textbook(marker))
    sid = source["id"]
    expected_section = next(sec for sec in source["sections"] if sec["title"] == "2 Eigenvalues")
    section_id = expected_section["id"]

    class HeadingFixture(QwenSourceEmbedder):
        fake = HashingEmbedder(dim=QwenSourceEmbedder.dim)

        def __init__(self):
            super().__init__()
            self.passages = []

        def embed_documents(self, texts):
            return self.fake.embed_documents(texts)

        def embed_documents_with_windows(self, texts):
            self.passages.extend(texts)
            return self.fake.embed_documents(texts), [False] * len(texts)

        def embed_query(self, text):
            return self.fake.embed_query(text)

    qwen = HeadingFixture()
    monkeypatch.setattr(svc, "source_embedder", qwen)
    with svc.pool.connection() as conn:
        chunks = store.chunks_of(conn, "reader", [sid])
        original_file = store.get_file(conn, "reader", sid)
    assert reembed_stale(svc.pool, qwen) == len(chunks)
    assert any(p.startswith("2 Eigenvalues\n\n") and marker in p for p in qwen.passages)
    qwen.passages.clear()
    title = "新章节标题"
    url = f"/wiki/sources/{sid}/sections"
    edited = client.patch(url, headers=H("reader"), json=[{"id": section_id, "title": title}])
    assert edited.status_code == 200, edited.text
    assert qwen.passages == [f"{title}\n\n{c.text}" for c in chunks if c.section_id == section_id]
    qwen.passages.clear()
    repeated = client.patch(url, headers=H("reader"), json=[{"id": section_id, "title": title}])
    assert repeated.status_code == 200 and not qwen.passages

    hits = _search(client, "reader", marker)["hits"]
    found = next(hit for hit in hits if marker in hit["text"])
    chunk = next(c for c in chunks if c.chunk_id == found["chunk_id"])
    assert (found["section_id"], found["page"], found["text"]) == (section_id, 2, chunk.text)
    with svc.pool.connection() as conn:
        assert store.get_file(conn, "reader", sid) == original_file
        assert store.unembedded_chunks(conn, "reader", sid, qwen) == []
        assert store.unembedded_sections(conn, "reader", sid, qwen) == []
        # A same-generation heading change must fence the stale vector even if body is identical.
        assert store.set_chunk_embeddings(
            conn, "reader", sid, [(chunk.chunk_id, qwen.embed_documents([chunk.text])[0])], qwen,
            expected={chunk.chunk_id: chunk.text},
            expected_headings={chunk.chunk_id: "2 Eigenvalues"},
        ) == 0


def test_replacing_imported_chunks_refreshes_warm_search_without_changing_source(client):  # noqa: F811
    signup(client, "reader")
    source = _upload(client, "reader", _textbook("ObsoleteSpectralPassage"))
    scope = {"source_ids": [source["id"]]}
    old = _search(client, "reader", "ObsoleteSpectralPassage", **scope)["hits"][0]
    assert "ObsoleteSpectralPassage" in old["text"]
    assert _search(client, "reader", "ObsoleteSpectralPassage", **scope)["diagnostics"]["cache_hit"]

    # This is the indexer's production replacement operation. Keep the chunk ID and count
    # unchanged so the check detects caches that only notice added or removed IDs.
    text = "RevisedSpectralPassage explains the corrected eigenvalue example."
    svc = client.app.state.services
    with svc.pool.connection() as conn:
        chunks = store.chunks_of(conn, "reader", [source["id"]])
        revised_chunks = [replace(chunk, text=text) if chunk.chunk_id == old["chunk_id"] else chunk
                          for chunk in chunks]
        store.replace_chunks(conn, "reader", source["id"], revised_chunks,
                             svc.embedder.embed_documents([chunk.text for chunk in revised_chunks]),
                             svc.embedder)

    revised = _search(client, "reader", "RevisedSpectralPassage", **scope)
    assert revised["diagnostics"]["cache_hit"] is False
    assert revised["hits"][0]["text"] == text
    assert revised["hits"][0]["chunk_id"] == old["chunk_id"]
    assert revised["hits"][0]["section_id"] == old["section_id"]
    assert not any("ObsoleteSpectralPassage" in h["text"]
                   for h in _search(client, "reader", "ObsoleteSpectralPassage", **scope)["hits"])
    assert revised["hits"][0]["page"] == 2
    assert all("ObsoleteSpectralPassage" not in hit["text"]
               for hit in _search(client, "reader", "ObsoleteSpectralPassage", **scope)["hits"])


def test_qwen_scoped_reranking_uses_bounded_live_passages_after_releasing_pg(client, monkeypatch):  # noqa: F811
    from evowiki.retrieval import source_reranker

    svc = client.app.state.services
    signup(client, "reader")
    signup(client, "outsider")
    source = _upload(client, "reader", _textbook("Original"))
    sid = source["id"]
    section = source["sections"][0]
    qwen = QwenSourceEmbedder()
    dense_vector = [1.0] + [0.0] * 1023
    weak_vector = [0.0, 1.0] + [0.0] * 1022
    monkeypatch.setattr(qwen, "embed_query", lambda _: dense_vector)
    monkeypatch.setattr(svc, "source_embedder", qwen)
    query = "rerankkeyword"
    dense_positions = set(range(0, 60, 3))
    chunks = [ChunkRow(f"passage-{i:03}", section["id"], sid, i, 1,
                       f"{query if 60 <= i < 65 else 'evidence'} paragraph {i}") for i in range(80)]
    with svc.pool.connection() as conn:
        store.replace_chunks(conn, "reader", sid, chunks,
                             [dense_vector if c.ord in dense_positions else weak_vector for c in chunks], qwen)

    connection = svc.pool.connection
    checked_out = 0

    @contextmanager
    def observe_connection(*args, **kwargs):
        nonlocal checked_out
        with connection(*args, **kwargs) as conn:
            checked_out += 1
            try:
                yield conn
            finally:
                checked_out -= 1

    monkeypatch.setattr(svc.pool, "connection", observe_connection)
    dense_ids = [chunks[i].chunk_id for i in sorted(dense_positions)]
    expected = [*dense_ids, *(chunks[i].chunk_id for i in range(60, 65)),
                *(chunks[i].chunk_id for i in (1, 2, 4, 5, 7))]
    ranked = [chunks[i].chunk_id for i in (60, 7, 3, 0, 63)]
    calls = []

    class Reranker:
        def rank(self, question, passages, k):
            assert checked_out == 0
            assert question == query and k == 5
            assert list(passages) == expected
            assert passages[chunks[60].chunk_id] == f"{section['title']}\n\n{chunks[60].text}"
            calls.append(question)
            return ranked

    monkeypatch.setattr(source_reranker, "cached_source_reranker", lambda _: Reranker())
    scoped = _search(client, "reader", query, source_ids=[sid])
    assert [hit["chunk_id"] for hit in scoped["hits"][:5]] == ranked
    assert scoped["hits"][0]["text"] == chunks[60].text
    assert len(scoped["hits"]) == 20 and scoped["diagnostics"]["lexical_hits"] == 5
    assert _search(client, "reader", query, source_ids=[sid])["diagnostics"]["cache_hit"]
    assert _search(client, "outsider", query, source_ids=[sid])["hits"] == []
    assert _search(client, "reader", query)["hits"][0]["chunk_id"] == dense_ids[0]
    assert _search(client, "reader", query, source_ids=[sid, "another"])["hits"][0]["chunk_id"] == dense_ids[0]
    monkeypatch.setattr(search, "_RERANK_MAX_CHUNKS", len(chunks) - 1)
    assert _search(client, "reader", query, source_ids=[sid])["hits"][0]["chunk_id"] == dense_ids[0]
    monkeypatch.setattr(search, "_RERANK_MAX_CHUNKS", len(chunks))
    monkeypatch.setattr(source_reranker, "cached_source_reranker", lambda _: None)
    assert _search(client, "reader", query, source_ids=[sid])["hits"][0]["chunk_id"] == dense_ids[0]
    assert calls == [query, query]
