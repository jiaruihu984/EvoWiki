import gc
import hashlib
import logging
import math
import os
import re
import threading
from collections.abc import Mapping, Sequence
from functools import cache
from itertools import batched, pairwise
from pathlib import Path
from typing import Protocol, runtime_checkable

_TOKEN = re.compile(r"[a-z0-9]+|[㐀-鿿]")  # ASCII words, single CJK characters
DEFAULT_EMBED_MODEL = "intfloat/multilingual-e5-small"
_SHARED_LOCK = threading.Lock()
_MODEL_REGISTRY = threading.Lock()

def _cache_dir() -> str:
    local = os.getenv("LOCALAPPDATA")
    default = Path(local) / "EvoWiki" / "fastembed" if local else Path.home() / ".cache" / "evowiki" / "fastembed"
    return os.environ.setdefault("FASTEMBED_CACHE_PATH", str(default))


_cache_dir()
ENV_PROVIDERS = "EVOWIKI_EMBED_PROVIDERS"     # unset / "cpu": CPU; "cuda": GPU, CPU when CUDA fails
ENV_GPU_MEM_MB = "EVOWIKI_EMBED_GPU_MEM_MB"   # optional cap of the CUDA arena (MB)
GPU_BATCH = 64                                # faster than fastembed's 256 on the GPU (measured)
QWEN_SOURCE_MODEL = "Qwen/Qwen3-Embedding-0.6B"
QWEN_SOURCE_REVISION = "97b0c614be4d77ee51c0cef4e5f07c00f9eb65b3"
QWEN_SOURCE_PROMPT = (
    "Instruct: Given a web search query, retrieve relevant passages that answer the query\nQuery:"
)

log = logging.getLogger("evowiki.retrieval.embed")


@runtime_checkable
class Embedder(Protocol):
    """Every vector is tagged with (id, model_version, dim); vectors of different tags are never
    compared (decision 11)."""

    id: str
    model_version: str
    dim: int

    def embed_documents(self, texts: Sequence[str]) -> list[list[float]]: ...

    def embed_query(self, text: str) -> list[float]: ...


@runtime_checkable
class PassageEmbedder(Embedder, Protocol):
    """A source-passage embedder: a passage is embedded under its section heading, and a long one
    is pooled over token windows (`windowed`). Once a search scope is fully indexed, its vectors
    rank alone, without BM25 fusion (QASPER: dense alone beat the fusion)."""

    def passage_input(self, heading: str, text: str) -> str: ...

    def embed_documents_with_windows(
            self, texts: Sequence[str]) -> tuple[list[list[float]], list[bool]]: ...


def embed_passages(embedder: Embedder, passages: Sequence[tuple[str, str]]
                   ) -> tuple[list[list[float]], list[bool]]:
    """Vectors for (heading, text) passages and whether each was pooled over several windows.
    A plain embedder embeds the text alone."""
    if isinstance(embedder, PassageEmbedder):
        return embedder.embed_documents_with_windows(
            [embedder.passage_input(h, t) for h, t in passages])
    return embedder.embed_documents([t for _, t in passages]), [False] * len(passages)


class HashingEmbedder:
    """Deterministic signed feature hashing (unigrams + bigrams), L2-normalized. Tests only."""

    id = "hash"

    def __init__(self, dim: int = 384):
        self.dim = dim
        self.model_version = f"hash-v1-d{dim}"

    def _one(self, text: str) -> list[float]:
        toks = _TOKEN.findall(text.lower())
        feats = [(t, 1.0) for t in toks] + [(f"{a} {b}", 0.5) for a, b in pairwise(toks)]
        v = [0.0] * self.dim
        for f, w in feats:
            h = int.from_bytes(hashlib.blake2b(f.encode(), digest_size=8).digest(), "big")
            v[h % self.dim] += w if (h >> 32) & 1 else -w
        n = math.sqrt(sum(x * x for x in v))
        if n == 0.0:
            v[0] = 1.0  # pgvector cosine distance is undefined for the zero vector
            return v
        return [x / n for x in v]

    def embed_documents(self, texts: Sequence[str]) -> list[list[float]]:
        return [self._one(t) for t in texts]

    def embed_query(self, text: str) -> list[float]:
        return self._one(text)


