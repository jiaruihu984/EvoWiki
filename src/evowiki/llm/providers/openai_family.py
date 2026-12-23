import copy
import json
import os
from collections.abc import Mapping
from typing import Any

from evowiki.llm.chat import (
    ChatMessage,
    ChatRequest,
    ImagesNotSupported,
    memory_fenced,
)
from evowiki.llm.deadline import (
    Progress,
    RequestCancelled,
    cancel_requested,
    reply_started,
)

from .base import ProviderTransientError, StreamCut, _Gate, _html_response, _part_label, log

DEEPSEEK_BASE_URL = "https://api.deepseek.com"
# DeepSeek's Beta features (strict function calling) are served under this base URL only.
DEEPSEEK_BETA_BASE_URL = "https://api.deepseek.com/beta"
# "1" / "true" / "on": DeepSeek `complete` calls use strict function calling (deepseek_strict_schema)
# instead of json_object + the schema pasted into the prompt. Default off until the live check.
DEEPSEEK_STRICT_ENV = "EVOWIKI_DEEPSEEK_STRICT"
# The one tool a strict `complete` call offers; its arguments are the answer.
DEEPSEEK_STRICT_TOOL = "respond"


DEEPSEEK_MAX_TOKENS_ENV = "EVOWIKI_DEEPSEEK_MAX_TOKENS"
DEEPSEEK_DEFAULT_MAX_TOKENS = 32768  # reasoning models spend much of the budget before content


# Constraints Anthropic structured outputs reject (400 invalid_request_error). They are dropped from
# the schema sent to the API only; the parsed reply is still validated against the full pydantic
# schema, so a reply that breaks one is a failed attempt as before.
_UNSUPPORTED = ("minimum", "maximum", "exclusiveMinimum", "exclusiveMaximum", "multipleOf",
                "minLength", "maxLength", "pattern", "maxItems", "uniqueItems")


_SCALARS = ("string", "number", "boolean", "null")
_SCHEMA_KEYS = ("type", "anyOf", "allOf", "oneOf", "$ref", "enum", "const", "properties", "items")


def _typeless(node: dict[str, Any]) -> bool:
    """A schema node that constrains nothing (pydantic renders `Any` as {} or {"title": ...}).
    Anthropic structured outputs reject a node without a type, so such a field is sent as any
    JSON scalar; the reply is still validated against the full pydantic schema (Any) and parsed
    leniently by the caller. A field that must hold a list or an object needs a real type."""
    return not any(k in node for k in _SCHEMA_KEYS) and set(node) <= {"title", "description"}


def strict_schema(schema: dict[str, Any]) -> dict[str, Any]:
    out = copy.deepcopy(schema)

    def visit(node: Any) -> None:
        if isinstance(node, dict):
            node.pop("default", None)
            if _typeless(node):            # a pydantic `Any` field: the API needs a type
                node["anyOf"] = [{"type": t} for t in _SCALARS]
            if node.get("type") in ("string", "number", "integer", "array"):
                for key in _UNSUPPORTED:
                    node.pop(key, None)
                if node.get("minItems", 0) > 1:      # only 0 and 1 are accepted
                    node["minItems"] = 1
            if node.get("type") == "object" and "properties" in node:
                node["additionalProperties"] = False
                node["required"] = list(node["properties"])
            for v in node.values():
                visit(v)
        elif isinstance(node, list):
            for v in node:
                visit(v)

    visit(out)
    return out


# DeepSeek strict function calling (Beta, https://api-docs.deepseek.com/guides/tool_calls, read): types object / string / number / integer / boolean / array / enum / anyOf; every
# object closed (additionalProperties false, every property required); string `pattern` and
# `format` in DEEPSEEK_STRICT_FORMATS; number const / minimum / maximum / exclusive* / multipleOf;
# NOT string minLength / maxLength nor array minItems / maxItems. As for Anthropic, what is dropped
# leaves the API schema only: the reply is still validated against the full pydantic schema.
DEEPSEEK_STRICT_FORMATS = frozenset({"email", "hostname", "ipv4", "ipv6", "uuid"})
_DEEPSEEK_DROPPED = ("title", "default", "minLength", "maxLength", "minItems", "maxItems",
                     "uniqueItems", "discriminator", "examples")


class StrictSchemaError(ValueError):
    """A schema DeepSeek strict mode cannot express (an open map, a recursive $ref)."""


