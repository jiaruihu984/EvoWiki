"""Assistant construction and Forge tools."""

import logging
import os
import weakref
from collections.abc import Callable, Sequence
from dataclasses import replace
from typing import TYPE_CHECKING, Any

from psycopg_pool import ConnectionPool

from evowiki.actions.ledger import ActionLedger, ActionRow
from evowiki.agent.compact import ASYNC_DEFAULT_POLICY
from evowiki.agent.tools import ToolContext
from evowiki.assistant.async_compact import AsyncCompactor
from evowiki.assistant.attachments import PgAttachmentReader
from evowiki.assistant.citations import PgCitationReader
from evowiki.assistant.edit_executor import KIND as ASSISTANT_EDIT
from evowiki.assistant.edit_executor import AssistantEditExecutor
from evowiki.assistant.loop.context import TurnDeps
from evowiki.assistant.loop.prompts import PURPOSE as ASSISTANT_PURPOSE
from evowiki.assistant.pg_store import PgSessionStore
from evowiki.assistant.rating_gaps import RatingGaps
from evowiki.assistant.service import AssistantService
from evowiki.assistant.tools.actions.common import ActionDeps, Imported, ImportRequest
from evowiki.assistant.turn_runs import DbosTurnRuns, TurnRuns
from evowiki.assistant.wiki import WikiApplier, WikiData, WikiTools
from evowiki.bot.practice import PracticeDraft
from evowiki.clock import Clock
from evowiki.contracts.harness_pack import HarnessPack
from evowiki.llm.catalog import supports_images
from evowiki.llm.gateway import Gateway
from evowiki.llm.models import ModelRef
from evowiki.memory.files_store import MemoryFileStore, PgMemoryFileStore
from evowiki.memory.forget import ForgetService
from evowiki.memory.ports import MemoryPorts
from evowiki.memory.search import authority_status
from evowiki.memory.store import PgMemoryStore
from evowiki.profile.store import PgProfileStore
from evowiki.retrieval.embed import (
    Embedder,
)
from evowiki.runtime.llm_calls import CountingGateway
from evowiki.service.wiring.store_wiring import (
    default_new_id,
)
from evowiki.sources.reader import PooledSourceReader
from evowiki.sources.vision_pages import VisionPages
from evowiki.store import bot as bot_store
from evowiki.store.trace import PgTraceSink
from evowiki.wikiapp.llm import PlanningGateway
from evowiki.wikiapp.repo import PgRepo, TurnRepo

if TYPE_CHECKING:
    from evowiki.forge.run import ForgeRuntime

log = logging.getLogger("evowiki.service")


class _NoForgeModel:
    """The forge's gateway when no LLM provider is configured: `request_tool` answers
    「现在不能生成新工具」 (ForgeMisconfigured), never a half-working call."""

    def converse(self, role: Any, request: Any, *, account: Any = None) -> Any:
        from evowiki.forge.models import ForgeMisconfigured
        raise ForgeMisconfigured("no LLM provider configured for the forge")


def build_forge(pool: ConnectionPool, gateway: Gateway | None, embedder: Embedder,
                clock: Clock) -> "ForgeRuntime":
    """The service-wide forged-tool runtime (plan). `gateway`: the
    account-routed gateway (None: no provider -> request_tool
    is unavailable; promoted tools still run). The WASI sandbox is lazy: without the runtime the
    service starts, a forged tool answers 「这个工具现在不能运行」 and request_tool
    「现在不能生成新工具」. Built even when the kill switch is off: the switch is read per run
    (`forge.pin`), so the page / turn workflows have the same steps either way and the tool lists
    are exactly the built-ins while it is off."""
    from evowiki.forge.registry import _LazyWasi
    from evowiki.forge.run import ForgeRuntime
    from evowiki.llm.budget import JobMeter

    class PageForge(ForgeRuntime):
        def for_run(self, *, on_cost=None, **kwargs):
            # DeepLLM hands us the page meter's charge callback. Bill live calls
            # immediately so every subsequent generation sees the remaining cap.
            meter = getattr(on_cost, "__self__", None)
            if not (isinstance(meter, JobMeter) and isinstance(self.gateway, Gateway)
                    and self.gateway.metered):
                return super().for_run(on_cost=on_cost, **kwargs)
            scoped = replace(self, gateway=self.gateway.with_budget(meter.budget))
            # The outer durable step also reports the build total on replay.
            # Only restore costs that weren't metered by live calls.
            charged = 0.0

            def settle(cost):
                nonlocal charged
                if cost and cost > charged:
                    meter.charge(cost - charged)
                charged = 0.0

            class TrackedGateway:
                def converse(self, *args, **kwargs):
                    nonlocal charged
                    before = meter.spent
                    try:
                        return scoped.gateway.converse(*args, **kwargs)
                    finally:
                        charged += meter.spent - before

            return ForgeRuntime.for_run(replace(scoped, gateway=TrackedGateway()), on_cost=settle, **kwargs)

    return PageForge(pool=pool, gateway=gateway if gateway is not None else _NoForgeModel(),
                        sandbox=_LazyWasi(), embedder=embedder, trace=PgTraceSink(pool, clock),
                        clock=clock)