class FastEmbedEmbedder:
    """Local ONNX embeddings (optional extra `embed`); multilingual by default (decision 11).
    The model is downloaded once on first use. `model_version` and `dim` resolve lazily, without
    loading the model.

    `providers="cuda"` (extra `embed-gpu`, env EVOWIKI_EMBED_PROVIDERS=cuda) runs the session on
    the CUDA execution provider, batches of GPU_BATCH. ONNX Runtime falls back to the CPU silently
    when the CUDA libraries do not load (e.g. CUDA 12 wheels under onnxruntime-gpu 1.31), so the
    loaded session is checked; without CUDAExecutionProvider the embedder says so in the log and
    runs on the CPU from then on (slower, same vectors). On the GPU every call holds `evowiki.gpu.exclusive` (it evicts an idle
    local OCR worker first) and the session is dropped when another GPU user takes the card
    (`release_gpu`); it loads again on the next call. A query (`embed_query`, at search time)
    follows the same rule: while a local OCR read runs it waits for that page (~9 s); an idle,
    loaded OCR worker is stopped (~30 s to load again on its next page). Vectors match the CPU
    ones (cosine >= 0.9999996), so `model_version` (model name + dimension) depends on neither
    the device nor the fastembed version."""

    def __init__(self, model_name: str = DEFAULT_EMBED_MODEL, providers: str | None = None,
                 gpu_mem_mb: int | None = None):
        if providers not in (None, "cpu", "cuda"):
            raise ValueError(f"unknown {ENV_PROVIDERS}: {providers!r} (expected 'cuda' or 'cpu')")
        self.id = f"fastembed:{model_name}"
        self._name = model_name
        self.cache_dir = _cache_dir()
        self._load_lock = threading.Lock()
        self.on_gpu = providers == "cuda"
        self._gpu_mem_mb = gpu_mem_mb
        self._model = None
        self._version: str | None = None
        self._dim: int | None = None
        if self.on_gpu:
            from evowiki import gpu
            gpu.register(self)

    def _meta(self) -> None:
        if self._dim is None:
            import fastembed  # optional extra `embed` (or `embed-gpu`: same module)

            with _MODEL_REGISTRY:
                if self._dim is not None:
                    return
                models = fastembed.TextEmbedding.list_supported_models()
                spec = next((m for m in models if m["model"] == self._name), None)
                if spec is None and self._name == DEFAULT_EMBED_MODEL:
                    from fastembed.common.model_description import ModelSource, PoolingType

                    fastembed.TextEmbedding.add_custom_model(
                        model=self._name, pooling=PoolingType.MEAN, normalization=True,
                        sources=ModelSource(hf="Xenova/multilingual-e5-small"), dim=384)
                    dim = 384
                elif spec is None:
                    raise ValueError(f"Unsupported FastEmbed model: {self._name}")
                else:
                    dim = int(spec["dim"])
                self._version = f"{self._name}@d{dim}"
                self._dim = dim

    def _load(self):
        if self._model is None:
            with self._load_lock:
                return self._initialize()
        return self._model

    def _initialize(self):
        if self._model is None:
            import fastembed

            self._meta()
            if self.on_gpu:
                try:
                    self._model = self._load_cuda(fastembed)
                except Exception as exc:  # noqa: BLE001 - any CUDA failure means the CPU
                    log.warning("embedder %s: CUDA unavailable, running on the CPU (%s)",
                                self._name, exc)
                    self.on_gpu = False
            if self._model is None:
                self._model = fastembed.TextEmbedding(model_name=self._name, cache_dir=self.cache_dir)
        return self._model

    def _load_cuda(self, fastembed):
        import onnxruntime as ort

        if (not hasattr(ort, "preload_dlls")
                or "CUDAExecutionProvider" not in ort.get_available_providers()):
            raise RuntimeError(
                f"{ENV_PROVIDERS}=cuda but onnxruntime {ort.__version__} has no CUDA provider "
                "(install the `embed-gpu` extra; if the CPU package `onnxruntime` overwrote it: "
                "uv sync --extra embed-gpu --reinstall-package onnxruntime-gpu)")
        ort.preload_dlls()          # the CUDA / cuDNN DLLs of the nvidia-* wheels
        opts: dict[str, str] = {}
        if self._gpu_mem_mb:
            opts = {"gpu_mem_limit": str(self._gpu_mem_mb * 1024 * 1024),
                    "arena_extend_strategy": "kSameAsRequested"}
        model = fastembed.TextEmbedding(model_name=self._name, cache_dir=self.cache_dir,
                                        providers=[("CUDAExecutionProvider", opts)])
        active = model.model.model.get_providers()
        if "CUDAExecutionProvider" not in active:
            raise RuntimeError(
                f"{ENV_PROVIDERS}=cuda but the embedding session runs on {active}: the CUDA "
                "libraries did not load (onnxruntime-gpu 1.31 needs the CUDA 13 wheels of the "
                "`embed-gpu` extra)")
        log.info("embedder %s on the GPU (%s)", self._name, ", ".join(active))
        return model

    def check_gpu(self) -> None:
        """Service start: load the model once (a CUDA failure falls back to the CPU here, logged),
        then free the VRAM again. No-op on the CPU."""
        if self.on_gpu:
            from evowiki import gpu
            with gpu.exclusive(self):
                self._load()
                self.release_gpu()

    def release_gpu(self) -> None:
        """Drop the CUDA session (frees its VRAM); called under the GPU lock (`evowiki.gpu`)."""
        if self.on_gpu and self._model is not None:
            self._model = None
            gc.collect()
            log.info("embedder %s: GPU session released", self._name)

    @property
    def model_version(self) -> str:
        self._meta()
        return self._version

    @property
    def dim(self) -> int:
        self._meta()
        return self._dim

    def embed_documents(self, texts: Sequence[str]) -> list[list[float]]:
        if self._name == DEFAULT_EMBED_MODEL:
            texts = [f"passage: {text}" for text in texts]
        if not self.on_gpu:
            return [[float(x) for x in v] for v in self._load().passage_embed(list(texts))]
        from evowiki import gpu
        with gpu.exclusive(self):
            return [[float(x) for x in v]
                    for v in self._load().passage_embed(list(texts), batch_size=GPU_BATCH)]

    def embed_query(self, text: str) -> list[float]:
        if self._name == DEFAULT_EMBED_MODEL:
            text = f"query: {text}"
        if not self.on_gpu:
            return [float(x) for x in next(iter(self._load().query_embed([text])))]
        from evowiki import gpu
        with gpu.exclusive(self):
            return [float(x) for x in next(iter(self._load().query_embed([text])))]


