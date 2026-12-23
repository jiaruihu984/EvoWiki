import logging
import os
from collections.abc import Callable, Collection, Mapping
from types import MappingProxyType

from evowiki.llm.catalog import PROVIDERS, configured
from evowiki.llm.deadline import Hooks
from evowiki.llm.gateway import Provider
from evowiki.llm.models import GatewayConfig, ModelRef
from evowiki.llm.providers.anthropic import AnthropicProvider
from evowiki.llm.providers.deepseek import DeepSeekProvider
from evowiki.llm.providers.openai_compatible import OpenAICompatibleProvider
from evowiki.llm.providers.openai_family import DEEPSEEK_BASE_URL, deepseek_strict
from evowiki.llm.providers.registry import ENV_KEYS

log = logging.getLogger("evowiki.llm")
DEFAULT_RUNTIME_MODEL = "claude-sonnet-5-5"  # latency budget over Opus depth
# Per-request timeouts for runtime calls, by tier (deep.* purposes get their own, longer
# budget). Each request sends its timeout to the SDK (an httpx per-phase timeout, which a
# server trickling keep-alive bytes never trips) AND runs under the same value as a TOTAL
# wall-clock deadline (llm.deadline): past it the request is aborted and raises
# ProviderTransientError (audited "provider_error", never retried by the gateway). The SDK
# clients never retry (max_retries=0, also forced on every deadline-bounded request) and carry
# the deep timeout only as a ceiling. HTTP 429 alone is waited out by the gateway (at most 3 waits of
# at most 30 s, a 429 itself comes back at once). Otherwise, per gateway call: (timeout + ABORT_GRACE_S) x
# RUNTIME_RECORD_MAX_ATTEMPTS (1); extraction purposes are never "deep.", so <= 182 s, under the
# 5-minute extraction-job lease (store.evidence.LEASE). Retries (and provider fallbacks, e.g.
# the deep writer's) are owned by the gateway / caller layer, never the SDK, and each one is a
# new call with its own deadline.
RUNTIME_TIMEOUT_S = 180.0
RUNTIME_TIMEOUT_DEEP_S = 300.0
DEEP_PURPOSE_PREFIX = "deep."
# Runtime gateways never use the pipeline's record-mode retries.
RUNTIME_RECORD_MAX_ATTEMPTS = 1
# Runtime DeepSeek output budget, passed explicitly so it ignores the pipeline's
# EVOWIKI_DEEPSEEK_MAX_TOKENS / 32768 default (bounded latency over long reasoning).
RUNTIME_DEEPSEEK_MAX_TOKENS = 16384
# Unified real provider keys only — no fake provider aliases.
RUNTIME_ENV_KEYS: dict[str, str] = {name: spec.key_env for name, spec in PROVIDERS.items()}
EFFORT_BY_PURPOSE: Mapping[str, str] = MappingProxyType({})


def effort_for(purpose: str) -> str | None:
    return EFFORT_BY_PURPOSE.get(purpose)


def runtime_timeout(purpose: str) -> float:
    """Per-request SDK timeout in seconds for a runtime call."""
    if purpose.startswith(DEEP_PURPOSE_PREFIX):
        return RUNTIME_TIMEOUT_DEEP_S
    return RUNTIME_TIMEOUT_S


def runtime_env(env: Mapping[str, str]) -> dict[str, str]:
    """Blank overrides have the same meaning as an absent variable."""
    return {k: v.strip() for k, v in env.items() if v.strip()}


def runtime_gateway_config(env: Mapping[str, str] = os.environ) -> GatewayConfig:
    env = runtime_env(env)
    mode = env.get("EVOWIKI_RUNTIME_PROVIDER", "auto") or "auto"
    if mode == "auto":
        mode = next((name for name in PROVIDERS if configured(name, env)), next(iter(PROVIDERS)))
    if mode in PROVIDERS:
        spec = PROVIDERS[mode]
        model = (env.get(spec.model_env) or spec.default_model).strip()
        if not model:
            raise ValueError(f"EVOWIKI_RUNTIME_PROVIDER={mode} needs {spec.model_env}")
        generator = ModelRef(provider=mode, model=model)
        return GatewayConfig(generator=generator, verifier=generator, allow_single_provider=True)
    raise ValueError(f"EVOWIKI_RUNTIME_PROVIDER must be auto or one of {', '.join(PROVIDERS)}, got {mode!r}")


def check_runtime_provider(env: Mapping[str, str] = os.environ) -> None:
    """Validate configuration while keeping the local setup UI available without a key.

    Missing providers stay absent from runtime_providers, so paid requests fail closed.
    """
    env = runtime_env(env)
    runtime_gateway_config(env)
    if env.get("EVOWIKI_RUNTIME_PROVIDER") == "openai_compatible":
        spec = PROVIDERS["openai_compatible"]
        if not env.get(spec.base_url_env):
            raise ValueError(f"EVOWIKI_RUNTIME_PROVIDER=openai_compatible needs {spec.base_url_env}")


