import os
from functools import lru_cache
from typing import Any

from evowiki.llm.live_models import live_prices
from evowiki.llm.prices import PriceTable, load_prices
from evowiki.llm.writing_style import STYLE_END, STYLE_HEADER
from evowiki.tokens import estimate_tokens

ENV_KEYS: dict[str, str] = {"anthropic": "ANTHROPIC_API_KEY", "deepseek": "DEEPSEEK_API_KEY"}


# Smallest prompt prefix (tokens) a model caches; a shorter one is silently not cached. A model
# not listed uses CACHE_MIN_DEFAULT.
CACHE_MIN_TOKENS: dict[str, int] = {
    "claude-opus-5-5": 512,
    "claude-sonnet-5-5": 512,
    "claude-haiku-5-5": 512,
    "claude-haiku-4-5": 4096,
}
CACHE_MIN_DEFAULT = 1024
# complete() purposes whose system prompt is the same on every call (a constant plus the
# language rule): the system block gets a 1-hour breakpoint. A purpose matches an entry equal to
# it or starting with it followed by ".".
STABLE_SYSTEM_PURPOSES = ("goals.intake", "goals.enter", "graph.group_naming", "rsi")


@lru_cache(maxsize=1)
def _default_prices() -> PriceTable:

    return live_prices(os.environ).overlay(load_prices())


def anthropic_cost(model: str, input_tokens: int, output_tokens: int,
                   cache_read_tokens: int = 0, cache_write_tokens: int = 0,
                   cache_write_1h_tokens: int = 0) -> float | None:
    """USD for one Anthropic response from llm/prices.toml (the single price table, via
    PriceTable); None for a model without a price. `cache_write_tokens` is every token written;
    `cache_write_1h_tokens` the part of them written with the 1-hour TTL."""

    return _default_prices().cost("anthropic", model, input_tokens, output_tokens,
                                  cache_read_tokens, cache_write_tokens, cache_write_1h_tokens)


def _cache_tokens(usage: Any) -> dict[str, int]:
    """Prompt-cache counts from an Anthropic usage object; missing or None reads as 0.
    cache_write_1h_tokens: the 1-hour part of the writes (usage.cache_creation)."""
    created = getattr(usage, "cache_creation", None)
    return {"cache_read_tokens": getattr(usage, "cache_read_input_tokens", None) or 0,
            "cache_write_tokens": getattr(usage, "cache_creation_input_tokens", None) or 0,
            "cache_write_1h_tokens": getattr(created, "ephemeral_1h_input_tokens", None) or 0}


def _anthropic_cost(resp: Any) -> float | None:
    usage = getattr(resp, "usage", None)
    if usage is None:
        return None
    return anthropic_cost(resp.model, usage.input_tokens, usage.output_tokens,
                          **_cache_tokens(usage))


_EPHEMERAL = {"type": "ephemeral"}   # default 5-minute TTL: the moving tail
_EPHEMERAL_1H = {"type": "ephemeral", "ttl": "1h"}   # stable prefixes shared across requests
_UNMARKABLE = frozenset({"thinking", "redacted_thinking"})   # the API rejects cache_control there


def _markable(block: Any) -> bool:
    if not isinstance(block, dict) or block.get("type") in _UNMARKABLE:
        return False
    return not (block.get("type") == "text" and not str(block.get("text", "")).strip())


def _mark_message(msg: dict[str, Any]) -> dict[str, Any]:
    """A copy of `msg` whose last markable content block carries the (5-minute) cache marker. A
    string content becomes one text block. Only copies are changed; the input is never mutated."""
    content = msg["content"]
    if isinstance(content, str):
        if not content.strip():
            return msg
        return {**msg, "content": [{"type": "text", "text": content,
                                    "cache_control": dict(_EPHEMERAL)}]}
    if not isinstance(content, list):
        return msg
    for i in range(len(content) - 1, -1, -1):
        if _markable(content[i]):
            blocks = list(content)
            blocks[i] = {**content[i], "cache_control": dict(_EPHEMERAL)}
            return {**msg, "content": blocks}
    return msg


