import json
import logging
import math
import os
import threading
import time
from collections.abc import Callable, Mapping
from datetime import UTC
from email.utils import parsedate_to_datetime
from typing import Any

from evowiki.contracts.redact import redact_secrets
from evowiki.llm.chat import (
    StreamSink,
)
from evowiki.llm.deadline import (
    DeadlineExceeded,
    HttpClientFactory,
    NoProgress,
    Progress,
    RequestCancelled,
    bounded_sdk_call,
)
from evowiki.llm.gateway import ProviderOutputError, bound_retry_timeout

CLIENT_TIMEOUT_S = 60.0


def request_timeout(stream: bool = False, env: Mapping[str, str] = os.environ) -> float:
    key = "EVOWIKI_LLM_STREAM_IDLE_SEC" if stream else "EVOWIKI_LLM_TIMEOUT_SEC"
    default = 20.0 if stream else CLIENT_TIMEOUT_S
    try:
        value = float(env.get(key, default))
    except ValueError:
        return default
    return value if math.isfinite(value) and value > 0 else default


class ProviderRefusalError(ProviderOutputError):
    default_status = "refusal"


class ProviderEmptyOutputError(ProviderOutputError):
    """No usable text: status "truncated" (max_tokens) or "empty_output"."""

    default_status = "empty_output"


class ProviderTransientError(ProviderOutputError):
    """A temporary provider failure, audited as provider_error. Before visible output the
    gateway retries twice within the request deadline. A 429 has its own wait policy."""

    default_status = "provider_error"
    retry_transient = True


def _first_choice(resp: Any, where: str) -> Any:
    """The first choice of a non-streamed OpenAI-compatible response. DeepSeek sometimes answers
    200 with no `choices` (null, or the whole body null; live harness round): that is
    no answer, a ProviderTransientError (one failed attempt, handled like a dropped connection),
    never an AttributeError deep in the caller."""
    choices = getattr(resp, "choices", None) if resp is not None else None
    if not choices:
        raise ProviderTransientError(f"deepseek returned no choices for {where}")
    return choices[0]


# The user-facing lines of a busy provider and of a request that timed out. They never name the
# provider (routing is not shown to the learner) and never say to switch model (there is nowhere
# to). The plugin shows exactly these lines (api/busy.ts).
BUSY_TEXT = "请切换模型重试"
TIMEOUT_TEXT = "请切换模型重试"


class ProviderNoticeError(ProviderTransientError):
    """A transient failure the user is told about in a fixed line: services report it as `code`
    with `user_text`. Still a transient error, so retry / fallback handling is unchanged."""

    code = ""
    text = ""

    def __init__(self, message: str = "", *, provider: str = "", **kw: Any):
        super().__init__(message, **kw)
        self.provider = provider
        self.user_text = self.text


class ProviderBusyError(ProviderNoticeError):
    """The provider is overloaded: HTTP 429 (rate / concurrency limit), or a streamed request got
    no stream event at all within its timeout (it sat queued: DeepSeek holds a queued request
    open with keep-alive comments for up to 10 minutes)."""

    code = "llm_busy"
    text = BUSY_TEXT
    retry_transient = False  # a queued stream used up its watchdog; only a 429 can retry


class ProviderTimeoutError(ProviderNoticeError):
    """The request timed out without being shown to be queued: a streamed one stalled after it
    started, a non-streamed one hit its total deadline (queued or still working, nothing tells
    them apart), or the SDK's own timeout fired."""

    code = "llm_timeout"
    text = TIMEOUT_TEXT


def notice_error(exc: BaseException | None) -> ProviderNoticeError | None:
    """The ProviderNoticeError behind `exc` (itself, or along its __cause__ / __context__ chain)."""
    seen = 0
    while exc is not None and seen < 20:
        if isinstance(exc, ProviderNoticeError):
            return exc
        exc = exc.__cause__ or exc.__context__
        seen += 1
    return None


class ProviderRejectedError(ProviderOutputError):
    """The provider refused the request itself: HTTP 401/402/403 (bad key, insufficient
    balance, no access), or Anthropic's HTTP 400 "credit balance is too low". Retrying cannot
    help, so callers must not retry. Audited as "provider_error". The message never carries the API key or any header."""

    default_status = "provider_error"

    def __init__(self, message: str = "", *, status_code: int | None = None, **kw: Any):
        super().__init__(message, **kw)
        self.status_code = status_code

    @property
    def kind(self) -> str | None:
        """bad_key (401 / 403), no_balance (402, or a balance / quota text), or None."""
        text = " ".join(str(self).split()).lower()
        if any(key in text for key in _QUOTA_CODES):
            return "quota_exhausted"
        if self.status_code == 402 or any(p in text for p in _BALANCE_PHRASES):
            return "no_balance"
        return "bad_key" if self.status_code in (401, 403) else None


