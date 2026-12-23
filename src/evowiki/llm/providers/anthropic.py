import time
from collections.abc import Callable, Mapping
from functools import partial
from typing import Any

from evowiki.llm.budget import max_output
from evowiki.llm.chat import (
    ChatMessage,
    ChatRequest,
    ChatResponse,
    ChatTurn,
    StreamSink,
    ToolCall,
    memory_fenced,
)
from evowiki.llm.deadline import (
    HttpClientFactory,
    Progress,
    RequestCancelled,
    cancel_requested,
)
from evowiki.llm.gateway import ProviderOutputError
from evowiki.llm.models import (
    THINKING_PARAM,
    LLMRequest,
    ProviderResponse,
)

from .base import (
    ProviderEmptyOutputError,
    ProviderRefusalError,
    StreamCut,
    _bounded_create,
    _Gate,
    _part_label,
    log,
    request_timeout,
)
from .openai_family import strict_schema
from .registry import (
    _EPHEMERAL_1H,
    _UNMARKABLE,
    _anthropic_cost,
    _cache_tokens,
    _cached_system,
    anthropic_cost,
    cache_marked_messages,
    complete_system,
)


def _block_dict(block: Any) -> dict[str, Any]:
    if hasattr(block, "model_dump"):
        return block.model_dump(mode="json", exclude_none=True)
    return dict(vars(block))


def _anthropic_user_content(m: ChatMessage) -> str | list[dict[str, Any]]:
    if m.origin == "memory":
        return [{"type": "text", "text": memory_fenced(m.text)}]
    if not m.parts:
        return m.text
    blocks: list[dict[str, Any]] = []
    for p in m.parts:
        if p.kind == "image":
            blocks.append({"type": "text", "text": f"【图片：{p.name}】"})
            blocks.append({"type": "image", "source": {
                "type": "base64", "media_type": p.media_type, "data": p.data_b64}})
        else:
            blocks.append({"type": "text", "text": _part_label(p)})
    if m.text:
        blocks.append({"type": "text", "text": m.text})
    return blocks


def anthropic_messages(request: ChatRequest) -> list[dict[str, Any]]:
    """Anthropic Messages API history. An assistant message with `echo` (its own content
    blocks, thinking included) is resent verbatim; adjacent tool results become one user
    message of tool_result blocks. A recalled-memory message (`origin="memory"`) is its own
    fenced text block, merged into the user message after it (the fence first)."""
    out: list[dict[str, Any]] = []
    merging_results = False
    recalled: list[dict[str, Any]] = []      # a memory message's blocks, for the next user one
    for m in request.messages:
        if recalled and m.role != "user":
            out.append({"role": "user", "content": recalled})
            recalled = []
        if m.role == "tool":
            content: Any = m.text
            if m.parts:
                content = [{"type": "text", "text": m.text}, *(
                    {"type": "image", "source": {"type": "base64", "media_type": p.media_type, "data": p.data_b64}}
                    for p in m.parts if p.kind == "image")]
            block = {"type": "tool_result", "tool_use_id": m.tool_call_id, "content": content,
                     "is_error": m.is_error}
            if merging_results:
                out[-1]["content"].append(block)
            else:
                out.append({"role": "user", "content": [block]})
                merging_results = True
            continue
        merging_results = False
        if m.role == "user" and m.origin == "memory":
            recalled = [*recalled, *_anthropic_user_content(m)]
        elif m.role == "user":
            content = _anthropic_user_content(m)
            if recalled:
                blocks = (content if not isinstance(content, str)
                          else [{"type": "text", "text": content}] if content else [])
                content, recalled = [*recalled, *blocks], []
            out.append({"role": "user", "content": content})
        elif isinstance(m.echo, list):
            out.append({"role": "assistant", "content": m.echo})
        else:
            content: list[dict[str, Any]] = [{"type": "text", "text": m.text}] if m.text else []
            content += [{"type": "tool_use", "id": c.id, "name": c.name, "input": c.args}
                        for c in m.tool_calls]
            out.append({"role": "assistant", "content": content})
    if recalled:
        out.append({"role": "user", "content": recalled})
    return out


