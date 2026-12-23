"""Service wiring: the process-wide Services bundle and FastAPI dependencies."""

# ruff: noqa: F401  -- compatibility re-exports
import logging
import os
import threading
import uuid
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Annotated, Any

from fastapi import Header, Request
from psycopg_pool import ConnectionPool

from evowiki.actions.ledger import ActionLedger, ActionRefused, ActionRow
from evowiki.agent import dbos_app
from evowiki.agent.tools import ToolContext
from evowiki.assistant.attachments import PgAttachmentReader
from evowiki.assistant.citations import PgCitationReader
from evowiki.assistant.edit_executor import KIND as ASSISTANT_EDIT
from evowiki.assistant.edit_executor import AssistantEditExecutor
from evowiki.assistant.loop.context import TurnDeps
from evowiki.assistant.loop.prompts import PURPOSE as ASSISTANT_PURPOSE
from evowiki.assistant.pg_store import PgSessionStore
from evowiki.assistant.rating_gaps import RatingGaps
from evowiki.assistant.service import AssistantService
from evowiki.assistant.tools.actions.common import ActionDeps, Imported, ImportFailed, ImportRequest
from evowiki.assistant.turn_runs import DbosTurnRuns, TurnRuns
from evowiki.assistant.wiki import WikiApplier, WikiData, WikiTools
from evowiki.bot import prompts
from evowiki.bot.change_source import LedgerChangeSource
from evowiki.bot.diffs import Names
from evowiki.bot.executors import PreferenceExecutor, PromptOverrideExecutor, RsiExecutor
from evowiki.bot.executors_assistant import (
    register_assistant_executors,
)
from evowiki.bot.executors_hand import HandEditExecutor
from evowiki.bot.executors_revise import PageReviseExecutor
from evowiki.bot.executors_write import BotWriteExecutor
from evowiki.bot.path_actions import KIND as PATH_EDIT
from evowiki.bot.path_actions import PathEditExecutor
from evowiki.bot.practice import DeepPracticeWriter, PracticeDraft
from evowiki.bot.revise_schemas import revise_source_ids
from evowiki.clock import Clock, SystemClock
from evowiki.contracts.harness_pack import HarnessPack, HarnessSource
from evowiki.deep.images import HttpxHttp, OpenImages
from evowiki.deep.llm import DeepLLM
from evowiki.deep.render import PlaywrightChecker
from evowiki.deep.store import AssetStore, PgAssetStore, PgJobStore, PgLibrary
from evowiki.deep.writer import PageWriter
from evowiki.goals.profile_note import owned_lines
from evowiki.llm.catalog import PROVIDERS, model_specs, supports_images
from evowiki.llm.gateway import Gateway
from evowiki.llm.live_models import live_prices
from evowiki.llm.models import GatewayConfig, ModelRef
from evowiki.llm.prices import PriceTable, runtime_prices
from evowiki.llm.usage import Account, Area, UsageMeter
from evowiki.llm.usage_control import ModelPick, UsageControl
from evowiki.memory.files_store import PgMemoryFileStore
from evowiki.memory.forget import ForgetService, RsiHarnessForget, S3SpecForget
from evowiki.memory.forget_fact import KIND as MEMORY_FORGET
from evowiki.memory.forget_fact import MemoryForgetExecutor
from evowiki.memory.ports import MemoryPorts
from evowiki.memory.search import authority_status
from evowiki.memory.store import PgMemoryStore
from evowiki.memory.tombstone import Ledger, ledger_path
from evowiki.profile.store import PgProfileStore
from evowiki.retrieval.embed import (
    Embedder,
    FastEmbedEmbedder,
    QwenSourceEmbedder,
    embedder_from_env,
    source_embedder_from_env,
)
from evowiki.runtime.context import RuntimeContext, prepare_runtime
from evowiki.runtime.llm import (
    RUNTIME_RECORD_MAX_ATTEMPTS,
    provider_config_problem,
    runtime_env,
    runtime_gateway_config,
    runtime_providers,
)
from evowiki.runtime.llm_calls import CountingGateway
from evowiki.runtime.models import (
    ModelChoice,
    default_model,
    runtime_model_configs,
    runtime_writer_configs,
)
from evowiki.runtime.policy import PolicyBundle
from evowiki.runtime.usage import (
    area_default_configs,
    runtime_deep_config,
)
from evowiki.service.wiring.assistant_wiring import (
    ForgeToolFactory,
    _NoForgeModel,
    build_assistant,
    build_forge,
    durable_turns,
    forge_factory,
)
from evowiki.service.wiring.bg_wiring import (
    DurableRuntime,
    _writer_off_peak,
)
from evowiki.service.wiring.llm_wiring import (
    _model_gateway,
    _sees,
    build_deep,
    build_page_readers,
    lab_enabled,
    user_model,
)
from evowiki.service.wiring.page_wiring import (
    _merged,
    _sources_llm,
    assistant_await_materials,
    assistant_illustrate,
    assistant_import,
    assistant_practice,
    assistant_revise,
    exam_deps,
    import_deps,
    match_deps,
    naming_deps,
    page_deps,
    practice_writer,
    register_page_actions,
    register_revise,
    restart_revise,
)
from evowiki.service.wiring.store_wiring import (
    Services,
    asset_title,
    build_forget,
    check_user,
    current_user,
    default_new_id,
    get_services,
    graph_change_sources,
    harness_change_sources,
    ledger_names,
    ledger_stale,
)
from evowiki.sources.add_source import AddRefused, NotOneInput, Unreadable, add_source
from evowiki.sources.cleanup import sweep_ask_attachments
from evowiki.sources.excerpts import PooledSourceExcerpts
from evowiki.sources.importer import ImportDeps, LayoutParser
from evowiki.sources.layout_client import ENV_BACKEND, ENV_PYTHON, LayoutWorker
from evowiki.sources.parse import default_fetcher
from evowiki.sources.reader import PooledSourceReader
from evowiki.sources.runs import (
    ASK_QUEUE,
    SOURCE_QUEUE,
    TEXT_QUEUE,
    DbosSourceRuns,
    NoSourceRuns,
    SourceRuns,
)
from evowiki.sources.runs import (
    register_queue as register_source_queue,
)
from evowiki.sources.uses import RunNotStarted, await_layout, start_unstarted
from evowiki.sources.vision import NoVision, VisionReader
from evowiki.sources.vision_pages import (
    PgTranscriptStore,
    TranscriptCache,
    VisionPages,
    VisionTranscriber,
)
from evowiki.store import bot as bot_store
from evowiki.store import pinned
from evowiki.store.db import database_url, make_pool
from evowiki.store.harness import pack_reader
from evowiki.store.llm_logs import PgAttemptLog, PgCallLog
from evowiki.store.retention import RetentionPolicy
from evowiki.store.trace import PgRequestLog, PgTraceSink
from evowiki.store.usage import PgUsageMeter, area_model_pick, usage_tz
from evowiki.store.users import UnknownUser, get_user
from evowiki.wikiapp import progress, source_events
from evowiki.wikiapp.graph_changes import GraphChanges
from evowiki.wikiapp.hand_edit import KIND as HAND_EDIT
from evowiki.wikiapp.llm import GatewayJsonLLM, require
from evowiki.wikiapp.organize import Writing
from evowiki.wikiapp.page_run_store import PgPageRunStore
from evowiki.wikiapp.page_runs import PAGE_QUEUE, DbosPageRuns, NoPageRuns, PageRuns, register_queue
from evowiki.wikiapp.path_edits import off_path_changed, on_path_changed
from evowiki.wikiapp.reading import reanchor_readings
from evowiki.wikiapp.refine_service import DeepService
from evowiki.wikiapp.refine_spec import WikiSpecSource
from evowiki.wikiapp.repo import PgRepo, TurnRepo
from evowiki.wikiapp.revise import KIND as PAGE_REVISE
from evowiki.wikiapp.source_exam_flow import ExamDeps
from evowiki.wikiapp.source_freshness_flow import check_freshness
from evowiki.wikiapp.source_revise import start_revise
from evowiki.wikiapp.spec_store import RepoSpecRegistry
from evowiki.wikiapp.stale import stale_counts
from evowiki.wikiapp.write_queue import PgIdleEnv, WriteQueue