class ForgeToolFactory:
    """The assistant's tool factory with the turn's forged tools after the built-ins (plan):
    one `ForgeRuntime.for_run` per turn (the pin is a recorded step of the turn workflow), host
    calls of forged tools run the turn's own read tools with the session's context. The turn
    passes its harness pack (`with_pack`, read once per turn by the loop). A turn with nothing to
    offer (forge off, nothing opted in) gets exactly the base factory's tools."""

    def __init__(self, base: Callable[..., Sequence[Any]], runtime: "ForgeRuntime"):
        self.base, self.runtime = base, runtime

    def durable(self) -> "ForgeToolFactory":
        base = self.base.durable() if hasattr(self.base, "durable") else self.base
        return ForgeToolFactory(base, self.runtime)

    def __call__(self, info: Any, started: Any) -> Sequence[Any]:
        """Without a pack (callers outside a turn): the default pack's opt-in only."""
        return self.with_pack(info, started, HarnessPack(0, {}))

    def with_pack(self, info: Any, started: Any, pack: Any,
                  charge: Callable[[float | None], None] | None = None) -> Sequence[Any]:
        """`charge`: told what each request_tool build cost (the turn adds it to `spent_usd`)."""
        base = tuple(self.base(info, started))
        run = self.runtime.for_run(
            user_id=info.user_id, agent="assistant",
            run_id=f"asst:{info.session_id}:{started.isoformat()}", group="assistant",
            pack_values=pack.values, session_id=info.session_id, on_cost=charge)
        if run is None:
            return base
        ctx = ToolContext(user_id=info.user_id, session_id=info.session_id, page_id=info.page_id,
                          note_concept_id=info.note_concept_id)
        return (*base, *run.tools(base, ctx))


def forge_factory(base: Callable[..., Sequence[Any]], runtime: "ForgeRuntime | None") -> Any:
    """`base` wrapped with the forge (`ForgeToolFactory`); `base` itself without a runtime."""
    return base if runtime is None else ForgeToolFactory(base, runtime)


def durable_turns(runs: "TurnRuns | None") -> bool:
    return isinstance(runs, DbosTurnRuns)


class _ManagedAssistantService(AssistantService):
    """Production `AssistantService` exposing graceful shutdown for its `AsyncCompactor` worker
    pool and a direct entry point for AutoDream memory consolidation."""

    planner_web_search: Callable[[str], str] | None = None

    def shutdown(self, *, wait: bool = False) -> None:
        compactor = getattr(self._deps, "async_compactor", None)
        if compactor is not None:
            compactor.shutdown(wait=wait)

    def close(self) -> None:
        self.shutdown(wait=False)

    def run_autodream(self, user_id: str, *, manual: bool = False, language: str | None = None) -> Any:
        from evowiki.assistant.wrapup import maybe_run_autodream

        return maybe_run_autodream(self._deps, user_id, manual=manual, language=language)


def _default_web_search_fn() -> Callable[[str], str] | None:
    """Build a bounded web-search callable when TAVILY_API_KEY is configured, else None."""
    from evowiki.assistant.tools.web_search import (
        TAVILY_ENV,
        TavilyProvider,
        WebSearchTool,
    )
    from evowiki.assistant.tools.web_search import Args as WebSearchArgs

    if not os.environ.get(TAVILY_ENV, "").strip():
        return None
    tool = WebSearchTool(TavilyProvider.from_env())

    def _search(query: str) -> str:
        q = query.strip()[:300]
        if not q:
            return ""
        return tool._run(WebSearchArgs(query=q, limit=5)).content

    return _search