_SHARED: dict[tuple[str, str | None, int | None], "FastEmbedEmbedder"] = {}


class QwenSourceEmbedder:
    """The opt-in, locally provisioned dense model for source retrieval."""

    id = f"sentence-transformers:{QWEN_SOURCE_MODEL}"
    dim = 1024
    max_tokens = 512
    model_version = f"{QWEN_SOURCE_REVISION}@d{dim}-tokens{max_tokens}-bf16-windowmean-heading-v3"
    device = "cuda"

    @staticmethod
    def passage_input(heading: str, text: str) -> str:
        return f"{heading}\n\n{text}" if heading else text

    def __init__(self) -> None:
        from evowiki import gpu

        self._model = None
        self.rerank_model = None
        gpu.register(self)

    def _load(self):
        if self._model is None:
            try:
                import torch
                from sentence_transformers import SentenceTransformer
            except ImportError as exc:
                raise RuntimeError("Qwen source search requires the embed-qwen extra") from exc
            if not torch.cuda.is_available() or not torch.cuda.is_bf16_supported(including_emulation=False):
                raise RuntimeError("Qwen source search requires an NVIDIA CUDA GPU with native BF16")
            try:
                model = SentenceTransformer(
                    QWEN_SOURCE_MODEL, revision=QWEN_SOURCE_REVISION, local_files_only=True,
                    device=self.device, model_kwargs={"dtype": torch.bfloat16},
                )
            except OSError as exc:
                raise RuntimeError(
                    f"Qwen source model is unavailable locally. Run hf download {QWEN_SOURCE_MODEL} "
                    f"--revision {QWEN_SOURCE_REVISION} before enabling source search."
                ) from exc
            if model.device.type != self.device:
                raise RuntimeError(f"Qwen source search expected CUDA, got {model.device}")
            model.max_seq_length = self.max_tokens
            model.eval()
            self._model = model
        return self._model

    @staticmethod
    def _encode(model, texts: Sequence[str], prompt: str) -> list[list[float]]:
        return model.encode(list(texts), prompt=prompt, batch_size=16,
                            normalize_embeddings=True, show_progress_bar=False).tolist()

    def embed_documents(self, texts: Sequence[str]) -> list[list[float]]:
        return self.embed_documents_with_windows(texts)[0]

    def embed_documents_with_windows(self, texts: Sequence[str]) -> tuple[list[list[float]], list[bool]]:
        """Keep one vector per source row while including every token of long passages."""
        if not texts:
            return [], []
        from evowiki import gpu

        with gpu.exclusive(self):
            model = self._load()
            tokenizer = model.tokenizer
            # The pinned tokenizer appends its end marker to the passage. Reserve the same
            # space in each window. Byte-level BPE cannot produce more tokens than bytes.
            suffix = tokenizer("", add_special_tokens=True)["input_ids"]
            width = self.max_tokens - len(suffix)
            long_tokens = {}
            for i, text in enumerate(texts):
                if len(text.encode("utf-8")) > width:
                    tokens = tokenizer(text, add_special_tokens=False, verbose=False)["input_ids"]
                    if len(tokens) > width:
                        long_tokens[i] = tokens
            short = [text for i, text in enumerate(texts) if i not in long_tokens]
            plain = iter(self._encode(model, short, "") if short else [])
            pooled = self._pool_windows(model, tokenizer, long_tokens, suffix, width) if long_tokens else {}
            vectors = [pooled[i] if i in long_tokens else next(plain) for i in range(len(texts))]
        return vectors, [i in long_tokens for i in range(len(texts))]

    @staticmethod
    def _pool_windows(model, tokenizer, documents: dict[int, list[int]], suffix: list[int],
                      width: int) -> dict[int, list[float]]:
        import torch

        # Passing token ids directly avoids corrupting UTF-8 characters split across windows
        # by converting a partial token back to text. Use the model's own pooling modules.
        windows = ((i, tokens[start:start + width] + suffix)
                   for i, tokens in documents.items() for start in range(0, len(tokens), width))
        with torch.inference_mode():
            totals = {i: torch.zeros(QwenSourceEmbedder.dim, device=model.device) for i in documents}
            for group in batched(windows, 16):
                batch = tokenizer.pad({"input_ids": [tokens for _, tokens in group]}, padding=True,
                                      return_tensors="pt").to(model.device)
                vectors = model(dict(batch))["sentence_embedding"].float()
                for (i, _), vector in zip(group, vectors, strict=True):
                    totals[i].add_(vector)
            return {i: torch.nn.functional.normalize(total, dim=0).tolist()
                    for i, total in totals.items()}

    def embed_query(self, text: str) -> list[float]:
        from evowiki import gpu

        with gpu.exclusive(self):
            return self._encode(self._load(), [text], QWEN_SOURCE_PROMPT)[0]

    def check_gpu(self) -> None:
        try:
            if len(self.embed_query("检索测试")) != self.dim:
                raise RuntimeError("Qwen source model returned an unexpected embedding dimension")
        finally:
            from evowiki import gpu

            with gpu.exclusive(self):
                self.release_gpu()

    def release_gpu(self) -> None:
        if self._model is not None or self.rerank_model is not None:
            import torch

            self._model = None
            self.rerank_model = None
            gc.collect()
            torch.cuda.empty_cache()