def _anthropic_stream(client: Any, gate: _Gate, progress: Progress, **kw: Any) -> Any:
    """One streamed Messages request, read to the end (inside the deadline worker): every event but
    a ping beats `progress`, text deltas go to `gate`; returns the SDK's final message (the same
    shape as a non-streamed create). A cancelled run (`cancel_requested`, looked at after every
    event) leaves the `with`, which closes the response: RequestCancelled with the usage the
    stream reported so far (input and cache from message_start; output only as far as reported)."""
    with client.beta.messages.stream(**kw) as s:
        for ev in s:
            if ev.type != "ping":
                progress.beat()
            if ev.type == "content_block_delta" and getattr(ev.delta, "type", None) == "text_delta":
                gate(ev.delta.text)
            if cancel_requested():
                raise _anthropic_cancelled(s)
        final = s.get_final_message()
    if getattr(final, "stop_reason", None) is None:
        raise StreamCut("anthropic stream ended without a stop reason")
    return final


def _anthropic_cancelled(s: Any) -> RequestCancelled:
    try:
        snap = s.current_message_snapshot
    except Exception:  # noqa: BLE001 - no message_start yet: nothing reported
        return RequestCancelled()
    usage = getattr(snap, "usage", None)
    if usage is None:
        return RequestCancelled(model_version=getattr(snap, "model", None))
    return RequestCancelled(model_version=getattr(snap, "model", None),
                            input_tokens=getattr(usage, "input_tokens", None),
                            output_tokens=getattr(usage, "output_tokens", None),
                            **_cache_tokens(usage))


# Models that reject `output_config.effort` with a 400 (claude-api skill: effort "errors on
# Sonnet 4.5 / Haiku 4.5"); the app's fast tier and the harness judge for a DeepSeek writer are
# Haiku 4.5. Effort is left out for them.
NO_EFFORT_MODELS = ("claude-haiku-4-5", "claude-sonnet-4-5")


# claude-api skill, Migrating to Claude Haiku 5.5. This model has no server-side fallback ("don't add
# the `fallbacks` parameter"): a refusal stays a refusal, and fails closed here (ProviderRefusalError).
NO_FALLBACK_MODELS = ("claude-haiku-5-5",)
# It accepts thinking {"type": "disabled"} at effort low / medium / high, 400 at xhigh / max.
THINKING_DISABLE_MODELS = ("claude-haiku-5-5",)