def build_assistant(pool: ConnectionPool, gateway: Gateway,
                    embedder: Embedder, clock: Clock,
                    new_id: Callable[[str], str] = default_new_id,
                    runs: "TurnRuns | None" = None,
                    ledger: "ActionLedger | None" = None,
                    forget: "ForgetService | None" = None,
                    import_source: "Callable[[str, ImportRequest], Imported] | None" = None,
                    await_materials: "Callable[..., None] | None" = None,
                    page_reader: "VisionPages | None" = None,
                    vision_transcriber: Any = None,
                    revise: "Callable[[str, str, Sequence[str], str], tuple[ActionRow, str]] | None"
                    = None,
                    practice: "Callable[[str, str, str, str, str], PracticeDraft] | None" = None,
                    illustrate: "Callable[[str, str, str, str, str], Any] | None" = None,
                    forge: "ForgeRuntime | None" = None,
                    vision: Callable[[ModelRef], bool] | None = None,
                    source_embedder: Embedder | None = None,
                    memory_files: MemoryFileStore | None = None,
                    async_compactor: AsyncCompactor | None = None,
                    web_search_fn: Callable[[str], str] | None = None,
                    ) -> "AssistantService":
    """The reading assistant over Postgres: E1's wiki (PgRepo) for pages, K and evidence, F2's
    tools built per turn, sessions in PgSessionStore. Accepted page edits go through
    `WikiApplier` (a minimal patch on the page, same clock and ids). Metered when the gateway
    has usage control (as in `build_services`): the turn loop and the question observer both
    charge Account(user_id, "assistant"); a spent budget ends the turn with `budget_exceeded`
    and makes the observer skip (logged only). With a `ledger`, proposals are mirrored into it and
    decided through it; the ledger is built first (no executors yet) and the assistant's executor
    is registered on it here, which avoids a construction cycle.
    Chat attachments are always wired (a turn never runs with them missing): the materials are
    read from Postgres (`PgAttachmentReader`), the turn's model sees images when its routed
    model supports vision, and `vision_transcriber` handles image transcription via the user's
    explicitly configured `vision` role (otherwise fails closed with `needs_vision`). `import_source` / `revise` back the
    assistant's add_source / revise_page (`assistant_import`, `assistant_revise`; None: those
    tools refuse). `forge`: the turn's forged tools after the built-ins (`ForgeToolFactory`);
    None = the built-ins only. Cross-session memory is always wired: `MemoryPorts` over
    PgMemoryStore, the shared `embedder` and the session store; it is
    `TurnDeps.memory` (index / recall, durable steps through
    `durable_turn_deps`; the K read of `known_concepts` runs inside the recall step) and the
    turn's memory tools. History search labels a preference / fact by its authority now
    (`authority_status` over the wiki state and the stored profile)."""
    sandbox = None
    if forge is not None:
        from evowiki.forge.sandbox import runtime as wasi_runtime
        if wasi_runtime.available():
            sandbox = forge.sandbox

    # one snapshot per turn for every wiki port below (`TurnRepo`; `TurnDeps.turn_scope` opens it)
    repo = TurnRepo(PgRepo(pool))
    data = WikiData(repo, clock)

    def page_title(user_id: str, page_id: str) -> str | None:
        try:
            view = data.page(user_id, page_id) if page_id else None
        except Exception:
            log.warning("page title lookup failed for %s", page_id, exc_info=True)
            return None
        return view.title if view is not None and view.title else None

    store = PgSessionStore(pool, ledger=ledger, page_title=page_title)
    sources = PooledSourceReader(pool, source_embedder or embedder, page_reader, clock)

    def zone(uid: str) -> str:
        with pool.connection() as conn:
            return bot_store.get_settings(conn, uid).timezone
    fresh = PgRepo(pool)
    profiles = PgProfileStore(pool, clock)

    def authority(uid: str):
        try:
            state = fresh.load(uid).state
        except LookupError:
            state = None
        profile = profiles.get(uid).owned

        def draft(action_id: str) -> str | None:     # S3's pending card: its ledger row
            with pool.connection() as conn:
                row = bot_store.get_action(conn, action_id)
            return row.status if row is not None and row.user_id == uid else None
        return lambda item: (authority_status(item, state, profile, draft)
                             if state is not None or item.kind == "about_me" else "gone")

    def undone(session_id: str, message_id: str) -> list[str]:
        ids, turn = [], None
        for e in store.entries(session_id):
            if e.type == "user":
                turn = e.payload.get("message_id")
            elif e.type == "assistant" and turn == message_id:
                ids += e.payload.get("actions") or []
        if not ids:
            return []
        with pool.connection() as conn:
            rows = [bot_store.get_action(conn, i) for i in ids]
        return [r.summary for r in rows if r is not None and r.status == "undone"]

    files = memory_files if memory_files is not None else PgMemoryFileStore(pool)
    owned_compactor = async_compactor is None
    compactor = AsyncCompactor() if owned_compactor else async_compactor

    memory = MemoryPorts(store=PgMemoryStore(pool), embedder=embedder, sessions=store,
                         timezone=zone, clock=clock, known_concepts=data.known_concepts,
                         authority=authority, undone=undone, new_id=new_id,
                         files=files)
    def memory_background_allowed(uid: str) -> bool:
        from evowiki.contracts.bot_settings import effective_paused
        with pool.connection() as conn:
            bot = bot_store.get_settings(conn, uid)
            return bot.memory_consolidation and not effective_paused(bot, clock())
    memory = replace(memory, background_allowed=memory_background_allowed)
    actions = None
    resolved_web_search = web_search_fn if web_search_fn is not None else _default_web_search_fn()

    def counting(uid: str) -> CountingGateway:
        return PlanningGateway(gateway, uid, files, resolved_web_search)

    if ledger is not None:       # the read / action tools need the ledger (and its executors)
        feedback_notify = None
        if forge is not None:
            from evowiki.service.rsi_feedback import notify as feedback_notify
        actions = ActionDeps(repo=repo, ledger=ledger, clock=clock, new_id=new_id,
                             gateway=counting, import_source=import_source, revise=revise,
                             practice=practice, illustrate=illustrate, sources=sources, timezone=zone,
                             memory_store=memory.store, memory_sessions=memory.sessions,
                             memory_files=files, await_materials=await_materials,
                             feedback_notify=feedback_notify,
                             embedder=embedder)
    if forget is not None:       # forget_memory: through a forget request (ledger +)
        memory = replace(memory, forget_item=lambda uid, item_id: forget.forget_item(
            uid, item_id, requested_by="assistant:forget_memory"))
    deps = TurnDeps(gateway=gateway, timezone=zone,
                    compaction=ASYNC_DEFAULT_POLICY,
                    tools=forge_factory(
                        WikiTools(repo, actions=actions, pool=pool, sources=sources,
                                  # run_python is offered only when the WASI runtime is there
                                  sandbox=sandbox,
                                  memory=memory),
                        forge),
                    store=store, data=data,
                    new_id=new_id, clock=clock,
                    trace=PgTraceSink(pool, clock),
                    attachments=PgAttachmentReader(pool),
                    citations=PgCitationReader(pool),
                    sees_images=lambda account: (vision or (lambda ref: supports_images(ref.provider, ref.model)))(
                        gateway.route_ref("generator", account, ASSISTANT_PURPOSE)),
                    vision_transcriber=vision_transcriber,
                    turn_scope=repo.turn, ledger=ledger, memory=memory,
                    async_compactor=compactor)
    applier = WikiApplier(repo, clock, new_id)
    if ledger is not None:
        ledger.register(ASSISTANT_EDIT, AssistantEditExecutor(applier, deps.store, clock, new_id))
    if durable_turns(runs):
        from evowiki.assistant.wrapup import DbosWrapups
        plain = deps
        deps = replace(deps, wrapups=DbosWrapups(lambda: plain))
    svc = _ManagedAssistantService(deps, applier, runs, ledger=ledger,
                                   rating_gaps=RatingGaps(repo, counting, clock, new_id))
    svc.planner_web_search = resolved_web_search
    if owned_compactor:
        weakref.finalize(svc, compactor.shutdown)
    return svc