class ProviderBadRequestError(ProviderOutputError):
    """The provider refused this one request (any other HTTP 4xx: a thinking block, a limit, a
    prompt too long). The model and the key are fine, so it never marks a model unusable the way
    ProviderRejectedError does; the same request fails again, so it is shown as 请切换模型重试.
    `status_code` and `body` stay on it: llm.exposure reads the provider's text."""

    default_status = "provider_error"

    def __init__(self, message: str = "", *, status_code: int, body: Any = None, **kw: Any):
        super().__init__(message, **kw)
        self.status_code = status_code
        self.body = body


# The causes a user can act on, by `failure_kind`, and what to do about each (never naming the
# provider). Any other model failure stays 「请切换模型重试」.
_QUOTA_CODES = ("insufficient_quota", "quota_exceeded", "billing_hard_limit_reached", "perday")
FAILURE_TEXT: dict[str, str] = {
    "quota_exhausted": "Model quota exhausted. Check billing or wait for the quota to reset.",
    "provider_overloaded": "The model provider is overloaded. Try again later.",
    "bad_key": "The model API key is invalid or has expired. Replace the key and try again.",
    "no_balance": "The model account balance is too low. Top it up and try again.",
    "rate_limited": "Too many model requests. Wait a moment and try again.",
    "context_too_long": "The content is longer than this model can handle. Use a model with a longer context.",
}
_CONTEXT_PHRASES = ("context length", "context_length", "maximum context", "context window",
                    "prompt is too long", "too many tokens", "input is too long")
_BALANCE_PHRASES = ("credit balance", "insufficient balance", "insufficient_quota", "quota")


def failure_kind(exc: BaseException | None) -> str | None:
    """The user-actionable cause behind `exc` (along its __cause__ / __context__ chain), a key
    of FAILURE_TEXT, or None."""
    seen = 0
    while exc is not None and seen < 20:
        if isinstance(exc, ProviderRejectedError):
            return exc.kind
        if isinstance(exc, ProviderBusyError):
            if exc.overloaded:
                return "provider_overloaded"
            if exc.rate_limited:
                return "rate_limited"
        if isinstance(exc, ProviderBadRequestError):
            text = " ".join(str(exc).split()).lower()
            if any(p in text for p in _CONTEXT_PHRASES):
                return "context_too_long"
        exc = exc.__cause__ or exc.__context__
        seen += 1
    return None


_REJECTED_CODES = frozenset({401, 402, 403})
# Anthropic reports an empty prepaid balance as HTTP 400 invalid_request_error ("Your credit
# balance is too low to access the Anthropic API ..."), not 402.
_CREDIT_BALANCE_PHRASE = "credit balance"
# httpx's TransportError: a streamed body that breaks off mid-read (the SDKs do not wrap it);
# StreamCut: a stream that ended without its final event.
_TRANSIENT_CLASS_NAMES = frozenset({"APITimeoutError", "APIConnectionError", "InternalServerError",
                                    "TransportError", "StreamCut"})
# Capacity refusals waited out like a rate limit (Retry-After, longer backoff): 429, 503 (Gemini
# "model is overloaded", seen in runs for minutes on preview models), 529 (Anthropic overloaded).
_BUSY_CODES = frozenset({429, 503, 529})
log = logging.getLogger("evowiki.llm")


def _is_transient(exc: BaseException) -> bool:
    """Timeout / connection error / 5xx, matched by class name in the MRO so neither SDK has to
    be imported here (APITimeoutError subclasses APIConnectionError in both)."""
    if any(c.__name__ in _TRANSIENT_CLASS_NAMES for c in type(exc).__mro__):
        return True
    if type(exc).__name__ == "APIError":     # openai: an `error` event inside a 200 stream
        return True
    code = getattr(exc, "status_code", None)
    # 200: anthropic raises an error event inside a streamed 200 response (e.g. overloaded)
    return (isinstance(code, int) and not isinstance(code, bool)
            and (code >= 500 or code in (408, 429, 200)))


def _is_timeout(exc: BaseException) -> bool:
    """The SDK's own timeout (APITimeoutError in either SDK, matched by name as in _is_transient)."""
    return any(c.__name__ == "APITimeoutError" for c in type(exc).__mro__)


def _status_code(exc: BaseException) -> int | None:
    code = getattr(exc, "status_code", None)
    return code if isinstance(code, int) and not isinstance(code, bool) else None


