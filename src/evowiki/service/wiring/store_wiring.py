"""Service state, request dependencies and storage-backed services."""

import logging
import os
import threading
import uuid
from collections import Counter
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Annotated, Any

from fastapi import Header, Request
from psycopg_pool import ConnectionPool

from evowiki.actions.ledger import ActionLedger
from evowiki.assistant.service import AssistantService
from evowiki.bot.diffs import Names
from evowiki.clock import Clock
from evowiki.deep.store import AssetStore, PgAssetStore
from evowiki.deep.writer import PageWriter
from evowiki.llm.gateway import Gateway
from evowiki.memory.files_store import MemoryFileStore, PgMemoryFileStore
from evowiki.memory.forget import ForgetService, RsiHarnessForget, S3SpecForget
from evowiki.memory.tombstone import Ledger, ledger_path
from evowiki.profile.store import PgProfileStore
from evowiki.retrieval.embed import (
    Embedder,
)
from evowiki.runtime.context import RuntimeContext
from evowiki.runtime.llm import (
    runtime_env,
)
from evowiki.runtime.models import (
    ModelChoice,
)
from evowiki.sources.runs import (
    NoSourceRuns,
    SourceRuns,
)
from evowiki.store.users import UnknownUser, get_user
from evowiki.wikiapp.graph_changes import GraphChanges
from evowiki.wikiapp.organize import Writing
from evowiki.wikiapp.page_runs import NoPageRuns, PageRuns
from evowiki.wikiapp.refine_service import DeepService
from evowiki.wikiapp.repo import PgRepo
from evowiki.wikiapp.spec_store import RepoSpecRegistry
from evowiki.wikiapp.stale import stale_counts
from evowiki.wikiapp.write_queue import WriteQueue

if TYPE_CHECKING:
    from evowiki.deep.library import ComponentLibrary
    from evowiki.service.wiring.bg_wiring import DurableRuntime
    from evowiki.teach.change_source import ChangeSource

log = logging.getLogger("evowiki.service")


def default_new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:20]}"


# the providers that serve Claude (the plain one and the composer's 思考 level): their turns see images

@dataclass
class Services:
    pool: ConnectionPool
    ctx: RuntimeContext
    clock: Clock
    embedder: Embedder
    gateway: Gateway | None = None  # None: LLM unavailable → degrade
    new_id: Callable[[str], str] = default_new_id
    assistant: "AssistantService | None" = None  # reading assistant; None -> /assistant/* 503
    deep: "DeepService | None" = None  # deep refine jobs; None -> /wiki/pages/{id}/refine 503
    library: "ComponentLibrary | None" = None  # interactive components; None -> /wiki/components 503
    # page runs (organize, feedback, refine, rsi rewrite): `build_services` sets
    # `DbosPageRuns`; tests set `InlinePageRuns(store=PgPageRunStore(pool))`. The default fails
    # closed on use (run ids must not repeat for one repo: effect keys are `<run_id>:<step>`).
    runs: PageRuns = field(default_factory=NoPageRuns)
    # source imports (资料): `build_services` sets `DbosSourceRuns`; tests set
    # `InlineSourceRuns(import_deps(svc))`. The default fails closed on use.
    sources: SourceRuns = field(default_factory=NoSourceRuns)
    # launches DBOS in the app lifespan (None: no durable runtime, e.g. tests with inline runs)
    durable: "DurableRuntime | None" = None
    # an explicit writer kit (tests); None = built from `deep` (`writing()`)
    page_writing: "Writing | None" = None
    # external RSI change sources (teach.change_source, e.g. the knowledge graph's split / merge):
    # their rows join GET /wiki/rsi/changes and their ids' undo goes through the same route
    change_sources: "tuple[ChangeSource, ...]" = ()
    # wake-up of the proactive Bot after a request that recorded events (set by the service launch;
    # None = the Bot is off). Never raises.
    bot_notify: Callable[[str], None] | None = None
    # action ledger (approve / reject / undo of agent changes); None -> /wiki/bot/actions 503
    actions: "ActionLedger | None" = None
    # write-all: the user's requested pages and the Bot's idle writing; None
    # = pages are only written where they are opened (tests without the Bot)
    write_queue: "WriteQueue | None" = None
    # the models the assistant composer's picker offers (runtime.models); None -> GET /assistant/models
    # lists none and a pick is refused
    models: "ModelChoice | None" = None
    # deleting a session / a memory item (memory/forget.py) and its transactional ledger
    # (memory/tombstone.py, reconciled in the app lifespan); None -> the delete routes 503
    forget: "ForgetService | None" = None
    forget_ledger: "Ledger | None" = None
    source_embedder: Embedder | None = None
    # what the learner asked to be remembered (MEMORY.md + topics): one store for every reader
    memory_files: MemoryFileStore | None = None
    enable_lab: bool = False
    page_fit_prefetcher: Any = None

    model_lock: threading.RLock = field(default_factory=threading.RLock, repr=False)
    _reload: Callable | None = field(default=None, repr=False)

    def __post_init__(self) -> None:
        if self.memory_files is None and self.pool is not None:
            self.memory_files = PgMemoryFileStore(self.pool)

    def refresh_models(self, env: Mapping[str, str] | None = None, *, clear_refusals: bool = False) -> None:
        from evowiki.llm import live_models

        with self.model_lock:
            live_models._read.cache_clear()
            settings = runtime_env(os.environ if env is None else env)
            since = self.clock() if clear_refusals else (self.models.health_since if self.models else None)
            if self._reload:
                self._reload(settings, since)
            else:
                from evowiki.service.wiring.llm_wiring import _model_gateway

                self.gateway, self.models, _, _ = _model_gateway(
                    settings, self.pool, self.clock, since, self.enable_lab)

    @property
    def material_embedder(self) -> Embedder:
        return self.source_embedder if self.source_embedder is not None else self.embedder

    def writing(self) -> "Writing | None":
        """The page writer kit: `page_writing` when set, else the deep tier's writer, spec source and
        asset store. None without a deep service (organize then fails with llm_unavailable)."""
        if self.page_writing is not None:
            return self.page_writing
        if self.deep is None:
            return None
        return Writing(writer=PageWriter(llm=self.deep.llm, checker=self.deep.checker,
                                         library=self.deep.library, forge=self.deep.forge,
                                         images=self.deep.images),
                       specs=self.deep.specs, assets=self.deep.assets, embedder=self.embedder,
                       sources=self.deep.sources, reader=self.deep.reader)


