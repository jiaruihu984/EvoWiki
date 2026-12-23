"""Each configured provider's current chat models, priced from LiteLLM's open price list.

At `serve` start the last discovered file serves at once and a background thread refreshes it
(startup never waits on the network; the refreshed file applies from the next start): every
configured provider's model list (its own `/models` endpoint, the server's key), kept when
LiteLLM's `model_prices_and_context_window.json` prices it as a chat model that is not
deprecated. The result (names per provider, prices, vision hints) is written to
`.evowiki-run/cache/live-models.json`; `catalog.model_specs` and the service's price table read it
through `EVOWIKI_LIVE_MODELS_FILE`. A provider whose list fails keeps the built-in catalog
(logged); the price list is cached for a day and its last good copy is reused offline.
`prices.toml` and `EVOWIKI_PRICES_FILE` still win over LiteLLM for any model they price."""

import json
import logging
import os
import tempfile
import threading
import time
from collections.abc import Callable, Mapping
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, date, datetime
from functools import lru_cache
from pathlib import Path
from typing import TYPE_CHECKING, Any

from evowiki.llm.catalog import PROVIDERS, configured

if TYPE_CHECKING:
    from evowiki.llm.prices import PriceTable

log = logging.getLogger(__name__)

LITELLM_URL = ("https://raw.githubusercontent.com/BerriAI/litellm/main/"
               "model_prices_and_context_window.json")
ENV = "EVOWIKI_LIVE_MODELS_FILE"
DEFAULT_FILE = Path(".evowiki-run/cache/live-models.json")   # relative to the checkout
USER_AGENT = "EvoWiki"
PRICE_MAX_AGE_S = 86_400
TIMEOUT_S = 10.0

# Where LiteLLM keeps each provider's models (first hit wins).
_LITELLM_PREFIXES = {"anthropic": ("", "anthropic/"), "openai": ("", "openai/"),
                     "gemini": ("gemini/",), "deepseek": ("deepseek/",),
                     "kimi": ("moonshot/",), "glm": ("zai/",)}
# A provider's own text models start with its family name (Gemini also lists Lyria, Genie...).
_FAMILY = {"anthropic": ("claude-",), "deepseek": ("deepseek-",), "gemini": ("gemini-",),
           "openai": ("gpt-", "chatgpt-", "o1", "o3", "o4"), "kimi": ("kimi-", "moonshot-"), "glm": ("glm-",)}
# Model ids a provider lists that are not text chat models (LiteLLM may still call them "chat").
_NOT_CHAT = ("embedding", "tts", "image", "audio", "realtime", "live", "transcribe", "search",
             "computer-use", "robotics", "gemma", "aqa", "moderation", "whisper", "dall-e", "sora",
             "customtools", "-latest")

Getter = Callable[[str, Mapping[str, str]], Any]   # (url, headers) -> parsed JSON


def _http_get(url: str, headers: Mapping[str, str]) -> Any:
    import httpx

    r = httpx.get(url, headers={"User-Agent": USER_AGENT, **headers}, timeout=TIMEOUT_S,
                  follow_redirects=False)
    r.raise_for_status()
    return r.json()


def provider_models(provider: str, env: Mapping[str, str], get: Getter = _http_get) -> list[str]:
    """The ids `provider`'s `/models` lists (Anthropic paginated; Gemini's `models/` dropped)."""
    s = PROVIDERS[provider]
    base = (env.get(s.base_url_env) or s.base_url).rstrip("/")
    key = env[s.key_env]
    if provider == "anthropic":
        headers = {"x-api-key": key, "anthropic-version": "2023-06-01"}
        base = base.removesuffix("/v1")
        out: list[str] = []
        after = None
        for _ in range(20):
            page = get(f"{base}/v1/models?limit=1000" + (f"&after_id={after}" if after else ""), headers)
            out += [m["id"] for m in page["data"]]
            if not page.get("has_more"):
                return out
            after = page["last_id"]
        raise RuntimeError("anthropic /v1/models did not end")
    page = get(f"{base}/models", {"Authorization": f"Bearer {key}"})
    return [model_id(provider, m["id"]) for m in page["data"]]


def model_id(provider: str, listed: str) -> str:
    """A `/models` id as the product names the model (Gemini lists `models/<id>`)."""
    return listed.removeprefix("models/") if provider == "gemini" else listed


def litellm_prices(cache: Path, get: Getter = _http_get, now: Callable[[], float] = time.time) -> dict:
    """LiteLLM's price list: the cached copy while younger than a day, else downloaded (the stale
    copy when the download fails, nothing when there is none)."""
    if cache.exists() and now() - cache.stat().st_mtime < PRICE_MAX_AGE_S:
        return json.loads(cache.read_text(encoding="utf-8"))
    try:
        data = get(LITELLM_URL, {"Accept": "application/json"})
        if not isinstance(data, dict):
            raise TypeError("price list is not an object")
    except Exception:
        if cache.exists():
            log.warning("LiteLLM price list download failed; using the copy from %s", cache, exc_info=True)
            return json.loads(cache.read_text(encoding="utf-8"))
        raise
    _atomic_write(cache, json.dumps(data))
    return data


def _atomic_write(path: Path, text: str) -> None:
    """Replace `path` whole: a reader never sees a half-written file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(dir=path.parent, prefix=path.name + ".", suffix=".part")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
        os.replace(name, path)
    finally:
        Path(name).unlink(missing_ok=True)


def _entries_for(provider: str, table: Mapping[str, Any]) -> dict[str, dict]:
    """Translate LiteLLM's slash-separated keys once, preserving prefix priority."""
    from evowiki.llm.prices import canonical_model_key

    provider, _ = canonical_model_key(provider, "")
    out = {}
    for prefix in _LITELLM_PREFIXES.get(provider, ()):
        for key, value in table.items():
            if key.startswith(prefix) and isinstance(value, dict):
                model = key.removeprefix(prefix)
                if model.startswith(_FAMILY[provider]):
                    out.setdefault(f"{provider}:{model}", value)
    return out