def _short_message(exc: BaseException) -> str:
    """The provider's own short error text (body.error.message, else exc.message), one line,
    at most 200 characters. Never reads headers or the request."""
    body = getattr(exc, "body", None)
    inner = body.get("error") if isinstance(body, dict) else None
    msg = inner.get("message") if isinstance(inner, dict) else None
    if not isinstance(msg, str) or not msg.strip():
        msg = (body.get("message") if isinstance(body, dict) else None) or getattr(exc, "message", None)
    if not msg and _status_code(exc) in (400, 404, 422):
        msg = str(exc)
    if not isinstance(msg, str):
        return ""
    return redact_secrets(" ".join(msg.split()))[:200]


def _is_credit_balance_error(exc: BaseException, code: int | None) -> bool:
    """HTTP 400 (BadRequestError in either SDK) whose provider text mentions the credit balance,
    looked up in body.error.message, exc.message and str(exc), case-insensitively."""
    if code != 400:
        return False
    texts = [_short_message(exc), str(exc)]
    return any(_CREDIT_BALANCE_PHRASE in " ".join(t.split()).lower() for t in texts)


def _retry_after(exc: BaseException) -> float | None:
    """Seconds until the provider allows a retry, from a delay or an HTTP-date."""
    headers = getattr(getattr(exc, "response", None), "headers", None)
    value = headers.get("retry-after", headers.get("Retry-After")) if headers is not None else None
    if not isinstance(value, str):
        return None
    try:
        delay = float(value)
        return delay if math.isfinite(delay) and delay >= 0 else None
    except (TypeError, ValueError):
        pass
    try:
        date = parsedate_to_datetime(value)
        if date.tzinfo is None:  # the HTTP asctime form omits GMT
            date = date.replace(tzinfo=UTC)
        return max(0.0, date.timestamp() - time.time())
    except (TypeError, ValueError, OverflowError, OSError):
        return None


def _html_response(response: Any) -> bool:
    headers = getattr(response, "headers", None) or {}
    if "text/html" in str(headers.get("content-type", headers.get("Content-Type", ""))).lower():
        return True
    if getattr(response, "is_stream_consumed", True) is False:
        return False
    body = response if isinstance(response, (str, bytes)) else getattr(response, "text", "")
    if isinstance(body, bytes):
        body = body.decode(errors="replace")
    return isinstance(body, str) and body.lstrip().lower().startswith(("<!doctype html", "<html"))


def _sdk_call(provider: str, request: Any, create: Callable[..., Any], **kwargs: Any) -> Any:
    try:
        response = create(**kwargs)
        if _html_response(response):
            raise ProviderTransientError(f"{provider} returned HTML instead of JSON")
        return response
    except RequestCancelled:     # the run was stopped: not a provider failure (llm.deadline)
        raise
    except Exception as exc:
        where = f"{provider} request failed for {request.purpose}/{request.subject}"
        queued = isinstance(exc, NoProgress) and not exc.started
        code = _status_code(exc)
        if (isinstance(exc, json.JSONDecodeError) or
                (code in (None, 200) and _html_response(getattr(exc, "response", None)))):
            raise ProviderTransientError(f"{where}: invalid JSON or HTML response") from exc
        detail = f"{getattr(exc, 'body', '')} {_short_message(exc)} {exc}".lower()
        if code in (400, 401, 402, 403, 429) and any(key in detail for key in _QUOTA_CODES):
            # OpenAI-compatible services answer an exhausted quota with 429: waiting cannot help
            raise ProviderRejectedError(
                f"{provider} rejected the request for {request.purpose}/{request.subject}: "
                f"HTTP {code} quota_exceeded", status_code=code) from exc
        if queued or code in _BUSY_CODES:
            why = f"NoProgress ({exc})" if queued else f"HTTP {code} {_short_message(exc)}".rstrip()
            busy = ProviderBusyError(f"{BUSY_TEXT}: {where}: {why}", provider=provider)
            busy.overloaded = code in (503, 529)
            busy.rate_limited = code == 429
            busy.retry_after = None if queued else _retry_after(exc)
            raise busy from exc
        if isinstance(exc, DeadlineExceeded) or _is_timeout(exc):
            why = f"{type(exc).__name__} ({exc})"
            timeout = ProviderTimeoutError(f"{TIMEOUT_TEXT}: {where}: {why}", provider=provider)
            timeout.retry_transient = not isinstance(exc, DeadlineExceeded)
            raise timeout from exc
        if _is_transient(exc):
            raise ProviderTransientError(
                f"{provider} request failed for {request.purpose}/{request.subject}: "
                f"{type(exc).__name__} {_short_message(exc)}".rstrip()) from exc
        if code in _REJECTED_CODES or _is_credit_balance_error(exc, code):
            detail = _short_message(exc)
            raise ProviderRejectedError(
                f"{provider} rejected the request for {request.purpose}/{request.subject}: "
                f"HTTP {code}" + (f" {detail}" if detail else ""),
                status_code=code) from exc
        if code is not None and 400 <= code < 500:
            detail = _short_message(exc)
            raise ProviderBadRequestError(
                f"{provider} refused the request for {request.purpose}/{request.subject}: "
                f"HTTP {code}" + (f" {detail}" if detail else ""),
                status_code=code, body=getattr(exc, "body", None)) from exc
        raise


