from evowiki.sources.search import bm25_rank, rrf_ids


def test_bm25_rank_scores_ids_and_drops_zero():
    docs = [("a", "矩阵乘法的定义"), ("b", "完全无关的句子"), ("c", "矩阵 乘法 例子")]
    out = bm25_rank(docs, "矩阵乘法", k=5)
    assert [i for i, _ in out][:2] in (["a", "c"], ["c", "a"])
    assert "b" not in [i for i, _ in out]


def test_rrf_ids_is_deterministic_on_ties():
    assert [i for i, _ in rrf_ids([["x", "y"], ["y", "x"]], k=2)] == ["x", "y"]


def test_lexical_top_k_breaks_cutoff_ties_by_id_even_when_input_order_changes():
    docs = [(f"p{i:03}", "矩阵") for i in reversed(range(100))]
    docs.append(("q", "无关"))
    assert [doc for doc, _ in bm25_rank(docs, "矩阵", k=3)] == ["p000", "p001", "p002"]