def is_chat_model_id(provider: str, model: str) -> bool:
    name = model.lower()
    return name.startswith(_FAMILY[provider]) and not any(part in name for part in _NOT_CHAT)


def _usable(provider: str, model: str, entry: Mapping[str, Any] | None, today: date) -> bool:
    if not is_chat_model_id(provider, model) or entry is None or entry.get("mode") != "chat":
        return False
    if not all(isinstance(entry.get(k), int | float) for k in ("input_cost_per_token", "output_cost_per_token")):
        return False
    gone = entry.get("deprecation_date")
    return not (isinstance(gone, str) and gone[:10] <= today.isoformat())


def _price(entry: Mapping[str, Any]) -> dict[str, float]:
    out = {"input_per_mtok": entry["input_cost_per_token"] * 1e6,
           "output_per_mtok": entry["output_cost_per_token"] * 1e6}
    for src, dst in (("cache_read_input_token_cost", "cache_read_per_mtok"),
                     ("cache_creation_input_token_cost", "cache_write_per_mtok")):
        if isinstance(entry.get(src), int | float):
            out[dst] = entry[src] * 1e6
    for key in ("cache_creation_input_token_cost_above_1hr", "cache_creation_input_token_cost_above_1h",
                "cache_creation_input_token_cost_1h", "cache_creation_input_token_cost_above_1hr_tokens"):
        if isinstance(entry.get(key), int | float):
            out["cache_write_1h_per_mtok"] = entry[key] * 1e6
            break
    for side in ("input", "output"):
        base = entry[f"{side}_cost_per_token"]
        long = entry.get(f"{side}_cost_per_token_above_200k_tokens")
        if isinstance(long, int | float) and long > base > 0:
            out["long_prompt_over_tokens"] = 200000
            out["long_prompt_factor"] = max(out.get("long_prompt_factor", 1), long / base)
    return out


def discover(env: Mapping[str, str], cache_dir: Path, get: Getter = _http_get,
             today: date | None = None) -> dict:
    """{"models": {provider: [model]}, "prices": {"provider:model": {...}},
    "hints": {"provider/model": {"vision": bool}}} for the configured
    providers whose list could be read (openai_compatible is the user's own server: skipped)."""
    from evowiki.llm.prices import lookup_model

    today = today or datetime.now(UTC).date()
    table = litellm_prices(cache_dir / "litellm-prices.json", get)
    providers = [p for p in PROVIDERS if p != "openai_compatible" and configured(p, env)]

    def one(p: str) -> tuple[str, list[str] | None]:
        try:
            return p, provider_models(p, env, get)
        except Exception as exc:  # noqa: BLE001 - the built-in catalog stays; never the key in the log
            log.warning("could not list %s models (%s); its built-in models stay", p, type(exc).__name__)
            return p, None

    out: dict[str, dict] = {"models": {}, "prices": {}, "hints": {}}
    with ThreadPoolExecutor(max_workers=max(1, len(providers))) as pool:
        for p, names in pool.map(one, providers):
            if names is None:
                continue
            entries = _entries_for(p, table)
            kept = []
            for m in dict.fromkeys(names):
                e = lookup_model(entries, p, m)
                if not _usable(p, m, e, today):
                    continue
                kept.append(m)
                out["prices"][f"{p}:{m}"] = _price(e)
                out["hints"][f"{p}/{m}"] = {"vision": bool(e.get("supports_vision"))}
            out["models"][p] = kept
    return out


def refresh(env: Mapping[str, str], path: Path, get: Getter = _http_get) -> bool:
    """Discover and write `path`; False (logged, `path` untouched) when discovery fails as a whole
    (no price list, no cached copy)."""
    try:
        found = discover(env, path.parent, get)
    except Exception:
        log.warning("live model lists unavailable; the built-in catalog is used", exc_info=True)
        return False
    _atomic_write(path, json.dumps(found, ensure_ascii=False, indent=1))
    counts = ", ".join(f"{p} {len(m)}" for p, m in found["models"].items())
    log.info("live model lists: %s", counts or "none")
    return True


def write(env: Mapping[str, str], path: Path, get: Getter = _http_get, *,
          on_updated: Callable[[], None] | None = None) -> tuple[dict[str, str], threading.Thread]:
    """Env with EVOWIKI_LIVE_MODELS_FILE pointing at `path` when an earlier refresh left one
    (unchanged otherwise: the built-in catalog), and the started background `refresh` of it."""
    out = {**env, ENV: str(path)} if path.is_file() else dict(env)
    snapshot = dict(env)

    def run():
        if refresh(snapshot, path, get):
            _read.cache_clear()
            if on_updated:
                on_updated()

    worker = threading.Thread(target=run,
                              name="live-models-refresh", daemon=True)
    worker.start()
    return out, worker


def load(env: Mapping[str, str]) -> dict:
    """The file `write` made, or empty lists when there is none."""
    name = env.get(ENV)
    if not name or not Path(name).is_file():
        return {"models": {}, "prices": {}, "hints": {}}
    return _read(name, Path(name).stat().st_mtime)


@lru_cache(maxsize=4)
def _read(name: str, mtime: float) -> dict:
    return json.loads(Path(name).read_text(encoding="utf-8"))


def live_prices(env: Mapping[str, str]) -> "PriceTable":
    """LiteLLM's prices of the discovered models (empty without the file)."""
    from evowiki.llm.prices import Price, PriceTable

    return PriceTable({key: Price(**p) for key, p in load(env)["prices"].items()})