def _part_label(part: Any) -> str:
    if part.kind == "doc":
        return f"【附件：{part.title}（source_id={part.source_id}）】\n{part.text}"
    return part.text


def first_byte_timeout(env: Mapping[str, str] | None = None) -> float | None:
    """Optional distinct first-byte wait for streamed calls (`EVOWIKI_LLM_FIRST_BYTE_SEC`);
    None keeps the stream idle timeout unless explicitly configured."""
    source = os.environ if env is None else env
    raw = source.get("EVOWIKI_LLM_FIRST_BYTE_SEC", "").strip()
    if not raw:
        return None
    try:
        value = float(raw)
        return value if math.isfinite(value) and value > 0 else None
    except ValueError:
        return None


def stream_total_timeout(env: Mapping[str, str] | None = None) -> float | None:
    """Optional overall wall-clock ceiling across a streamed call (`EVOWIKI_LLM_STREAM_TOTAL_SEC`);
    None leaves actively progressing streams bounded by first-byte and inter-chunk idle timeouts."""
    source = os.environ if env is None else env
    raw = source.get("EVOWIKI_LLM_STREAM_TOTAL_SEC", "").strip()
    if not raw:
        return None
    try:
        value = float(raw)
        return value if math.isfinite(value) and value > 0 else None
    except ValueError:
        return None


def _bounded_create(provider: str, client: Any, request: Any,
                    pick: Callable[[Any], Callable[..., Any]],
                    timeout_for: Callable[[str], float] | None,
                    http_client_factory: HttpClientFactory | None,
                    progress: Progress | None = None, **kwargs: Any) -> Any:
    """One SDK request with layered timeouts: non-streamed calls use a total deadline (bounded
    across retries); streamed calls separate first-byte wait, inter-chunk idle timeout, and an
    optional overall wall-clock ceiling (`EVOWIKI_LLM_STREAM_TOTAL_SEC`)."""
    seconds = request_timeout(progress is not None)
    purpose_limit = timeout_for(request.purpose) if timeout_for is not None else None
    if purpose_limit is not None:
        # A non-streamed answer shows no progress, so its total is the purpose's own time (a page's sections take longer
        # than a minute on a slow provider) unless the owner set one; the default is for a call with no purpose time.
        own_total = progress is None and not os.environ.get("EVOWIKI_LLM_TIMEOUT_SEC", "").strip()
        seconds = purpose_limit if own_total else min(seconds, purpose_limit)
    first_byte_s: float | None = None
    total_s: float | None = None
    if progress is not None:
        fb = first_byte_timeout()
        if fb is not None:
            first_byte_s = min(fb, purpose_limit) if purpose_limit is not None else fb
        total_s = stream_total_timeout()
    timeout = bound_retry_timeout(seconds) if progress is None else seconds

    def create(**kw: Any) -> Any:
        if timeout <= 0 < seconds:
            raise DeadlineExceeded(seconds)
        return bounded_sdk_call(client, lambda c: pick(c)(**kw), timeout, http_client_factory,
                                progress, first_byte_s=first_byte_s, total_s=total_s)

    return _sdk_call(provider, request, create, timeout=timeout, **kwargs)


class StreamCut(Exception):
    """A streamed reply ended without its end marker (no finish / stop reason): the connection
    was cut. Never taken as a complete answer (transient, like a dropped connection)."""


class _Gate:
    """The live text of one streamed call goes through here. Closed by the caller once the
    (deadline-bounded) request returned or raised, so a worker that is still being aborted
    never streams more. A sink that fails is logged and switched off: the live text is a
    preview, the answer itself comes from the finished response."""

    def __init__(self, sink: StreamSink):
        self._sink = sink
        self._lock = threading.Lock()
        self._open = True

    def __call__(self, chunk: str | None) -> None:
        if not chunk:
            return
        with self._lock:
            if not self._open:
                return
            try:
                self._sink.text(chunk)
            except Exception:  # see the class doc
                log.warning("live text sink failed; streaming off for this call", exc_info=True)
                self._open = False

    def close(self) -> None:
        with self._lock:
            self._open = False


class _NoSink:
    """A streamed call whose text nobody watches (a JSON `complete`): only its progress counts."""

    def text(self, chunk: str) -> None:
        pass