def runtime_providers(env: Mapping[str, str] = os.environ) -> dict[str, Provider]:
    """Single real-provider factory shared by main gateway, page writer, and RSI.

    Every configured vendor registers once under its real provider name (`anthropic`, `deepseek`,
    `openai`, `gemini`, `kimi`, `glm`, `openai_compatible`). Per-request `reasoning_effort`
    controls thinking mode inside each provider adapter; fake provider aliases are retired.
    """
    env = runtime_env(env)

    def timeout_for(purpose: str) -> float:
        return runtime_timeout(purpose)

    factories: dict[str, Callable[[], Provider]] = {
        "anthropic": lambda: AnthropicProvider(
            client=_anthropic_client(env),
            effort=env.get("EVOWIKI_RUNTIME_EFFORT", "low"),
            timeout_for=timeout_for,
            http_client_factory=_anthropic_http,
        ),
        "deepseek": lambda: DeepSeekProvider(
            strict=deepseek_strict(env),
            client=_deepseek_client(env),
            max_tokens=RUNTIME_DEEPSEEK_MAX_TOKENS,
            thinking=True,
            timeout_for=timeout_for,
            http_client_factory=_openai_http,
            effort_for=effort_for,
        ),
    }
    for name in PROVIDERS.keys() - {"anthropic", "deepseek"}:
        factories[name] = lambda name=name: _compatible_provider(name, env, timeout_for)
    out: dict[str, Provider] = {}
    for name, make in factories.items():
        if not env.get(RUNTIME_ENV_KEYS[name]):
            continue
        if name in PROVIDERS and not configured(name, env):
            continue
        try:
            out[name] = make()
        except ImportError as exc:
            log.warning("provider %s skipped: SDK not installed (%s); `uv sync --extra llm`",
                        name, exc)
    return out


def _anthropic_http(timeout: float, event_hooks: Hooks):
    """The SDK's default httpx client (its limits, redirects, env proxies) for ONE
    deadline-bounded request (llm.deadline)."""
    import anthropic  # optional extra `llm`

    return anthropic.DefaultHttpxClient(timeout=timeout, event_hooks=event_hooks)


def _openai_http(timeout: float, event_hooks: Hooks):
    """As _anthropic_http, for the OpenAI-compatible DeepSeek client."""
    from openai import DefaultHttpxClient  # optional extra `llm`

    return DefaultHttpxClient(timeout=timeout, event_hooks=event_hooks)


def _anthropic_client(env: Mapping[str, str]):
    import anthropic  # optional extra `llm`

    base = {"base_url": env["ANTHROPIC_BASE_URL"]} if env.get("ANTHROPIC_BASE_URL") else {}
    return anthropic.Anthropic(api_key=env[ENV_KEYS["anthropic"]], **base,
                               timeout=RUNTIME_TIMEOUT_DEEP_S, max_retries=0)


def _deepseek_client(env: Mapping[str, str]):
    from openai import OpenAI  # optional extra `llm`; DeepSeek is OpenAI-compatible

    return OpenAI(api_key=env[ENV_KEYS["deepseek"]], base_url=env.get("DEEPSEEK_BASE_URL") or DEEPSEEK_BASE_URL,
                  timeout=RUNTIME_TIMEOUT_DEEP_S, max_retries=0)


def _compatible_provider(name: str, env: Mapping[str, str],
                         timeout_for: Callable[[str], float]) -> OpenAICompatibleProvider:
    spec = PROVIDERS[name]
    return OpenAICompatibleProvider(name=name, env=env,
                                    base_url=env.get(spec.base_url_env) or spec.base_url,
                                    timeout_for=timeout_for, http_client_factory=_openai_http)


def missing_runtime_providers(config: GatewayConfig, available: Collection[str]) -> list[str]:
    """Providers a configured role (generator / verifier) needs but that are not available."""
    return sorted({config.generator.provider, config.verifier.provider} - set(available))


def provider_config_problem(config: GatewayConfig, available: Collection[str]) -> str | None:
    """Operator-facing explanation of a missing runtime provider, or None if all are present.
    Names env vars only, never their values."""
    missing = missing_runtime_providers(config, available)
    if not missing:
        return None
    keys = " and ".join(dict.fromkeys(RUNTIME_ENV_KEYS.get(p, f"credentials for {p}") for p in missing))
    msg = (f"runtime LLM provider(s) {missing} not available (generator "
           f"{config.generator.provider}:{config.generator.model}, verifier "
           f"{config.verifier.provider}:{config.verifier.model}). Set {keys} "
           "(and `uv sync --extra llm`)")
    return msg + "."