def deepseek_strict_schema(schema: dict[str, Any]) -> dict[str, Any]:
    """`schema` (pydantic's model_json_schema) as DeepSeek strict mode accepts it: `$ref`s inlined
    (the docs spell the definitions key `$def`, pydantic `$defs`: inlining avoids depending on
    either; the product's output schemas are never recursive, tests/llm/
    test_anthropic_output_schemas.py), titles / defaults / length and count limits dropped,
    `oneOf` sent as `anyOf`, a one-element `allOf` merged, a string `const` sent as a one-value
    `enum`, an untyped (`Any`) node as any JSON scalar (as `strict_schema`), every object closed
    with every property required. Raises StrictSchemaError for an open map or a recursive ref."""
    defs = schema.get("$defs", {})

    def resolve(ref: str, seen: tuple[str, ...]) -> Any:
        name = ref.rsplit("/", 1)[-1]
        if not ref.startswith("#/$defs/") or name not in defs:
            raise StrictSchemaError(f"unresolvable $ref {ref!r}")
        if name in seen:
            raise StrictSchemaError(f"recursive $ref {ref!r}")
        return conv(defs[name], (*seen, name))

    def conv(node: Any, seen: tuple[str, ...]) -> Any:
        if isinstance(node, list):
            return [conv(v, seen) for v in node]
        if not isinstance(node, dict):
            return node
        if "$ref" in node:
            base = resolve(node["$ref"], seen)
            extra = {k: v for k, v in node.items() if k == "description"}
            return {**base, **extra}
        node = dict(node)
        if isinstance(node.get("allOf"), list) and len(node["allOf"]) == 1:
            inner = node.pop("allOf")[0]
            node = {**inner, **node}
            if "$ref" in node:
                return conv(node, seen)
        if "oneOf" in node:
            node["anyOf"] = node.pop("oneOf")
        if _typeless(node):
            node["anyOf"] = [{"type": t} for t in _SCALARS]
        if "const" in node and node.get("type") not in ("number", "integer"):
            node["enum"] = [node.pop("const")]
        if node.get("format") is not None and node["format"] not in DEEPSEEK_STRICT_FORMATS:
            node.pop("format")
        for key in _DEEPSEEK_DROPPED:
            node.pop(key, None)
        node.pop("$defs", None)
        out: dict[str, Any] = {}
        for k, v in node.items():
            if k == "properties":
                out[k] = {name: conv(sub, seen) for name, sub in v.items()}
            elif k in ("items", "anyOf", "allOf", "prefixItems", "not"):
                out[k] = conv(v, seen)
            else:
                out[k] = v
        if out.get("type") == "object" or "properties" in out:
            if isinstance(out.get("additionalProperties"), dict) or "properties" not in out:
                raise StrictSchemaError("an object without fixed properties (an open map)")
            out["additionalProperties"] = False
            out["required"] = list(out["properties"])
        return out

    return conv(schema, ())


class _DeepSeekStream:
    """A streamed chat completion folded back into what a non-streamed one carries."""

    def __init__(self) -> None:
        self.model: str | None = None
        self.content: list[str] = []
        self.reasoning: list[str] = []
        self.calls: dict[int, dict[str, Any]] = {}     # in arrival order
        self._key: dict[int, int] = {}                  # a stream's tool-call index → its current call
        self.finish_reason: str | None = None
        self.usage: Any = None

    def add(self, chunk: Any, gate: _Gate) -> None:
        if getattr(chunk, "model", None):
            self.model = chunk.model
        if getattr(chunk, "usage", None) is not None:
            self.usage = chunk.usage
        for choice in getattr(chunk, "choices", None) or ():
            d = getattr(choice, "delta", None)
            if d is not None:
                reasoning = getattr(d, "reasoning_content", None)
                if reasoning:
                    self.reasoning.append(reasoning)
                text = getattr(d, "content", None)
                if text:
                    self.content.append(text)
                    gate(text)
                for pos, tc in enumerate(getattr(d, "tool_calls", None) or ()):
                    index = getattr(tc, "index", None)
                    if index is None:
                        index = pos
                    # Gemini streams parallel calls all at index 0, each with its own id: a new id starts a new call
                    key = self._key.get(index)
                    slot = self.calls.get(key) if key is not None else None
                    if slot is None or (getattr(tc, "id", None) and slot["id"] and tc.id != slot["id"]):
                        key = self._key[index] = len(self.calls)
                        slot = self.calls[key] = {"id": None, "name": "", "args": [], "extra": None}
                    if getattr(tc, "id", None):
                        slot["id"] = tc.id
                    if getattr(tc, "extra_content", None):
                        slot["extra"] = tc.extra_content
                    f = getattr(tc, "function", None)
                    if f is not None:
                        if getattr(f, "name", None):
                            slot["name"] += f.name
                        if getattr(f, "arguments", None):
                            slot["args"].append(f.arguments)
            if getattr(choice, "finish_reason", None):
                self.finish_reason = choice.finish_reason

    def tool_calls(self) -> list[tuple[str, str, str]]:
        return [(s["id"] or f"call_{i}", s["name"], "".join(s["args"]) or "{}")
                for i, s in sorted(self.calls.items())]