# The vector spaces whose passage vectors embed the section heading: renaming a section makes
# them stale.
HEADED_VECTOR_SPACES = ((QwenSourceEmbedder.id, QwenSourceEmbedder.model_version),)


@cache
def _shared_qwen_source() -> QwenSourceEmbedder:
    return QwenSourceEmbedder()


def source_embedder_from_env(env: Mapping[str, str], default: Embedder) -> Embedder:
    kind = env.get("EVOWIKI_SOURCE_EMBEDDER") or "shared"
    if kind == "shared":
        return default
    if kind == "qwen3":
        return _shared_qwen_source()
    raise ValueError(f"unknown EVOWIKI_SOURCE_EMBEDDER: {kind!r} (expected 'shared' or 'qwen3')")


def embedder_from_env(env: Mapping[str, str] = os.environ) -> Embedder:
    """The embedder the environment names. One FastEmbedEmbedder per configuration per process
    (the service, the curator's candidate search and the CLI share it): one model load, and on the
    GPU one session and one `evowiki.gpu` tenant instead of several that evict each other."""
    kind = env.get("EVOWIKI_EMBEDDER", "fastembed")
    if kind == "hash":
        return HashingEmbedder()
    if kind == "fastembed":
        mem = env.get(ENV_GPU_MEM_MB) or None
        if mem is not None and not (mem.isdigit() and int(mem) > 0):
            raise ValueError(f"{ENV_GPU_MEM_MB} must be a positive number of MB, not {mem!r}")
        key = (env.get("EVOWIKI_EMBED_MODEL", DEFAULT_EMBED_MODEL),
               env.get(ENV_PROVIDERS) or None, int(mem) if mem else None)
        with _SHARED_LOCK:
            if key not in _SHARED:
                _SHARED[key] = FastEmbedEmbedder(key[0], providers=key[1], gpu_mem_mb=key[2])
            return _SHARED[key]
    raise ValueError(f"unknown EVOWIKI_EMBEDDER: {kind!r} (expected 'fastembed' or 'hash')")
