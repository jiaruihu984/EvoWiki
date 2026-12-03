import math
from types import SimpleNamespace

import pytest

from evowiki.retrieval.embed import (
    QWEN_SOURCE_PROMPT,
    Embedder,
    HashingEmbedder,
    QwenSourceEmbedder,
    embed_passages,
    embedder_from_env,
    source_embedder_from_env,
)


def _dot(a, b):
    return sum(x * y for x, y in zip(a, b, strict=True))


def test_hashing_embedder_is_deterministic_normalized_and_lexically_similar():
    e = HashingEmbedder()
    assert isinstance(e, Embedder) and e.dim == 384 and e.model_version == "hash-v1-d384"
    a, b, c, empty, zh = e.embed_documents(["principal component analysis of variance",
                                            "variance and principal components",
                                            "low rank adapters for transformers", "",
                                            "主成分分析"])
    assert e.embed_query("principal component analysis of variance") == a
    for v in (a, b, c, empty, zh):
        assert len(v) == 384 and math.isclose(math.sqrt(_dot(v, v)), 1.0, rel_tol=1e-9)
    assert _dot(a, b) > _dot(a, c)
    assert _dot(zh, e.embed_query("主成分")) > _dot(zh, e.embed_query("低秩"))
    assert HashingEmbedder(dim=16).dim == 16


def test_qwen_source_config_and_query_instruction(monkeypatch):
    shared = HashingEmbedder()
    assert source_embedder_from_env({}, shared) is shared
    with pytest.raises(ValueError, match="EVOWIKI_SOURCE_EMBEDDER"):
        source_embedder_from_env({"EVOWIKI_SOURCE_EMBEDDER": "other"}, shared)
    env = {"EVOWIKI_SOURCE_EMBEDDER": "qwen3"}
    qwen = source_embedder_from_env(env, shared)
    assert isinstance(qwen, QwenSourceEmbedder)
    assert qwen.dim == 1024 and qwen.model_version != shared.model_version
    assert source_embedder_from_env(env, shared) is qwen
    assert qwen.model_version.endswith("-heading-v3")
    assert qwen.passage_input("Methods", "Evidence") == "Methods\n\nEvidence"
    assert qwen.passage_input("", "Evidence") == "Evidence"

    seen = []

    def encode(texts, *, prompt, batch_size, normalize_embeddings, show_progress_bar):
        seen.append((texts, prompt))
        assert batch_size == 16 and normalize_embeddings and not show_progress_bar
        return SimpleNamespace(tolist=lambda: [[1.0] + [0.0] * 1023 for _ in texts])

    def tokenizer(text, *, add_special_tokens, verbose=True):
        return {"input_ids": [999] if add_special_tokens else list(range(len(text)))}

    monkeypatch.setattr(qwen, "_load", lambda: SimpleNamespace(encode=encode, tokenizer=tokenizer))
    assert qwen.embed_documents([]) == []
    assert len(qwen.embed_documents(["第一段", "第二段"])) == 2
    assert len(qwen.embed_query("第一段是什么")) == 1024
    assert seen == [(["第一段", "第二段"], ""), (["第一段是什么"], QWEN_SOURCE_PROMPT)]

    long = "甲" * 600 + "最后证据"
    pooled = []

    def pool_windows(model, tokenizer, documents, suffix, width):
        pooled.append((documents, suffix, width))
        return {i: [0.5] + [0.0] * 1023 for i in documents}

    monkeypatch.setattr(qwen, "_pool_windows", pool_windows)
    vectors, flags = qwen.embed_documents_with_windows(["普通段落", long])
    assert [vector[0] for vector in vectors] == [1.0, 0.5]
    assert flags == [False, True]
    assert pooled == [({1: list(range(len(long)))}, [999], 511)]


def test_embedder_from_env_is_multilingual_by_default():
    assert isinstance(embedder_from_env({"EVOWIKI_EMBEDDER": "hash"}), HashingEmbedder)
    default = embedder_from_env({})  # lazy: nothing is downloaded here
    assert default.id == "fastembed:sentence-transformers/paraphrase-multilingual-mpnet-base-v2"
    assert embedder_from_env({"EVOWIKI_EMBED_MODEL": "Qwen/Qwen3-Embedding-0.6B-Q"}).id \
        == "fastembed:Qwen/Qwen3-Embedding-0.6B-Q"


def test_embed_passages_adds_headings_only_for_passage_embedders(monkeypatch):
    plain = HashingEmbedder()
    assert embed_passages(plain, [("Methods", "Evidence")]) == (
        plain.embed_documents(["Evidence"]), [False])
    qwen = QwenSourceEmbedder()
    seen = []
    monkeypatch.setattr(qwen, "embed_documents_with_windows",
                        lambda texts: (seen.extend(texts) or [[0.0]], [True]))
    assert embed_passages(qwen, [("Methods", "Evidence")]) == ([[0.0]], [True])
    assert seen == ["Methods\n\nEvidence"]