def ledger_stale(pool: ConnectionPool) -> Callable[[str], tuple[Counter[str], Counter[str]]]:
    """The ledger rows' stale-page counts (a rule row marks the pages it outdated by its action id)."""
    repo = PgRepo(pool)
    return lambda user_id: stale_counts(repo.load(user_id).state)


def ledger_names(pool: ConnectionPool) -> "Callable[[str], Names]":
    """The names a ledger row's words need (a page revision's page title, its draft's sections
    against the current page)."""
    repo = PgRepo(pool)
    assets = PgAssetStore(pool)
    return lambda user_id: Names(repo.load(user_id).state, asset_title(assets, user_id))


def asset_title(assets: "AssetStore | None", user_id: str) -> "Callable[[str], str | None] | None":
    """A stored EvoUI block's title by asset id (`Names.asset`), None without an asset store."""
    if assets is None:
        return None

    def title(asset_id: str) -> str | None:
        a = assets.get(user_id, asset_id)
        return None if a is None else a.meta.title
    return title


def graph_change_sources(pool: ConnectionPool,
                         new_id: Callable[[str], str]) -> "tuple[ChangeSource, ...]":
    """The RSI change sources of the wiki: the knowledge graph's splits / merges (ids "g_…", `wikiapp.graph_changes`)."""
    return (GraphChanges(PgRepo(pool), new_id),)


def harness_change_sources(pool: ConnectionPool,
                           new_id: Callable[[str], str]) -> "tuple[ChangeSource, ...]":
    """The harness pack's changes (ids "h_…", `harness.change_source`); their teaching-spec
    ops are undone through the teaching-spec registry (`wikiapp.spec_store`)."""
    from evowiki.harness.change_source import HarnessChanges
    return (HarnessChanges(pool, RepoSpecRegistry(PgRepo(pool), new_id), new_id),)


def build_forget(env: Mapping[str, str], pool: ConnectionPool,
                 clock: Clock) -> "tuple[Ledger, ForgetService]":
    """The delete flow: RSI's `forget_session` and S3's preference steps, the ledger at
    `EVOWIKI_FORGET_LEDGER` (default `.evowiki-run/forget-ledger.jsonl`)."""
    ledger = Ledger(ledger_path(env), pool=pool)
    spec = S3SpecForget(PgRepo(pool), PgProfileStore(pool, clock), pool, default_new_id)
    return ledger, ForgetService(pool, ledger, harness=RsiHarnessForget(), spec=spec,
                                 clock=clock, new_id=default_new_id)


def get_services(request: Request) -> Services:
    return request.app.state.services


def current_user(x_evowiki_user: Annotated[str, Header()]) -> str:
    """v1 identity (plan decision 9): the caller names itself; bind the service to localhost."""
    return x_evowiki_user


def check_user(svc: Services, uid: str) -> None:
    """UnknownUser (404) unless `uid` is a registered user."""
    with svc.pool.connection() as conn:
        if get_user(conn, uid) is None:
            raise UnknownUser(f"unknown user {uid}")
