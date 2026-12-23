import json
import os
import time
from collections.abc import Callable, Iterable, Mapping
from functools import partial
from typing import Any

from evowiki.llm.budget import max_output
from evowiki.llm.chat import (
    ChatRequest,
    ChatResponse,
    ChatTurn,
    StreamSink,
    ToolCall,
)
from evowiki.llm.deadline import (
    HttpClientFactory,
    Progress,
)
from evowiki.llm.gateway import ProviderOutputError
from evowiki.llm.models import (
    THINKING_PARAM,
    LLMRequest,
    ProviderResponse,
)
from evowiki.llm.providers.openai_family import DEEPSEEK_BETA_BASE_URL

from .base import (
    ProviderEmptyOutputError,
    ProviderRejectedError,
    _bounded_create,
    _first_choice,
    _Gate,
    _NoSink,
    _short_message,
    _status_code,
    log,
    request_timeout,
)
from .openai_family import (
    DEEPSEEK_BASE_URL,
    DEEPSEEK_STRICT_TOOL,
    StrictSchemaError,
    _deepseek_stream,
    _tool_calls,
    deepseek_max_tokens,
    deepseek_messages,
    deepseek_strict,
    deepseek_strict_schema,
    deepseek_tokens,
    deepseek_tool_args,
)


class DeepSeekProvider:
    name = "deepseek"

    def __init__(self, client: Any = None, env: Mapping[str, str] | None = None,
                 max_tokens: int | None = None, thinking: bool | None = None,
                 timeout_for: Callable[[str], float] | None = None,
                 http_client_factory: HttpClientFactory | None = None,
                 effort_for: Callable[[str], str | None] | None = None,
                 clock: Callable[[], float] = time.monotonic,
                 strict: bool | None = None, strict_client: Any = None,
                 chat_thinking: bool | None = None):
        """An explicit max_tokens (positive int) overrides EVOWIKI_DEEPSEEK_MAX_TOKENS.

        strict: True sends every `complete` call as strict function calling (`_complete_strict`);
        None reads EVOWIKI_DEEPSEEK_STRICT from `env` (default off). Strict requests go to
        DEEPSEEK_BETA_BASE_URL: `strict_client`, else `client.with_options(base_url=...)`.
        `chat` is unchanged either way.

        thinking: True / False sends DeepSeek's thinking-mode switch
        (extra_body={"thinking": {"type": "enabled" | "disabled"}}, per
        https://api-docs.deepseek.com/guides/thinking_mode); None sends nothing (the API's
        default, thinking on).

        effort_for: purpose -> DeepSeek's `reasoning_effort` ("low" / "high" / "max", same page;
        the API's default is "high") for a `complete` call with thinking not off; None sends
        nothing. `chat` sends neither switch, unless `chat_thinking` is set: then a chat request
        without a THINKING_PARAM sends that thinking switch (the page writer: False
        「不要开思考，写页面全部开最低就够了吧」; the assistant's providers leave it None)."""
        self._timeout_for = timeout_for   # as for AnthropicProvider (and `clock`)
        self._clock = clock
        self._effort_for = effort_for
        self._http_client_factory = http_client_factory
        if thinking is not None and not isinstance(thinking, bool):
            raise ValueError(f"thinking must be True, False or None, got {thinking!r}")
        self._thinking = thinking
        if chat_thinking is not None and not isinstance(chat_thinking, bool):
            raise ValueError(f"chat_thinking must be True, False or None, got {chat_thinking!r}")
        self._chat_thinking = chat_thinking
        env = os.environ if env is None else env
        if max_tokens is None:
            self._max_tokens = deepseek_max_tokens(env)
        elif isinstance(max_tokens, bool) or not isinstance(max_tokens, int) or max_tokens < 1:
            raise ValueError(f"max_tokens must be a positive integer, got {max_tokens!r}")
        else:
            self._max_tokens = max_tokens
        if client is None:
            from openai import OpenAI  # optional extra `llm`; DeepSeek is OpenAI-compatible

            client = OpenAI(api_key=env["DEEPSEEK_API_KEY"], base_url=DEEPSEEK_BASE_URL,
                            timeout=request_timeout(), max_retries=0)  # retries: the gateway's
        self._client = client
        if strict is None:
            strict = deepseek_strict(env)
        elif not isinstance(strict, bool):
            raise ValueError(f"strict must be True, False or None, got {strict!r}")
        self._strict = strict
        if strict and strict_client is None:
            if not hasattr(client, "with_options"):
                raise ValueError("DeepSeek strict mode needs an OpenAI client (with_options) "
                                 "or an explicit strict_client")

            strict_client = client.with_options(base_url=DEEPSEEK_BETA_BASE_URL)
        self._strict_client = strict_client if strict else None

    def _create(self, request: Any, pick: Callable[[Any], Callable[..., Any]],
                progress: Progress | None = None, client: Any = None, **kwargs: Any) -> Any:
        return _bounded_create(self.name, self._client if client is None else client, request,
                               pick, self._timeout_for, self._http_client_factory, progress,
                               **kwargs)

    def complete(
        self, model: str, request: LLMRequest, json_schema: dict[str, Any]
    ) -> ProviderResponse:
        """One structured call. Default: json_object with the schema pasted into the prompt.
        Strict (`strict` / EVOWIKI_DEEPSEEK_STRICT): `_strict_kwargs`; the reply is the one
        `respond` tool call's arguments, returned as raw_output for the gateway's `_parse`, so
        validation, record / replay and repair loops are unchanged."""
        want = request.params.get(THINKING_PARAM)
        if isinstance(want, bool):
            thinking = want
        elif request.params.get("reasoning_effort") not in (None, "default"):
            thinking = request.params["reasoning_effort"] != "none"
        else:
            thinking = self._thinking
        body: dict[str, Any] = ({} if thinking is None else
                                {"thinking": {"type": "enabled" if thinking
                                              else "disabled"}})
        effort = (self._effort_for(request.purpose)
                  if self._effort_for is not None and thinking is not False else None)
        if thinking is not False and request.params.get("reasoning_effort") not in (None, "none", "default"):
            effort = request.params["reasoning_effort"]
        if effort is not None:
            body["reasoning_effort"] = effort
        switch = {"extra_body": body} if body else {}
        if self._strict:
            shape = self._strict_kwargs(request, json_schema, thinking)
        else:
            prompt = (f"{request.prompt}\n\nRespond with one JSON object matching this JSON "
                      f"Schema:\n{json.dumps(json_schema, ensure_ascii=False)}")
            shape = {"messages": [{"role": "system", "content": request.system},
                                  {"role": "user", "content": prompt}],
                     "response_format": {"type": "json_object"}}
        limit = max_output(self._max_tokens)       # the job budget's cap when lower
        kwargs: dict[str, Any] = dict(model=model, max_tokens=limit, **shape, **switch)
        client = self._strict_client if self._strict else None
        try:
            if thinking is True and self._timeout_for is not None:
                # A thinking call can reason for minutes over a long prompt (a
                # goal's blocks over a 27k-character PDF): it streams, so every reasoning chunk
                # shows progress and the deadline is the longest wait without one
                # (`_bounded_create`), never a total that a long, steady call would hit.
                gate, progress = _Gate(_NoSink()), Progress(self._clock)
                try:
                    acc = self._create(request,
                                       lambda c: partial(_deepseek_stream, c, gate, progress),
                                       progress, client=client, stream=True,
                                       stream_options={"include_usage": True}, **kwargs)
                finally:
                    gate.close()
                model_version, finish = acc.model, acc.finish_reason
                tokens = deepseek_tokens(acc.usage)
                raw = "".join(acc.content) or None
                calls = acc.tool_calls()
            else:
                resp = self._create(request, lambda c: c.chat.completions.create, client=client,
                                    **kwargs)
                choice = _first_choice(resp, f"{request.purpose}/{request.subject}")
                model_version, finish = resp.model, getattr(choice, "finish_reason", None)
                # OpenAI-compatible usage plus DeepSeek's cache hit / miss split
                tokens = deepseek_tokens(getattr(resp, "usage", None))
                raw = choice.message.content
                calls = [(c.id, c.function.name, c.function.arguments)
                         for c in getattr(choice.message, "tool_calls", None) or ()]
        except Exception as exc:
            if (self._strict and _status_code(exc) == 400
                    and not isinstance(exc, ProviderRejectedError)):
                # Fail closed, no fallback to json_object: a schema (or request) strict mode
                # refuses is refused again on every retry.
                detail = _short_message(exc)
                raise ProviderRejectedError(
                    f"deepseek strict mode rejected the request for "
                    f"{request.purpose}/{request.subject}: HTTP 400"
                    + (f" {detail}" if detail else ""), status_code=400) from exc
            raise
        where = f"{request.purpose}/{request.subject}"
        if finish == "length":
            raise ProviderEmptyOutputError(f"deepseek output truncated at max_tokens="
                                           f"{limit} for {where}",
                                           raw_output=calls[0][2] if self._strict and calls
                                           else raw, model_version=model_version,
                                           status="truncated", **tokens)
        if self._strict:
            raw = self._strict_answer(where, raw, calls, model_version, tokens)
        content = raw or ""
        if not content.strip():
            raise ProviderEmptyOutputError(f"deepseek returned empty content for {where}",
                                           raw_output=raw, model_version=model_version,
                                           status="empty_output", **tokens)
        return ProviderResponse(raw_output=content, model_version=model_version, cost=None,
                                **tokens)

    def _strict_kwargs(self, request: LLMRequest, json_schema: dict[str, Any],
                       thinking: bool | None) -> dict[str, Any]:
        """Messages, the one strict tool and tool_choice. The tool is forced by name only with
        thinking off: DeepSeek answers 400 to a `required` or named tool_choice in thinking mode
        (also the API's default when no switch is sent), so there the prompt asks for the call
        and tool_choice is left out (the API's default with tools, "auto"). A schema strict mode
        cannot express is a ProviderRejectedError before any request (nothing paid)."""
        try:
            parameters = deepseek_strict_schema(json_schema)
        except StrictSchemaError as exc:
            raise ProviderRejectedError(
                f"deepseek strict mode cannot express the schema for "
                f"{request.purpose}/{request.subject}: {exc}") from exc
        prompt = (f"{request.prompt}\n\nGive your answer by calling the `{DEEPSEEK_STRICT_TOOL}` "
                  "tool exactly once: its arguments are the whole answer.")
        tool = {"type": "function",
                "function": {"name": DEEPSEEK_STRICT_TOOL, "strict": True,
                             "description": "Return the answer as this tool's arguments.",
                             "parameters": parameters}}
        out: dict[str, Any] = {"messages": [{"role": "system", "content": request.system},
                                            {"role": "user", "content": prompt}],
                               "tools": [tool]}
        if thinking is False:
            out["tool_choice"] = {"type": "function", "function": {"name": DEEPSEEK_STRICT_TOOL}}
        return out

    @staticmethod
    def _strict_answer(where: str, content: str | None, calls: list[tuple[str, str, Any]],
                       model_version: str | None, tokens: dict[str, int | None]) -> str | None:
        """The arguments of the one `respond` call. Anything else (no call, several, another
        name) is a parse_error attempt carrying what came back; the text content is never read
        as the answer."""
        if len(calls) == 1 and calls[0][1] == DEEPSEEK_STRICT_TOOL:
            args = calls[0][2]
            return args if isinstance(args, str) else None
        got = [c[1] for c in calls] or "no tool call"
        raise ProviderOutputError(
            f"deepseek strict call for {where} did not answer with one "
            f"`{DEEPSEEK_STRICT_TOOL}` tool call (got {got})",
            raw_output=content if not calls else json.dumps(
                [{"name": c[1], "arguments": c[2]} for c in calls], ensure_ascii=False),
            model_version=model_version, status="parse_error", **tokens)

    streams = True

    def chat(self, model: str, request: ChatRequest,
             stream: StreamSink | None = None) -> ChatResponse:
        """`stream`: the answer text (`content`, never `reasoning_content` or tool arguments) is
        streamed to it; the request runs with `stream=True` and usage in the last chunk, bounded
        by progress (`_bounded_create`), and folds into the same response."""
        tool_kwargs: dict[str, Any] = {}
        if request.tools:
            tool_kwargs["tools"] = [{"type": "function",
                                     "function": {"name": t.name, "description": t.description,
                                                  "parameters": t.parameters}}
                                    for t in request.tools]
            tool_kwargs["tool_choice"] = request.tool_choice
        limit = max_output(self._max_tokens)       # the job budget's cap when lower
        kwargs: dict[str, Any] = dict(model=model, messages=deepseek_messages(request),
                                      max_tokens=limit, **tool_kwargs)
        want = request.params.get(THINKING_PARAM)
        if request.params.get("reasoning_effort") not in (None, "default"):
            want = request.params["reasoning_effort"] != "none"
        if not isinstance(want, bool):  # H10 sets it; absent = the provider's chat switch
            want = self._chat_thinking
        if isinstance(want, bool):
            body: dict[str, Any] = {"thinking": {"type": "enabled" if want else "disabled"}}
            effort = (self._effort_for(request.purpose)
                      if self._effort_for is not None and want else None)
            if want and request.params.get("reasoning_effort") not in (None, "none", "default"):
                effort = request.params["reasoning_effort"]
            if effort is not None:
                body["reasoning_effort"] = effort
            kwargs["extra_body"] = body
        if stream is None:
            resp = self._create(request, lambda c: c.chat.completions.create, **kwargs)
            choice = _first_choice(resp, f"{request.purpose}/{request.subject}")
            message = choice.message
            return self._chat_response(
                request, resp.model, message.content, getattr(message, "reasoning_content", None),
                _tool_calls(message),
                getattr(choice, "finish_reason", None), getattr(resp, "usage", None), limit)
        gate, progress = _Gate(stream), Progress(self._clock)
        try:
            acc = self._create(request, lambda c: partial(_deepseek_stream, c, gate, progress),
                               progress, stream=True, stream_options={"include_usage": True},
                               **kwargs)
        finally:
            gate.close()
        return self._chat_response(
            request, acc.model, "".join(acc.content) or None, "".join(acc.reasoning) or None,
            acc.tool_calls(), acc.finish_reason, acc.usage, limit)

    def _chat_response(self, request: ChatRequest, model_version: str | None,
                       content: str | None, reasoning: str | None,
                       tool_calls: Iterable[tuple[str, str, Any]], finish_reason: str | None,
                       usage: Any, limit: int | None = None) -> ChatResponse:
        where = f"{request.purpose}/{request.subject}"
        # paid failures carry their tokens too, cache hits included (deepseek_tokens)
        tokens = deepseek_tokens(usage)
        if finish_reason == "length":
            raise ProviderEmptyOutputError(f"deepseek output truncated at max_tokens="
                                           f"{limit or self._max_tokens} for {where}",
                                           raw_output=content, model_version=model_version,
                                           status="truncated", **tokens)
        calls = []
        for call_id, name, raw_args in tool_calls:
            args = deepseek_tool_args(raw_args, where=f"{where}/{name}")
            if not isinstance(args, dict):     # e.g. {"page_id": current}: the agent loop tells the model
                log.info("deepseek tool call %s arguments are not a JSON object for %s", name, where)
                calls.append(ToolCall(id=call_id, name=name, unparsed=str(raw_args)))
                continue
            calls.append(ToolCall(id=call_id, name=name, args=args))
        turn = ChatTurn(text=content or "", tool_calls=tuple(calls),
                        echo={"reasoning_content": reasoning} if reasoning else None,
                        input_tokens=tokens["input_tokens"] or 0,
                        output_tokens=tokens["output_tokens"] or 0,
                        cache_read_tokens=tokens["cache_read_tokens"] or 0,
                        cache_write_tokens=0, stop_reason=finish_reason)
        return ChatResponse(turn=turn, model_version=model_version, cost=None, **tokens)
