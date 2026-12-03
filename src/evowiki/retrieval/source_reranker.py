"""Experimental second-stage ranking for a single, fully indexed source. Off unless
EVOWIKI_EXPERIMENTAL_SOURCE_RERANKER=1: it showed no established gain over the heading-aware
dense ranking and regressed on the holdout set."""

import os
from functools import cache
from pathlib import Path

from evowiki import gpu
from evowiki.retrieval.embed import QwenSourceEmbedder

ENV_FLAG = "EVOWIKI_EXPERIMENTAL_SOURCE_RERANKER"
MODEL = "Qwen/Qwen3-Reranker-0.6B"
REVISION = "e61197ed45024b0ed8a2d74b80b4d909f1255473"


@cache
def _snapshot() -> Path | None:
    from huggingface_hub import try_to_load_from_cache

    weights = try_to_load_from_cache(MODEL, "model.safetensors", revision=REVISION)
    if not isinstance(weights, str):
        return None
    directory = Path(weights).parent
    required = ("model.safetensors", "config.json", "modules.json", "1_LogitScore/config.json",
                "config_sentence_transformers.json", "chat_template.jinja", "tokenizer.json",
                "tokenizer_config.json")
    return directory if all((directory / name).is_file() for name in required) else None


class SourceReranker:
    def __init__(self, owner: QwenSourceEmbedder, directory: Path):
        self.owner = owner
        self.directory = directory

    def rank(self, query: str, passages: dict[str, str], k: int) -> list[str]:
        """The k passage ids the cross-encoder scores highest; ties by id."""
        if not passages or k <= 0:
            return []
        ids = list(passages)
        with gpu.exclusive(self.owner):
            # Keep the two small retrieval models together between queries. The
            # existing GPU coordinator evicts both before document layout work.
            if self.owner.rerank_model is None:
                import torch
                from sentence_transformers import CrossEncoder

                self.owner.rerank_model = CrossEncoder(
                    str(self.directory), device=self.owner.device, max_length=512,
                    model_kwargs={"dtype": torch.bfloat16}, local_files_only=True,
                )
            scores = self.owner.rerank_model.predict(
                [(query, passages[key]) for key in ids], batch_size=16,
                prompt_name="query", show_progress_bar=False,
            )
        by_id = dict(zip(ids, map(float, scores), strict=True))
        return sorted(ids, key=lambda key: (-by_id[key], key))[:k]


def cached_source_reranker(owner: QwenSourceEmbedder) -> SourceReranker | None:
    """The reranker when the experimental flag is on; the flag without the cached weights is an
    error, never a silent fallback."""
    if os.environ.get(ENV_FLAG) != "1":
        return None
    directory = _snapshot()
    if directory is None:
        raise RuntimeError(f"{ENV_FLAG}=1 but {MODEL}@{REVISION} is not in the local model cache")
    return SourceReranker(owner, directory)