def _mark_split(msg: dict[str, Any], stable: int, *, mark_tail: bool = True) -> dict[str, Any]:
    """The first user message with a stable prefix: two text blocks, the stable part with a
    1-hour marker and the rest with a 5-minute one (the text is unchanged when joined). The whole
    text stable: one block with the 1-hour marker."""
    text = msg["content"]
    if isinstance(text, list):
        # attachments before the question: the stable prefix is part of the last text block
        # (the question) only, so the blocks before it stay as they are
        last = text[-1]
        if last.get("type") != "text":
            return _mark_message(msg)
        head_msg = _mark_split({**msg, "content": last["text"]}, stable, mark_tail=mark_tail)
        tail_blocks = head_msg["content"]
        if isinstance(tail_blocks, str):
            return {**msg, "content": [*text[:-1], {"type": "text", "text": tail_blocks}]}
        return {**msg, "content": [*text[:-1], *tail_blocks]}
    head, tail = text[:stable], text[stable:]
    if not head.strip():
        return _mark_message(msg)
    if not tail.strip():
        return {**msg, "content": [{"type": "text", "text": text,
                                    "cache_control": dict(_EPHEMERAL_1H)}]}
    tail_block: dict[str, Any] = {"type": "text", "text": tail}
    if mark_tail:
        tail_block["cache_control"] = dict(_EPHEMERAL)
    return {**msg, "content": [
        {"type": "text", "text": head, "cache_control": dict(_EPHEMERAL_1H)},
        tail_block]}


def cache_marked_messages(messages: list[dict[str, Any]],
                          stable: int = 0, *, max_breakpoints: int = 3,
                          transient_tail: bool = False, memory_blocks: int = 0) -> list[dict[str, Any]]:
    """Breakpoints on the first user message (the round's prompt) and on the last message (the
    moving tail); one marker when they are the same message. `stable` > 0: the first user
    message's leading `stable` characters are shared across requests and get their own 1-hour
    breakpoint (`_mark_split`): at most 3 markers here, 2 without a stable prefix.
    When only 2 fit, prefer the stable prefix and final message over the first moving tail; when
    only 1 fits (no stable prefix), keep the final message's. `transient_tail`: the final message
    is a per-call footer (`ChatMessage.transient`) the next request will not have there, so the
    moving tail goes on the message before it."""
    out = list(messages)
    tail = len(out) - 2 if transient_tail and len(out) >= 2 else len(out) - 1
    first = next((i for i, m in enumerate(out) if m.get("role") == "user"), None)
    if first is not None and stable <= 0 and max_breakpoints <= 1 and first != tail:
        first = None
    if first is not None:
        if stable > 0 and isinstance(out[first]["content"], (str, list)):
            out[first] = _mark_split(
                out[first], stable, mark_tail=max_breakpoints >= 3 or first == tail)
            # A breakpoint covers everything before it. Keep dynamic recall outside
            # the 1h prefix and before the variable question.
            if memory_blocks:
                blocks = out[first]["content"]
                for i, block in enumerate(blocks):
                    if block.get("cache_control") == _EPHEMERAL_1H:
                        out[first]["content"] = [
                            *blocks[memory_blocks:i+1], *blocks[:memory_blocks], *blocks[i+1:]]
                        break
        else:
            out[first] = _mark_message(out[first])
    if tail >= 0 and tail != first:
        out[tail] = _mark_message(out[tail])
    return out


def stable_system_purpose(purpose: str) -> bool:
    return any(purpose == p or purpose.startswith(p + ".") for p in STABLE_SYSTEM_PURPOSES)


def _cached_system(model: str, system: str, *, cache_body: bool) -> Any:
    """Split a cacheable global style from task instructions without changing any text.

    Tools precede system blocks in Anthropic's cache identity. The style is a reusable prefix
    when those earlier tools (and other cache-affecting API settings) also match.
    """
    minimum = CACHE_MIN_TOKENS.get(model, CACHE_MIN_DEFAULT)
    end = system.find(f"\n{STYLE_END}") if system.startswith(f"{STYLE_HEADER}\n") else -1
    if end >= 0:
        end += len(f"\n{STYLE_END}")
        prefix, body = system[:end], system[end:]
        if estimate_tokens(prefix) >= minimum:
            blocks = [{"type": "text", "text": prefix,
                       "cache_control": dict(_EPHEMERAL_1H)}]
            if body:
                block: dict[str, Any] = {"type": "text", "text": body}
                if cache_body:
                    block["cache_control"] = dict(_EPHEMERAL_1H)
                blocks.append(block)
            return blocks
    if cache_body:
        return [{"type": "text", "text": system, "cache_control": dict(_EPHEMERAL_1H)}]
    return system


def complete_system(model: str, purpose: str, system: str) -> Any:
    """Cache global style for any purpose; cache task bodies only when known to be stable."""
    cache_body = (stable_system_purpose(purpose)
                  and estimate_tokens(system) >= CACHE_MIN_TOKENS.get(model, CACHE_MIN_DEFAULT))
    return _cached_system(model, system, cache_body=cache_body)
