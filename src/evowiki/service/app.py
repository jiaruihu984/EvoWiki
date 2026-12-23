"""FastAPI application factory and domain-error → HTTP status mapping."""

import functools
import json
import logging
import os
import threading
from collections import deque
from collections.abc import Iterable
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, Response
from python_multipart import MultipartParser
from python_multipart.exceptions import MultipartParseError
from python_multipart.multipart import parse_options_header
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import Headers
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.middleware.trustedhost import TrustedHostMiddleware
from starlette.types import ASGIApp, Receive, Scope, Send

from evowiki.actions.ledger import NotDecidable
from evowiki.agent.effects import EffectConflict
from evowiki.agent.lifecycle import DRAINED
from evowiki.assistant.service import SessionBusy
from evowiki.assistant.turn_runs import AssistantUnavailable
from evowiki.bot.prompts import PromptInvalid
from evowiki.bot.suggestions import BotConflict
from evowiki.contracts.memory import ForgetBusy
from evowiki.i18n import language_context, tr
from evowiki.llm import run_context
from evowiki.llm.providers.base import (
    FAILURE_TEXT,
    ProviderBusyError,
    ProviderTimeoutError,
    failure_kind,
    notice_error,
)
from evowiki.llm.usage import BudgetExceededError, ModelUnavailableError
from evowiki.llm.usage_control import UnsupportedReasoning
from evowiki.memory.forget import ForgetUnavailable
from evowiki.memory.tombstone import LedgerError
from evowiki.release import VERSION
from evowiki.rules.authority import RuleAuthorityError
from evowiki.runtime.llm_calls import LLMFailed, LLMUnavailable
from evowiki.service import (
    routes_assistant,
    routes_bot,
    routes_components,
    routes_exam,
    routes_health,
    routes_memory,
    routes_prompts,
    routes_reading,
    routes_refine,
    routes_revise,
    routes_setup,
    routes_sources,
    routes_teach,
    routes_usage,
    routes_users,
    routes_wiki,
)
from evowiki.service.deps import Services
from evowiki.service.drain import DrainMiddleware, RequestGate
from evowiki.service.request_boundary import OriginMiddleware, allowed_hosts
from evowiki.service.sse import Answered
from evowiki.store.db import StateConflict
from evowiki.store.trace import PgTraceSink
from evowiki.store.usage import BudgetNotConfirmed
from evowiki.store.users import UserExists
from evowiki.wikiapp.repo import WikiConflict, WikiInvalid
from evowiki.wikiapp.teachspec import SpecInvalid

# Starlette picks a handler by walking the exception's MRO, so the most specific registered
# class wins regardless of order (UserExists → 409; a bare KeyError → LookupError → 404).
log = logging.getLogger(__name__)

_STATUS: tuple[tuple[type[BaseException], int], ...] = (
    (ForgetBusy, 409), (ModelUnavailableError, 503), (UnsupportedReasoning, 422),
    (WikiConflict, 409), (LLMUnavailable, 503), (LLMFailed, 502), (WikiInvalid, 422),
    (SpecInvalid, 422), (PromptInvalid, 422), (RuleAuthorityError, 409),
    (UserExists, 409), (StateConflict, 409),
    (SessionBusy, 409), (AssistantUnavailable, 503),
    (BotConflict, 409), (NotDecidable, 409), (EffectConflict, 409),
    (PermissionError, 403),
    (NotImplementedError, 501),
    (BudgetNotConfirmed, 403), (BudgetExceededError, 429),
    (ProviderBusyError, 503),
    (ForgetUnavailable, 503), (LedgerError, 503),
    (ProviderTimeoutError, 504),
    (LookupError, 404),
)
# The user-facing `detail` of a mapped error (what failed + what to do; never the raw
# exception text, which can carry ids, English or internals; that goes to the log). Status codes are unchanged.
_DETAIL: dict[type[BaseException], str] = {
    ForgetBusy: "Memory is busy with a deletion request. Try again shortly.",
    ModelUnavailableError: "The selected model is unavailable. Switch models and try again.",
    UnsupportedReasoning: "This model does not support this reasoning level.",
    AssistantUnavailable: 'Switch models and try again.',
    LLMUnavailable: 'Switch models and try again.',
    LLMFailed: 'Switch models and try again.',
    WikiConflict: 'This content changed elsewhere. Refresh and try again.',
    EffectConflict: 'This content changed elsewhere. Refresh and try again.',
    WikiInvalid: 'Could not save. Check the content and try again.',
    SpecInvalid: 'Could not save. Check the content and try again.',
    RuleAuthorityError: 'This rule cannot be changed now. Refresh to check its status.',
    PromptInvalid: 'Could not save. Check the content and try again.',
    UserExists: 'This user already exists.',
    SessionBusy: 'The previous turn is still running.',
    BotConflict: 'This action was already handled. Refresh to check its status.',
    NotDecidable: 'This change cannot be accepted or rejected now.',
    PermissionError: 'You do not have permission for this action.',
    NotImplementedError: 'This feature is not available yet.',
    LookupError: 'This item was not found. It may have been deleted.',
    ForgetUnavailable: 'The deletion could not be completed. Try again.',
    LedgerError: 'Memory is temporarily unavailable. Try again later.',
}

