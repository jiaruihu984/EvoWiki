from contextlib import contextmanager
from types import SimpleNamespace

import pytest

from evowiki.retrieval import source_reranker


def test_reranker_is_off_unless_the_experimental_flag_is_set(monkeypatch, tmp_path):
    monkeypatch.setattr(source_reranker, "_snapshot", lambda: tmp_path)
    monkeypatch.delenv(source_reranker.ENV_FLAG, raising=False)
    assert source_reranker.cached_source_reranker(SimpleNamespace()) is None
    monkeypatch.setenv(source_reranker.ENV_FLAG, "1")
    assert source_reranker.cached_source_reranker(SimpleNamespace()) is not None
    monkeypatch.setattr(source_reranker, "_snapshot", lambda: None)
    with pytest.raises(RuntimeError, match=source_reranker.ENV_FLAG):
        source_reranker.cached_source_reranker(SimpleNamespace())


def test_rank_orders_by_cross_encoder_score_under_embedding_owner(monkeypatch, tmp_path):
    calls = []

    def predict(pairs, **kwargs):
        calls.append((pairs, kwargs))
        return [0.1, 0.9, 0.8]

    owner = SimpleNamespace(rerank_model=SimpleNamespace(predict=predict))

    @contextmanager
    def exclusive(tenant):
        assert tenant is owner
        yield

    monkeypatch.setattr(source_reranker.gpu, "exclusive", exclusive)
    reranker = source_reranker.SourceReranker(owner, tmp_path)
    passages = {"a": "Methods\n\nA", "b": "Results\n\nB", "c": "Discussion\n\nC"}
    assert reranker.rank("which?", passages, 2) == ["b", "c"]
    assert calls == [([("which?", p) for p in passages.values()],
                      {"batch_size": 16, "prompt_name": "query", "show_progress_bar": False})]