def _deepseek_stream(client: Any, gate: _Gate, progress: Progress, **kw: Any) -> _DeepSeekStream:
    """Every chunk beats `progress` (reasoning and tool arguments too: work the user does not see
    streamed); keep-alive comments never reach here (the SDK drops them). A cancelled run
    (`cancel_requested`, looked at after every chunk) stops reading: the stream is closed and
    RequestCancelled raised (DeepSeek reports usage only in its last chunk, so it has none)."""
    chunks = client.chat.completions.create(**kw)
    if _html_response(chunks):
        raise ProviderTransientError("DeepSeek stream returned HTML")
    acc = _DeepSeekStream()
    answering = False
    try:
        for chunk in chunks:
            progress.beat()
            acc.add(chunk, gate)
            if not answering and (acc.content or any(s["args"] for s in acc.calls.values())):
                answering = True
                reply_started()
            if cancel_requested():
                raise RequestCancelled(model_version=acc.model,
                                       **(deepseek_tokens(acc.usage) if acc.usage is not None
                                          else {}))
    finally:
        close = getattr(chunks, "close", None)
        if close is not None:
            close()
    if acc.finish_reason is None:
        raise StreamCut("deepseek stream ended without a finish reason")
    return acc


def _deepseek_user_text(m: ChatMessage) -> str:
    if m.origin == "memory":
        return memory_fenced(m.text)
    if not m.parts:
        return m.text
    if any(p.kind == "image" for p in m.parts):
        raise ImagesNotSupported("deepseek 不能看图片")
    return "\n\n".join([*(_part_label(p) for p in m.parts), *([m.text] if m.text else [])])


def _tool_calls(message: Any) -> list[tuple[str, str, Any]]:
    return [(getattr(c, "id", None) or f"call_{i}", c.function.name,
             getattr(c.function, "arguments", None) or "{}")
            for i, c in enumerate(getattr(message, "tool_calls", None) or ())]


def deepseek_messages(request: ChatRequest, *, merge: bool = True) -> list[dict[str, Any]]:
    """OpenAI-compatible history for DeepSeek. An assistant `echo` of
    {"reasoning_content": ...} is merged back into its message within the same turn. It is kept
    whatever this request's thinking switch (a session that moves from 思考 to 快速 sends its old
    thinking turns' echoes with thinking disabled): DeepSeek requires it back on a tool-calling
    thinking history (400 when it is missing) and otherwise ignores it, never rejects it
    (https://api-docs.deepseek.com/guides/thinking_mode). A recalled-memory message
    (`origin="memory"`) is fenced and joined, first, into the user message after it."""
    out: list[dict[str, Any]] = [{"role": "system", "content": request.system}]
    recalled: list[str] = []         # memory messages, joined fence-first into the next user one
    for m in request.messages:
        if m.role == "user" and m.origin == "memory":
            recalled.append(_deepseek_user_text(m))
            continue
        if recalled and m.role != "user":
            out.append({"role": "user", "content": "\n\n".join(recalled)})
            recalled = []
        if m.role == "user":
            text = _deepseek_user_text(m)
            if recalled:     # one user message: reasoner models refuse two in a row
                text, recalled = "\n\n".join([*recalled, *([text] if text else [])]), []
            out.append({"role": "user", "content": text})
        elif m.role == "assistant":
            msg: dict[str, Any] = {"role": "assistant", "content": m.text or None}
            if m.tool_calls:
                msg["tool_calls"] = [
                    {"id": c.id, "type": "function",
                     "function": {"name": c.name,
                                  "arguments": json.dumps(c.args, ensure_ascii=False)}}
                    for c in m.tool_calls]
            if isinstance(m.echo, dict) and "reasoning_content" in m.echo:
                msg["reasoning_content"] = m.echo["reasoning_content"]
            out.append(msg)
        else:
            out.append({"role": "tool", "tool_call_id": m.tool_call_id, "content": m.text})
    if recalled:
        out.append({"role": "user", "content": "\n\n".join(recalled)})
    return merge_users(out) if merge else out