log = logging.getLogger("evowiki.service")


def build_services(env: Mapping[str, str] = os.environ, *, clock: Clock | None = None) -> Services:
    clock = clock or SystemClock()
    health_since = clock()
    enable_lab = lab_enabled(env)
    env = runtime_env(env)
    runtime_gateway_config(env)  # validate before opening the pool
    tz = usage_tz(env)  # a bad EVOWIKI_USAGE_TZ fails before the pool
    pool = make_pool(database_url(env))
    try:
        ctx = prepare_runtime(pool, PolicyBundle.default(), clock())
        embedder = embedder_from_env(env)
        source_embedder = source_embedder_from_env(env, embedder)
        if isinstance(embedder, FastEmbedEmbedder) and embedder.on_gpu:
            try:   # a CUDA session that fell back to the CPU: refuse to start (fail closed)
                embedder.check_gpu()
            except Exception:
                log.exception("GPU embedder (EVOWIKI_EMBED_PROVIDERS=cuda) failed to load")
                raise
        if isinstance(source_embedder, QwenSourceEmbedder):
            source_embedder.check_gpu()
    except BaseException:
        pool.close()
        raise
    ledger = ActionLedger(pool, clock, default_new_id, executors={})
    ledger.register("preference", PreferenceExecutor(clock))
    ledger.register(PATH_EDIT, PathEditExecutor(PgRepo(pool), clock, default_new_id))
    ledger.register(prompts.KIND, PromptOverrideExecutor(clock))
    harness = pack_reader(pool)                            # the user's pack: read per marked call
    ledger.register(MEMORY_FORGET, MemoryForgetExecutor(pool, PgMemoryStore(pool), ledger, clock))
    forget_ledger, forget = build_forget(env, pool, clock)
    library = PgLibrary(pool)
    transcript_cache = TranscriptCache()
    transcript_store = PgTranscriptStore(pool, clock=clock)
    # single shared PgMemoryFileStore instance across Services / assistant / deep / planner.
    memory_files = PgMemoryFileStore(pool)

    def wire(env, health_since):
        gateway, choice, forge_gateway, (config, providers, prices, meter) = _model_gateway(
            env, pool, clock, health_since, enable_lab)
        routable = choice.configs
        deep_config = runtime_deep_config(env)
        writer_configs = runtime_writer_configs(env)          # the writer of each pickable model
        forge = build_forge(pool, forge_gateway, embedder, clock) if enable_lab else None
        local, claude, layout = build_page_readers(env, pool, meter,
                                                   prices, providers, clock,
                                                   prefer=config.generator.provider,
                                                   gateway=gateway)
        assistant = None
        if gateway is not None:
            # Explicit vision role (Scheme A + V1): no silent cross-vendor eyes fallback.
            # When the user's assistant model cannot see images, VisionTranscriber runs only if
            # the user explicitly configured a `vision` model; otherwise the turn returns
            # `needs_vision` with zero external API calls.
            vision_transcriber = VisionTranscriber(
                gateway,
                cache=transcript_cache,
                forget_gen_fn=memory_files.forget_generation,
                store=transcript_store,
            )
            # add_source / revise_page go through the services, built below (read at call time)
            assistant = build_assistant(
                pool, gateway, embedder, clock, runs=DbosTurnRuns(pool.conninfo),  # turns: DBOS
                ledger=ledger, vision_transcriber=vision_transcriber,
                forge=forge, forget=forget,
                import_source=lambda uid, req: assistant_import(svc, uid, req),
                await_materials=lambda uid, ids, parse, say: assistant_await_materials(
                    svc, layout, uid, ids, parse, say),
                page_reader=claude if isinstance(claude, VisionPages) else None,
                revise=lambda uid, pid, sids, key: assistant_revise(svc, uid, pid, sids, key),
                practice=lambda uid, pid, kind, covers, key: assistant_practice(svc, uid, pid, kind,
                                                                                covers, key),
                illustrate=lambda uid, pid, sid, request, key: assistant_illustrate(
                    svc, uid, pid, sid, request, key),
                vision=lambda ref: _sees(choice, ref, env),
                source_embedder=source_embedder,
                memory_files=memory_files)
        deep = build_deep(pool, deep_config, providers,
                          meter, prices, clock, library=library,
                          harness=harness, embedder=source_embedder,
                          forge=forge,
                          # the user's 页面撰写 (page) role model writes their pages; no silent
                          # cross-vendor fallback and no EVOWIKI_VISUAL_MODEL override
                          pick=user_model(pool, routable, default_model(deep_config), "page"),
                          writers=writer_configs, model_tiers=routable,
                          area_defaults=area_default_configs(env),
                          memory_files=memory_files)
        return gateway, choice, assistant, deep, local, claude, layout

    gateway, choice, assistant, deep, local, claude, layout = wire(env, health_since)
    # with the Bot off this process must not take the `bot` queue's workflows that a Bot-on
    # process enqueued (they would be skipped here and, under their deterministic ids, never run)
    from evowiki.assistant.wrapup import QUEUE as WRAPUP_QUEUE
    from evowiki.wikiapp.group_naming import QUEUE as GROUPS_QUEUE

    extra_queues = []
    lab_sources = ()
    if enable_lab:
        from evowiki.forge.change_source import forge_change_sources
        from evowiki.harness.change_source import HarnessForgeFilter
        from evowiki.service.rsi_feedback import QUEUE as RSI_FEEDBACK_QUEUE
        extra_queues.append(RSI_FEEDBACK_QUEUE)
        lab_sources = (*harness_change_sources(pool, default_new_id),
                       *(HarnessForgeFilter(src, pool) for src in forge_change_sources(pool, clock)))
    # EVOWIKI_DBOS_APP_VERSION (dev only): a live-run server on the shared dev DB takes only the
    # workflows it enqueued itself (DBOS dequeues by application version), never another server's
    durable = DurableRuntime(database_url(env), executor_id=env.get("EVOWIKI_DBOS_EXECUTOR", "web"),
                             app_version=env.get("EVOWIKI_DBOS_APP_VERSION") or dbos_app.APP_VERSION,
                             queues=([PAGE_QUEUE, SOURCE_QUEUE, ASK_QUEUE, TEXT_QUEUE, GROUPS_QUEUE, WRAPUP_QUEUE, *extra_queues]
                                     if env.get("EVOWIKI_BOT") == "off" else None),
                             schedules=True)
    if forget is not None:
        durable.forget_retry = forget.retry_user
    if durable.schedules:          # the daily trace retention (0092) rides the same scheduler
        from evowiki.service import retention_job
        retention_job.add_hook(durable, pool, RetentionPolicy.from_env(env))
    from evowiki.wikiapp.page_fit_prefetch import PageFitPrefetcher

    page_fit_prefetcher = PageFitPrefetcher()
    svc = Services(pool, ctx, clock, embedder, gateway,
                    assistant=assistant, deep=deep, library=library,
                    actions=ledger,
                    models=choice,
                    change_sources=(*graph_change_sources(pool, default_new_id),
                                    *lab_sources,
                                    LedgerChangeSource(ledger, ledger_stale(pool),
                                                       ledger_names(pool))),
                    enable_lab=enable_lab,
                    runs=DbosPageRuns(PgPageRunStore(pool)), durable=durable,
                    sources=DbosSourceRuns(pool), forget=forget, forget_ledger=forget_ledger,
                    source_embedder=source_embedder,
                    page_fit_prefetcher=page_fit_prefetcher, memory_files=memory_files)
    durable.sources = import_deps(svc, local=local, claude=claude, layout=layout)
    durable.matches = match_deps(svc)
    durable.exams = exam_deps(svc, claude=claude)
    durable.groups = naming_deps(svc)

    def reload_models(settings, since):
        page_fit_prefetcher.cancel_all()
        old_assistant = svc.assistant
        gateway, choice, assistant, deep, _, reader, _ = wire(settings, since)
        if old_assistant is not None and old_assistant is not assistant:
            shutdown = getattr(old_assistant, "shutdown", None)
            if callable(shutdown):
                try:
                    shutdown(wait=False)
                except Exception:
                    log.exception("failed to shut down previous assistant during model reload")
        svc.gateway, svc.models, svc.deep, svc.assistant = gateway, choice, deep, assistant
        page_fit_prefetcher.cancel_all()
        durable.sources = import_deps(svc, local=local, claude=reader, layout=layout)
        durable.exams = exam_deps(svc, claude=reader)
        if durable.running:
            from evowiki.assistant import turn_runs, wrapup
            from evowiki.sources import flows
            from evowiki.wikiapp import page_flows, source_exam_flow

            page_flows.install(page_deps(svc))
            flows.install(durable.sources)
            source_exam_flow.install(durable.exams)
            if assistant:
                turn_runs.install(assistant)
                wrapup.install(lambda: assistant.turn_deps, durable.forget_retry)
            else:
                turn_runs.uninstall()
                wrapup.uninstall()

    svc._reload = reload_models
    if enable_lab:
        durable.rsi_services = svc

    def sweep_attachments() -> None:
        """Q7 at start-up (after launch: cancelling a run needs DBOS); never fails the start."""
        try:
            sweep_ask_attachments(pool, svc.sources, clock())
        except Exception:
            log.exception("the chat attachment cleanup at start-up failed")
    durable.after_launch.append(sweep_attachments)

    # Unstarted import runs are started inside DurableRuntime.start before orphan sweep.
    durable.source_runs = lambda: svc.sources
    # the user's page runs go through the queue `pages`; a restart recovers the queued ones
    durable.after_launch.append(register_queue)
    # source imports go through the queue `source-imports`, one at a time
    durable.after_launch.append(register_source_queue)
    if enable_lab:
        # rsi_patch / rsi_method rows: mirrors of applied RSI changes, and the changes the user is
        # asked about (teaching_params / rsi = ask), approved / rejected through the user's RSI cycle,
        # which needs the services

        def rsi_cycle_for(uid: str, lock: bool):
            from evowiki.service.rsi_runs import (
                rsi_decider,  # rsi_runs imports this module (Services)
            )
            return rsi_decider(svc, uid, lock)
        rsi = RsiExecutor(pool, rsi_cycle_for, clock)
        ledger.register("rsi_patch", rsi)
        ledger.register("rsi_method", rsi)
    svc.write_queue = WriteQueue(
        svc.runs, lambda: page_deps(svc), PgRepo(pool), clock, default_new_id,
        PgIdleEnv(pool, tz, default_new_id,
                  lambda uid: svc.assistant.user_busy(uid) if svc.assistant else False),
        ledger=ledger, tz=tz,
        can_write=lambda _uid: svc.gateway is not None and (svc.page_writing is not None
                                                            or svc.deep is not None),
        off_peak_writer=lambda uid: _writer_off_peak(svc, uid))
    _cancel_on_path_changes(svc.write_queue)       # (before the kick: removed rows first)
    _kick_on_path_changes(svc.write_queue)
    register_page_actions(svc, ledger)
    return svc


_path_hook = None
_cancel_hook = None


def _cancel_on_path_changes(queue: "WriteQueue") -> None:
    """A row taken off a path (by the learner, the assistant or the Bot) cancels its page's write."""
    global _cancel_hook
    if _cancel_hook is not None:
        off_path_changed(_cancel_hook)
    _cancel_hook = on_path_changed(queue.path_changed)


def _kick_on_path_changes(queue: "WriteQueue") -> None:
    """Every committed path change (the learner's edit, a split, 我会了 / 我想学这个, the
    assistant's and the Bot's path edits all end in `save_paths`) lets the idle Bot pick again."""
    global _path_hook
    if _path_hook is not None:
        off_path_changed(_path_hook)

    def hook(user_id, _path_id, _before, _after, _source) -> None:
        queue.kick_soon(user_id)
    _path_hook = on_path_changed(hook)
