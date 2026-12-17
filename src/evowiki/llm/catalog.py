"""Concrete model capabilities. No SDK calls or credentials in responses."""
from collections.abc import Mapping
from dataclasses import dataclass
from functools import cache

from evowiki.llm.prices import Capability, base_model, load_capabilities


@dataclass(frozen=True)
class ProviderSpec:
    name: str
    key_env: str
    base_url_env: str
    base_url: str
    model_env: str
    models_env: str
    default_model: str


# The tier defaults the runtime routes to (runtime.usage) and the picker lists: one source for both.
DEFAULT_RUNTIME_FAST_MODEL = "claude-haiku-4-5"
DEFAULT_DEEPSEEK_FAST_MODEL = "deepseek-v4-flash"
DEFAULT_DEEP_MODEL = "claude-sonnet-5-5"

PROVIDERS = {
    "anthropic": ProviderSpec("Anthropic", "ANTHROPIC_API_KEY", "ANTHROPIC_BASE_URL", "https://api.anthropic.com", "EVOWIKI_RUNTIME_MODEL", "EVOWIKI_ANTHROPIC_MODELS", "claude-sonnet-5-5"),
    "deepseek": ProviderSpec("DeepSeek", "DEEPSEEK_API_KEY", "DEEPSEEK_BASE_URL", "https://api.deepseek.com", "EVOWIKI_DEEPSEEK_MODEL", "EVOWIKI_DEEPSEEK_MODELS", "deepseek-v4-pro"),
    "openai": ProviderSpec("OpenAI", "OPENAI_API_KEY", "OPENAI_BASE_URL", "https://api.openai.com/v1", "EVOWIKI_OPENAI_MODEL", "EVOWIKI_OPENAI_MODELS", "gpt-5.2"),
    "gemini": ProviderSpec("Google Gemini", "GEMINI_API_KEY", "GEMINI_BASE_URL", "https://generativelanguage.googleapis.com/v1beta/openai/", "EVOWIKI_GEMINI_MODEL", "EVOWIKI_GEMINI_MODELS", "gemini-3-flash-preview"),
    "kimi": ProviderSpec("Kimi", "MOONSHOT_API_KEY", "MOONSHOT_BASE_URL", "https://api.moonshot.ai/v1", "EVOWIKI_KIMI_MODEL", "EVOWIKI_KIMI_MODELS", "kimi-k3.1-pro"),
    "glm": ProviderSpec("智谱 GLM", "ZAI_API_KEY", "ZAI_BASE_URL", "https://api.z.ai/api/paas/v4/", "EVOWIKI_GLM_MODEL", "EVOWIKI_GLM_MODELS", "glm-5.3"),
    "openai_compatible": ProviderSpec("OpenAI 兼容接口", "EVOWIKI_COMPATIBLE_API_KEY", "EVOWIKI_COMPATIBLE_BASE_URL", "", "EVOWIKI_COMPATIBLE_MODEL", "EVOWIKI_COMPATIBLE_MODELS", ""),
}
LEVEL_NAMES = {"default": "默认", "none": "关闭", "minimal": "极低", "low": "低", "medium": "中", "high": "高", "xhigh": "很高", "max": "最高"}


def configured(provider: str, env: Mapping[str, str]) -> bool:
    s = PROVIDERS[provider]
    return bool(env.get(s.key_env) and (provider != "openai_compatible" or (env.get(s.base_url_env) and env.get(s.model_env))))


@cache
def _capabilities() -> Mapping[str, Capability]:
    return load_capabilities()


def _capability(provider: str, model: str) -> Capability | None:
    """prices.toml's entry for this model: an exact key (a dated Anthropic / OpenAI snapshot ID counts as its
    base model), else the longest `*` prefix key; None for an unknown ID (text-only, default level)."""
    if provider == "anthropic-think":
        provider = "anthropic"
    model = base_model(provider, model)
    table = _capabilities()
    exact = table.get(f"{provider}:{model}")
    if exact is not None:
        return exact
    prefixes = [k for k in table if k.startswith(f"{provider}:") and k.endswith("*")
                and model.startswith(k[len(provider) + 1:-1])]
    return table[max(prefixes, key=len)] if prefixes else None


def reasoning_levels(provider: str, model: str) -> tuple[str, ...]:
    cap = _capability(provider, model)
    return cap.reasoning if cap is not None and cap.reasoning else ("default",)


def supports_images(provider: str, model: str, env: Mapping[str, str] | None = None) -> bool:
    if provider == "openai_compatible":
        return (env or {}).get("EVOWIKI_COMPATIBLE_VISION", "").lower() in {"1", "true", "yes", "on"}
    cap = _capability(provider, model)
    return cap is not None and cap.vision


@dataclass(frozen=True)
class ModelSpec:
    provider: str
    model: str
    levels: tuple[str, ...]
    vision: bool = False

    @property
    def id(self) -> str:
        return f"{self.provider}/{self.model}"

    @property
    def default_reasoning(self) -> str:
        return "low" if "low" in self.levels else self.levels[0]


def model_specs(env: Mapping[str, str] | None = None) -> tuple[ModelSpec, ...]:
    """The built-in models, EVOWIKI_<P>_MODELS, then each provider's live list (`live_models`)."""
    from evowiki.llm import live_models

    env = env or {}
    live = live_models.load(env)
    out = []
    for provider, s in PROVIDERS.items():
        names = [env.get(s.model_env) or s.default_model]
        if provider == "anthropic":
            names += [env.get("EVOWIKI_RUNTIME_FAST_MODEL", DEFAULT_RUNTIME_FAST_MODEL),
                      env.get("EVOWIKI_DEEP_MODEL", DEFAULT_DEEP_MODEL), "claude-haiku-5-5", "claude-opus-5-5"]
        elif provider == "deepseek":
            names += [env.get("EVOWIKI_DEEPSEEK_FAST_MODEL", DEFAULT_DEEPSEEK_FAST_MODEL)]
        names += env.get(s.models_env, "").split(",")
        names += live["models"].get(provider, [])
        if provider == "openai_compatible" and not any(n.strip() for n in names):
            names = ["custom-model"]
        for name in dict.fromkeys(n.strip() for n in names if n.strip()):
            if len(f"{provider}/{name}") > 256 or any(c in name for c in "\r\n\x00"):
                raise ValueError(f"invalid model ID in {s.models_env}")
            levels, vision = reasoning_levels(provider, name), supports_images(provider, name, env)
            hint = live["hints"].get(f"{provider}/{name}", {})
            out.append(ModelSpec(provider, name, levels, vision or bool(hint.get("vision"))))
    return tuple(out)