def _public_error(exc: BaseException) -> BaseException:
    """Preserve an explicitly declared public error across domain wrapper exceptions."""
    current = exc
    seen: set[int] = set()
    while current is not None and id(current) not in seen:
        if isinstance(getattr(current, "public_message", None), str):
            return current
        seen.add(id(current))
        current = current.__cause__
    return exc


def _detail(exc: BaseException, *, lang: str = "zh", details: dict[type[BaseException], str] = _DETAIL) -> str:
    """Only declared public messages cross the error boundary; exception text stays in logs."""
    public = _public_error(exc)
    message = getattr(public, "public_message", None)
    params = getattr(public, "params", {})
    if isinstance(message, str):
        return tr(message, lang=lang, **params)
    for cls in type(exc).__mro__:
        if cls in details:
            return tr(details[cls], lang=lang)
    return tr("The action failed. Try again.", lang=lang)


def _request_language(request: Request) -> str:
    if locale := getattr(request.state, "language", None):
        return locale
    uid = request.headers.get("x-evowiki-user")
    pool = getattr(request.app.state.services, "pool", None)
    if uid and pool is not None:  # router-only applications have no account store
        from evowiki.store.wiki import cached_wiki_language
        if locale := cached_wiki_language(pool, uid):
            return locale
    return "en" if request.headers.get("accept-language", "").lower().startswith("en") else "zh"


def _has_null(value: object) -> bool:
    if isinstance(value, str):
        return "\x00" in value
    if isinstance(value, list):
        return any(map(_has_null, value))
    if isinstance(value, dict):
        return any(map(_has_null, value)) or any(map(_has_null, value.values()))
    return False


def _multipart_null(content_type: str, chunks: Iterable[bytes]) -> bool:
    _, options = parse_options_header(content_type)
    if not options.get(b"boundary"):
        return False
    is_file = invalid = False
    field, value = bytearray(), bytearray()

    def header_field(data, start, end):
        field.extend(data[start:end])

    def header_value(data, start, end):
        value.extend(data[start:end])

    def header_end():
        nonlocal is_file, invalid
        invalid |= b"\x00" in field or b"\x00" in value
        if field.lower() == b"content-disposition":
            _, params = parse_options_header(bytes(value))
            is_file = b"filename" in params
            invalid |= any(b"%00" in params.get(k, b"") for k in (b"name", b"filename"))
        field.clear()
        value.clear()

    def part_data(data, start, end):
        nonlocal invalid
        if not is_file:
            invalid |= data.find(b"\x00", start, end) >= 0

    def part_begin():
        nonlocal is_file
        is_file = False

    parser = MultipartParser(options[b"boundary"], {
        "on_part_begin": part_begin, "on_header_field": header_field, "on_header_value": header_value,
        "on_header_end": header_end, "on_part_data": part_data,
    })
    try:
        for chunk in chunks:
            parser.write(chunk)
            if invalid:
                return True
        parser.finalize()
    except MultipartParseError:
        # Let the route handle malformed forms.
        pass
    return invalid


def _invalid_body(media: str, content_type: str, chunks: Iterable[bytes]) -> bool:
    if media == "multipart/form-data":
        return _multipart_null(content_type, chunks)
    body = b"".join(chunks)
    if b"\x00" in body or (media == "application/x-www-form-urlencoded" and b"%00" in body):
        return True
    if media == "application/json" or media.endswith("+json"):
        try:
            return _has_null(json.loads(body))
        except (ValueError, RecursionError):
            pass  # preserve downstream validation of malformed JSON
    return False