def _without_thinking(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The history with every thinking block taken out (the text and tool calls stay)."""
    out = []
    for m in messages:
        c = m["content"]
        out.append({**m, "content": [b for b in c if b.get("type") not in _UNMARKABLE]}
                   if m["role"] == "assistant" and isinstance(c, list) else m)
    return out


def _effort_config(model: str, effort: str) -> dict[str, str]:
    return {} if model.startswith(NO_EFFORT_MODELS) else {"effort": effort}


def _fallback_kwargs(model: str) -> dict[str, Any]:
    if model.startswith(NO_FALLBACK_MODELS):
        return {}
    return {"betas": ["server-side-fallback-2026-07-01"], "fallbacks": "default"}


def _refusal(where: str, resp: Any, known: Mapping[str, Any]) -> "ProviderRefusalError":
    """`stop_reason: refusal`, with the classifier's category (cyber / bio / frontier_llm /
    general_harms) when the response gives one."""
    category = getattr(getattr(resp, "stop_details", None), "category", None)
    return ProviderRefusalError(f"anthropic refused {where}" + (f" ({category})" if category else ""),
                                status="refusal", **known)


class AnthropicProvider:
    name = "anthropic"

    def __init__(self, client: Any = None, effort: str = "medium",
                 timeout_for: Callable[[str], float] | None = None,
                 http_client_factory: HttpClientFactory | None = None,
                 clock: Callable[[], float] = time.monotonic):
        """timeout_for: per-purpose seconds, sent as the SDK timeout and enforced per request as a
        total deadline, or for a streamed request as the longest wait without a stream event
        (`_bounded_create`); http_client_factory lets it abort the request (`llm.deadline`).
        `clock`: what that wait is measured on."""
        self._timeout_for = timeout_for
        self._clock = clock
        self._http_client_factory = http_client_factory
        if client is None:
            import anthropic  # optional extra `llm`

            # credentials from ANTHROPIC_API_KEY; no hidden SDK retries (max_retries=0): a retry
            # belongs to the gateway, which audits every attempt and knows what was streamed
            client = anthropic.Anthropic(timeout=request_timeout(), max_retries=0)
        self._client = client
        self._effort = effort

    def _effort_for_request(self, model: str, request: Any) -> str:
        """Thinking off (request.params["thinking"] is False): effort "low", except on a model that
        can really turn it off (`_thinking_kwargs`), which keeps the configured effort up to the
        "high" it allows. claude-sonnet-5-5 rejects thinking {"type": "disabled"} with a 400 and the
        skill names {"type": "between_tools"} only for that one model (effort high or below), while
        this provider serves other models too; the skill's own advice is to try low effort
        first. Absent or True: the configured effort, unchanged."""
        selected = request.params.get("reasoning_effort")
        effort = selected if selected not in (None, "default", "none") else self._effort
        if request.params.get(THINKING_PARAM) is not False:
            return effort
        if not model.startswith(THINKING_DISABLE_MODELS):
            return "low"
        return "high" if effort in ("xhigh", "max") else effort

    @staticmethod
    def _thinking_kwargs(model: str, request: Any) -> dict[str, Any]:
        if request.params.get(THINKING_PARAM) is False and model.startswith(THINKING_DISABLE_MODELS):
            return {"thinking": {"type": "disabled"}}
        return {}

    def _create(self, request: Any, pick: Callable[[Any], Callable[..., Any]],
                progress: Progress | None = None, **kwargs: Any) -> Any:
        return _bounded_create(self.name, self._client, request, pick, self._timeout_for,
                               self._http_client_factory, progress, **kwargs)

    def complete(
        self, model: str, request: LLMRequest, json_schema: dict[str, Any]
    ) -> ProviderResponse:
        # Global style and known stable task instructions get separate 1-hour breakpoints;
        # the per-request prompt is never marked.
        resp = self._create(
            request, lambda c: c.beta.messages.create,
            model=model,
            max_tokens=max_output(16000),
            system=complete_system(model, request.purpose, request.system),
            messages=[{"role": "user", "content": request.prompt}],
            output_config={
                **_effort_config(model, self._effort_for_request(model, request)),
                "format": {"type": "json_schema", "schema": strict_schema(json_schema)},
            },
            **self._thinking_kwargs(model, request),
            **_fallback_kwargs(model),
        )
        cache = _cache_tokens(resp.usage)
        cost = anthropic_cost(resp.model, resp.usage.input_tokens, resp.usage.output_tokens,
                              **cache)
        tokens = {"input_tokens": resp.usage.input_tokens,
                  "output_tokens": resp.usage.output_tokens, **cache}
        text = next((b.text for b in resp.content if b.type == "text"), None)
        known = {"raw_output": text, "model_version": resp.model, "cost": cost, **tokens}
        if resp.stop_reason == "refusal":
            raise _refusal(f"{request.purpose}/{request.subject}", resp, known)
        if resp.stop_reason == "max_tokens":
            raise ProviderEmptyOutputError(f"anthropic output truncated at max_tokens for "
                                           f"{request.purpose}/{request.subject}",
                                           status="truncated", **known)
        if text is None:
            raise ProviderEmptyOutputError(f"anthropic returned no text for "
                                           f"{request.purpose}/{request.subject}",
                                           status="empty_output", **known)
        return ProviderResponse(raw_output=text, model_version=resp.model, cost=cost, **tokens)

    streams = True

    def chat(self, model: str, request: ChatRequest,
             stream: StreamSink | None = None) -> ChatResponse:
        """`stream`: the answer text is streamed to it while the reply is generated (the stream is
        bounded by progress, not in total: `_bounded_create`); the response is the same."""
        # Prompt caching: at most 4 cache_control breakpoints, added here only (the ChatRequest
        # and its hash are unchanged, so recordings still replay). 1-hour TTL on the prefixes
        # shared across requests: global style, fixed task instructions (or the last tool when
        # there is no system), then the first user's stable prefix. With two system breakpoints,
        # omit the first user's moving-tail marker and retain the final message's 5-minute one.
        # `request.cache` False: no
        # breakpoint at all (a one-off request, nothing would read the cache it writes).
        tool_kwargs: dict[str, Any] = {}
        has_system = bool(request.system.strip())
        if request.tools:
            tools = [{"name": t.name, "description": t.description,
                      "input_schema": t.parameters} for t in request.tools]
            if not has_system and request.cache:
                tools[-1] = {**tools[-1], "cache_control": dict(_EPHEMERAL_1H)}
            tool_kwargs["tools"] = tools
            tool_kwargs["tool_choice"] = {"type": request.tool_choice}
        system = (_cached_system(model, request.system, cache_body=True)
                  if has_system and request.cache else request.system)
        system_breakpoints = (sum("cache_control" in block for block in system)
                              if isinstance(system, list) else 0)
        messages = anthropic_messages(request)
        if request.params.get(THINKING_PARAM) is False and model.startswith(THINKING_DISABLE_MODELS):
            messages = _without_thinking(messages)
        if request.cache:
            stable = memory_blocks = 0
            for message in request.messages:
                if message.origin == "memory":
                    memory_blocks += 1
                    continue
                if message.role == "user" and message.text:
                    stable = message.stable_prefix
                if message.role != "assistant" or memory_blocks:
                    break
            # Without a stable message prefix, the core tools' breakpoint outranks the first
            # user message's (an old turn the final message's breakpoint already covers).
            core_tools = has_system and 0 < request.stable_tools <= len(request.tools)
            messages = cache_marked_messages(
                messages, stable=stable, memory_blocks=memory_blocks,
                transient_tail=request.messages[-1].transient,
                max_breakpoints=4 - system_breakpoints - int(
                    bool(request.tools) and (not has_system or (core_tools and stable <= 0))))
            if core_tools:
                message_breakpoints = sum(
                    "cache_control" in block
                    for msg in messages if isinstance(msg["content"], list)
                    for block in msg["content"] if isinstance(block, dict)
                )
                if system_breakpoints + message_breakpoints < 4:
                    # Skill tools are appended after the core. Mark the shared prefix so the
                    # provider can reuse it even when the skill-specific tool list changes.
                    tools[request.stable_tools - 1]["cache_control"] = dict(_EPHEMERAL_1H)
        kwargs: dict[str, Any] = dict(
            model=model,
            max_tokens=max_output(16000),
            system=system,
            messages=messages,
            output_config=_effort_config(model, self._effort_for_request(model, request)),
            **self._thinking_kwargs(model, request),
            **_fallback_kwargs(model),
            **tool_kwargs,
        )
        if stream is None:
            resp = self._create(request, lambda c: c.beta.messages.create, **kwargs)
        else:
            gate, progress = _Gate(stream), Progress(self._clock)
            try:
                resp = self._create(request,
                                    lambda c: partial(_anthropic_stream, c, gate, progress),
                                    progress, **kwargs)
            finally:
                gate.close()
        cost = _anthropic_cost(resp)
        dropped = sum(getattr(t, "type", None) == "thinking_dropped"
                      for t in getattr(resp, "input_transformations", None) or ())
        if dropped:
            log.info("%s/%s: the API dropped %d thinking blocks of the history", request.purpose,
                     request.subject, dropped)
        text = "".join(b.text for b in resp.content if b.type == "text")
        usage = getattr(resp, "usage", None)
        tokens = {"input_tokens": getattr(usage, "input_tokens", None),
                  "output_tokens": getattr(usage, "output_tokens", None),
                  **_cache_tokens(usage)}
        known = {"raw_output": text or None, "model_version": resp.model, "cost": cost,
                 **tokens}  # paid failures carry their tokens so they are billed
        where = f"{request.purpose}/{request.subject}"
        if resp.stop_reason == "refusal":
            raise _refusal(where, resp, known)
        if resp.stop_reason == "max_tokens":
            raise ProviderEmptyOutputError(f"anthropic output truncated at max_tokens for {where}",
                                           status="truncated", **known)
        calls = []
        for b in resp.content:
            if b.type != "tool_use":
                continue
            if not isinstance(b.input, dict):
                raise ProviderOutputError(f"anthropic tool_use input is not an object for {where}",
                                          status="parse_error", **known)
            calls.append(ToolCall(id=b.id, name=b.name, args=b.input))
        turn = ChatTurn(text=text, tool_calls=tuple(calls),
                        echo=[_block_dict(b) for b in resp.content],
                        input_tokens=tokens["input_tokens"] or 0,
                        output_tokens=tokens["output_tokens"] or 0,
                        cache_read_tokens=tokens["cache_read_tokens"],
                        cache_write_tokens=tokens["cache_write_tokens"],
                        stop_reason=resp.stop_reason)
        return ChatResponse(turn=turn, model_version=resp.model, cost=cost, **tokens)
