"""Unified static-epoch tool exposure across all providers.

Every provider (Anthropic, DeepSeek, OpenAI, Gemini, OpenAI-compatible) receives an immutable
static tool list (hot built-ins + 3 meta tools `load_skill`/`read_ref`/`call_tool` + fixed Forge
tools) for the entire epoch. Cold tools unlocked by `load_skill`/`read_ref` are invoked through
`call_tool` without mutating the tool definitions or restarting the turn, preserving byte-stable
prompt-cache prefixes and thinking signatures across every model call."""

from enum import StrEnum


class ToolExposure(StrEnum):
    static_epoch = "static_epoch"


class ToolSearchFailed(RuntimeError):
    """Raised when a caller requests provider-side deferred tools that are unsupported."""