class NullByteMiddleware:
    def __init__(self, app: ASGIApp):
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            return await self.app(scope, receive, send)

        async def reject():
            message = "请求包含非法空字符"
            response = JSONResponse({"error": "invalid_input", "code": "invalid_input",
                                     "message": message, "detail": message}, status_code=422)
            await response(scope, receive, send)

        for key in ("path", "raw_path", "query_string"):
            value = scope.get(key) or b""
            if isinstance(value, str):
                value = value.encode()
            if b"\x00" in value or b"%00" in value:
                return await reject()

        content_type = Headers(scope=scope).get("content-type", "")
        media = content_type.partition(";")[0].strip().lower()
        if not (media.startswith("text/") or media.endswith("+json") or media in {
                "application/json", "application/x-www-form-urlencoded", "multipart/form-data"}):
            return await self.app(scope, receive, send)

        messages = deque()
        while True:
            event = await receive()
            messages.append(event)
            if not event.get("more_body", False):
                break
        if _invalid_body(media, content_type, (m["body"] for m in messages if m.get("body"))):
            return await reject()

        async def replay():
            return messages.popleft() if messages else await receive()

        await self.app(scope, replay, send)


def create_app(services: Services, extra_hosts: tuple[str, ...] = ()) -> FastAPI:
    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        # every model call of a user is a step of a traced run while the app runs
        # (llm/run_context.py); the previous store is back on exit,
        # a failed startup included
        prev = run_context.configured()
        run_context.configure(PgTraceSink(services.pool, services.clock))
        try:
            async with _running(_app):
                yield
        finally:
            run_context.configure(prev)

    @asynccontextmanager
    async def _running(_app: FastAPI):
        # DBOS is launched with the app (recovery of pending page runs happens at launch) and shut
        # down on exit; without `services.durable` (tests with inline runs) nothing is launched.
        # start / stop run in a worker thread: the sweeps and after-launch hooks use DBOS's sync
        # API, which DBOS refuses on a thread with a running event loop (this one). A raising start
        # propagates unchanged and aborts startup (fail closed).
        runtime_lock = threading.Lock()
        runtime_started = False
        runtime_closing = False
        rt_started = False
        reembed = None
        exporting = None
        backing = None

        def activate_runtime() -> bool:
            nonlocal runtime_started, rt_started, reembed, exporting, backing
            with runtime_lock:
                if runtime_closing:
                    return False
                if runtime_started:
                    return True
                rt = services.durable
                if rt is not None:
                    if not rt_started:
                        from evowiki.service.deps import page_deps
                        from evowiki.service.refine_runs import fail_swept_job
                        a = services.assistant
                        deps = page_deps(services)
                        sweep = getattr(services.runs, "sweep", None)
                        rt.start(
                            deps,
                            sweep=None if sweep is None else functools.partial(
                                sweep, on_closed=functools.partial(fail_swept_job, services)),
                            assistant=a if a is not None and a.durable else None,
                        )
                        rt_started = True
                    # vectors of an older embedding model are re-embedded in the background (only with the
                    # durable runtime, i.e. the real service; tests call `reembed_stale` directly)
                    if reembed is None:
                        from evowiki.sources.reembed import start_background
                        reembed = start_background(services.pool, services.material_embedder)
                    # the OTel export to a local Phoenix (obs/exporter.py): only the real service, and only
                    # with EVOWIKI_OTEL_ENDPOINT set
                    if exporting is None:
                        from evowiki.obs import exporter as otel
                        if (cfg := otel.ExportConfig.from_env()) is not None:
                            exporting = otel.start_background(
                                otel.build(services.pool, cfg, services.clock), cfg.every)
                    # the daily database backup (service/backup.py): only the real service; a failure is logged, never fatal
                    if backing is None:
                        from pathlib import Path

                        from evowiki.service import backup
                        instance_root = os.environ.get("EVOWIKI_INSTANCE_ROOT")
                        env_file = Path(instance_root) / ".env" if instance_root else None
                        if (bcfg := backup.BackupConfig.from_env(os.environ, env_file=env_file)) is not None:
                            backing = backup.start_background(bcfg, services.clock)
                runtime_started = True
                return True

        def stop_runtime() -> None:
            nonlocal runtime_closing, rt_started
            with runtime_lock:
                runtime_closing = True
                if backing is not None:
                    backing[1].set()
                if exporting is not None:
                    exporting[1].set()
                if reembed is not None:
                    reembed[1].set()
                should_stop = rt_started
                rt_started = False
            try:
                if should_stop and services.durable is not None:
                    services.durable.stop()
            finally:
                assistant = getattr(services, "assistant", None)
                if assistant is not None and callable(getattr(assistant, "shutdown", None)):
                    try:
                        assistant.shutdown()
                    except Exception:
                        log.exception("assistant shutdown failed during runtime stop")
                prefetcher = getattr(services, "page_fit_prefetcher", None)
                if prefetcher is not None and callable(getattr(prefetcher, "shutdown", None)):
                    try:
                        prefetcher.shutdown()
                    except Exception:
                        log.exception("page_fit_prefetcher shutdown failed during runtime stop")

        forgetting = None
        forget = getattr(services, "forget", None)
        app.state.memory_ready = False
        app.state.forget_left = []           # deletions with rows still stored: retried, nothing is closed
        if forget is not None and getattr(services, "forget_ledger", None) is not None:
            from evowiki.memory import tombstone
            from evowiki.memory.migration import migrate_existing_users

            def open_memory() -> bool:
                migrate_existing_users(services.pool, services.memory_files, services.clock())
                return activate_runtime()

            try:
                report = await run_in_threadpool(tombstone.reconcile, services.pool,
                                                 services.forget_ledger, forget)
            except Exception:
                log.exception("forget reconcile failed at startup; wiki and assistant stay closed")
            else:
                app.state.forget_left = report.left
                await run_in_threadpool(open_memory)
                app.state.memory_ready = True
            forgetting = tombstone.start_background(
                app.state, services.pool, services.forget_ledger, forget,
                on_ready=open_memory)
        elif forget is None:
            await run_in_threadpool(activate_runtime)
            app.state.memory_ready = True
        try:
            yield
        finally:
            if forgetting is not None:
                forgetting[1].set()
            await run_in_threadpool(stop_runtime)

    app = FastAPI(title="EvoWiki", version=VERSION, lifespan=lifespan)
    app.state.services = services
    # False until the forget reconcile ran through (set in lifespan); no delete flow wired: open
    app.state.memory_ready = getattr(services, "forget", None) is None

    @app.middleware("http")
    async def memory_gate(request: Request, call_next):
        request.state.language = await run_in_threadpool(_request_language, request)
        with language_context(request.state.language):
            if not request.app.state.memory_ready and request.url.path.startswith(("/assistant", "/wiki")):
                return JSONResponse(status_code=503, content={"detail": tr("Checking deletion records. Try again shortly.",
                                                                      lang=request.state.language),
                                                           "code": "memory_unavailable", "params": {}})
            return await call_next(request)
    gate = RequestGate(DRAINED)
    app.state.request_gate = gate
    app.add_middleware(DrainMiddleware, gate=gate)
    app.add_middleware(OriginMiddleware)
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=[*allowed_hosts(), *extra_hosts], www_redirect=False)
    app.add_middleware(NullByteMiddleware)
    for module in (routes_users, routes_wiki, routes_teach, routes_assistant, routes_memory, routes_usage, routes_refine,
                   routes_components, routes_bot, routes_reading, routes_prompts,
                   routes_sources, routes_revise, routes_health, routes_exam, routes_setup):
        app.include_router(module.router)
    statuses = _STATUS
    details = _DETAIL.copy()
    if getattr(services, "enable_lab", False):
        from evowiki.service import routes_harness, routes_rsi
        from evowiki.service.rsi_runs import CycleBusy, NotUndoable
        app.include_router(routes_rsi.router)
        app.include_router(routes_harness.router)
        statuses = (*statuses, (NotUndoable, 409), (CycleBusy, 409))
        details[NotUndoable] = "This change cannot be undone now."
        details[CycleBusy] = "An improvement run is already in progress."
    # in-flight DBOS workflows for /health (tests replace it; without a durable runtime there are none)
    app.state.in_flight = routes_health.dbos_in_flight if getattr(services, "durable", None) is not None else (lambda: 0)

    for exc_type, status in statuses:
        async def handler(request: Request, exc: BaseException, status: int = status):
            if (kind := failure_kind(exc)) is not None:     # a cause the user can act on
                log.warning("%s %s → %d: %s", request.method, request.url.path, status, f"{type(exc).__name__}: {exc}")
                return JSONResponse(status_code=status, content={
                    "detail": tr(FAILURE_TEXT[kind], lang=_request_language(request)),
                    "code": f"llm_{kind}", "params": {}})
            notice = notice_error(exc)   # e.g. an LLMFailed raised from a busy provider
            if notice is not None:
                return JSONResponse(status_code=503 if notice.code == "llm_busy" else 504,
                                    content={"detail": tr("The model service is busy. Try again." if notice.code == "llm_busy"
                                                          else "The model service timed out. Try again.",
                                                          lang=_request_language(request)),
                                             "code": notice.code, "params": {}})
            detail = _detail(exc, lang=_request_language(request), details=details)
            if type(exc) is KeyError:   # usually a bug (a missing dict key), read as "not found": keep its traceback
                log.error("%s %s → %d: KeyError %s", request.method, request.url.path, status, exc, exc_info=exc)
            elif detail != str(exc).strip():
                log.warning("%s %s → %d: %s", request.method, request.url.path, status, f"{type(exc).__name__}: {exc}")
            public = _public_error(exc)
            content = {"detail": detail, "code": getattr(public, "error_code", None) or type(exc).__name__,
                       "params": getattr(public, "params", {})}
            code = getattr(public, "error_code", None)   # a machine code clients branch on (e.g. patches_off)
            if isinstance(code, str) and code:
                content["code"] = code
            return JSONResponse(status_code=status, content=content)
        app.add_exception_handler(exc_type, handler)

    async def public_http_error(request: Request, exc: StarletteHTTPException):
        lang = _request_language(request)
        public = _public_error(exc)
        if public is not exc:
            code = getattr(public, "error_code", None) or f"http_{exc.status_code}"
            params = getattr(public, "params", {})
            detail = _detail(public, lang=lang, details=details)
        elif isinstance(exc.detail, dict):
            code = str(exc.detail.get("code") or f"http_{exc.status_code}")
            params = exc.detail.get("params", {})
            messages = {"rsi_setup_incomplete": "Complete the missing RSI configuration in settings.",
                        "forge_globally_disabled": "Tool and code generation is disabled for this instance."}
            detail = tr(str(exc.detail.get("message") or messages.get(code, "The action failed. Check your settings and try again.")), lang=lang, **params)
        else:
            code, params = f"http_{exc.status_code}", {}
            detail = tr(str(exc.detail), lang=lang)
        return JSONResponse(status_code=exc.status_code,
                            content={"code": code, "params": params, "detail": detail},
                            headers=exc.headers)
    app.add_exception_handler(StarletteHTTPException, public_http_error)

    async def invalid_request(request: Request, exc: RequestValidationError):
        # Only schema-declared field names cross this boundary; never input values, custom
        # validator text, dictionary keys, credentials or Pydantic's raw error context.
        declared: set[str] = set()
        dependant = getattr(request.scope.get("route"), "dependant", None)
        for field in getattr(dependant, "body_params", ()):
            model = getattr(getattr(field, "field_info", None), "annotation", None)
            declared.update(getattr(model, "model_fields", {}))
        params = {getattr(f, "alias", None) for kind in ("query_params", "path_params")
                  for f in getattr(dependant, kind, ())}
        # a nested body error names its top-level field; a query / path error its parameter
        fields = sorted({str(error["loc"][1]) for error in exc.errors() if len(error["loc"]) > 1 and (
            (error["loc"][0] == "body" and error["loc"][1] in declared)
            or (error["loc"][0] in ("query", "path") and error["loc"][1] in params))})
        public = {
            "source_title_empty": ("A material name cannot be empty.", {}),
            "source_title_too_long": ("A material name can contain at most {limit} characters.", {"limit": 200}),
        }
        for error in exc.errors():
            loc = error["loc"]
            if error["type"] in public and len(loc) == 2 and loc[0] == "body" and loc[1] == "title" and "title" in declared:
                message, limits = public[error["type"]]
                if error["type"] == "source_title_too_long":
                    ctx_limit = (error.get("ctx") or {}).get("limit")
                    if isinstance(ctx_limit, int):
                        limits = {"limit": ctx_limit}
                params = {"field": "title", **limits}
                return JSONResponse(status_code=422, content={
                    "code": error["type"], "params": params,
                    "detail": tr(message, lang=_request_language(request), **params)})
        return JSONResponse(status_code=422, content={
            "code": "invalid_request", "params": {"fields": fields},
            "detail": tr("Check the highlighted fields and try again." if fields else "The action failed. Try again.",
                         lang=_request_language(request))})
    app.add_exception_handler(RequestValidationError, invalid_request)

    async def answered(_request: Request, exc: BaseException) -> Response:
        assert isinstance(exc, Answered)
        return exc.response
    app.add_exception_handler(Answered, answered)   # a stream route that answers without a stream

    async def unexpected(request: Request, exc: Exception) -> Response:
        # what no handler above maps (a bug): the same JSON shape as every other error, so the
        # client shows its line instead of failing to parse a plain-text 500; the cause is logged
        log.error("%s %s → 500", request.method, request.url.path, exc_info=exc)
        if (kind := failure_kind(exc)) is not None:    # a provider error no domain error wrapped
            return JSONResponse(status_code=502, content={
                "code": f"llm_{kind}", "params": {},
                "detail": tr(FAILURE_TEXT[kind], lang=_request_language(request))})
        return JSONResponse(status_code=500, content={
            "code": "internal", "params": {},
            "detail": tr("The action failed. Try again.", lang=_request_language(request))})
    app.add_exception_handler(Exception, unexpected)
    return app