def merge_users(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    def blocks(content: Any) -> list[dict[str, Any]]:
        return content if isinstance(content, list) else [{"type": "text", "text": content}]

    out: list[dict[str, Any]] = []
    for msg in messages:
        if out and msg["role"] == out[-1]["role"] == "user":
            a, b = out[-1]["content"], msg["content"]
            out[-1]["content"] = (a + "\n\n" + b if isinstance(a, str) and isinstance(b, str)
                                  else blocks(a) + blocks(b))
        else:
            out.append(msg)
    return out


def deepseek_max_tokens(env: Mapping[str, str] = os.environ) -> int:
    """max_tokens for DeepSeek calls; fails closed on anything but a positive int."""
    raw = env.get(DEEPSEEK_MAX_TOKENS_ENV)
    if raw is None or raw.strip() == "":
        return DEEPSEEK_DEFAULT_MAX_TOKENS
    try:
        value = int(raw.strip())
    except ValueError:
        raise ValueError(f"{DEEPSEEK_MAX_TOKENS_ENV} must be a positive integer, "
                         f"got {raw!r}") from None
    if value <= 0:
        raise ValueError(f"{DEEPSEEK_MAX_TOKENS_ENV} must be a positive integer, got {raw!r}")
    return value


_ON = frozenset({"1", "true", "on", "yes"})
_OFF = frozenset({"0", "false", "off", "no"})


def deepseek_strict(env: Mapping[str, str] = os.environ) -> bool:
    """EVOWIKI_DEEPSEEK_STRICT: unset / empty = off; fails closed on a value it cannot read."""
    raw = (env.get(DEEPSEEK_STRICT_ENV) or "").strip().lower()
    if raw in _ON:
        return True
    if raw == "" or raw in _OFF:
        return False
    raise ValueError(f"{DEEPSEEK_STRICT_ENV} must be 1/true/on or 0/false/off, got {raw!r}")


def deepseek_tokens(usage: Any) -> dict[str, int | None]:
    """Token counts from a DeepSeek (OpenAI-compatible) usage object. DeepSeek's context cache is on
    by default (https://api-docs.deepseek.com/guides/kv_cache): when the response reports both
    `prompt_cache_hit_tokens` and `prompt_cache_miss_tokens`, input_tokens is the miss count (the
    uncached remainder, as for Anthropic) and cache_read_tokens the hit count; DeepSeek has no
    cache write, so cache_write_tokens is 0. When either field is absent or None the old reading
    holds: input_tokens = prompt_tokens, no cache tokens. Unreported prompt / completion counts
    stay None (billed as cost None, never guessed)."""
    hit = getattr(usage, "prompt_cache_hit_tokens", None)
    miss = getattr(usage, "prompt_cache_miss_tokens", None)
    out = getattr(usage, "completion_tokens", None)
    if isinstance(hit, int) and isinstance(miss, int):
        return {"input_tokens": miss, "output_tokens": out, "cache_read_tokens": hit,
                "cache_write_tokens": 0}
    return {"input_tokens": getattr(usage, "prompt_tokens", None), "output_tokens": out,
            "cache_read_tokens": 0, "cache_write_tokens": 0}


STRAY_QUOTE_FIXES = 3      # stray quotes a tool call's arguments may lose (deepseek_tool_args)


def _missing_closers(text: str) -> str:
    """The `}` / `]` that `text` still owes, innermost first ("" inside a string)."""
    owed: list[str] = []
    in_string = escaped = False
    for ch in text:
        if in_string:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_string = False
            continue
        if ch == '"':
            in_string = True
        elif ch in "{[":
            owed.append("}" if ch == "{" else "]")
        elif ch in "}]" and owed:
            owed.pop()
    return "" if in_string else "".join(reversed(owed))


def deepseek_tool_args(raw: Any, *, where: str = "") -> Any:
    """A DeepSeek tool call's arguments as JSON (None: not JSON). DeepSeek (v4-pro, thinking off)
    sometimes closes a list or object and then writes a stray `"` before the next comma: S3 live
    run, both failed plan_page calls had `…（quick）"]", "practice": …`. The adapter
    drops such a quote, only where the parser stops at a `"` right after a `]` / `}` (a valid
    string can never put one there), at most STRAY_QUOTE_FIXES times. It also ends a finished call
    with a closer missing (full walk, twice in a row on one page: `{"plan": {…]}`):
    the closers the text still owes are added when the parser ran out of text outside a string
    (a call cut at max_tokens never gets here). Anything else stays as it is and fails as before."""
    if not raw:
        return {}
    if not isinstance(raw, str):
        return None
    text = raw
    for _ in range(STRAY_QUOTE_FIXES + 1):
        try:
            value = json.loads(text)
        except json.JSONDecodeError as e:
            i = e.pos
            if i >= len(text):
                closers = _missing_closers(text)
                if not closers:
                    return None
                text += closers
                continue
            if not (i > 0 and text[i] == '"' and text[i - 1] in "]}"):
                return None
            text = text[:i] + text[i + 1:]
            continue
        if text is not raw:
            log.info("deepseek tool call arguments for %s: repaired (%d -> %d characters)", where,
                     len(raw), len(text))
        return value
    return None
