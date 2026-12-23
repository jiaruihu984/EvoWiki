"""Model selection, gateways and deep readers."""

import logging
import os
from collections.abc import Callable, Mapping
from typing import TYPE_CHECKING, Any

from psycopg_pool import ConnectionPool

from evowiki.clock import Clock
from evowiki.contracts.harness_pack import HarnessSource
from evowiki.deep.images import HttpxHttp, OpenImages
from evowiki.deep.llm import DeepLLM
from evowiki.deep.render import PlaywrightChecker
from evowiki.deep.store import PgAssetStore, PgJobStore
from evowiki.llm.catalog import model_specs, supports_images
from evowiki.llm.gateway import Gateway
from evowiki.llm.live_models import live_prices
from evowiki.llm.models import GatewayConfig
from evowiki.llm.prices import PriceTable, runtime_prices
from evowiki.llm.usage import Area, UsageMeter
from evowiki.llm.usage_control import ModelPick, UsageControl
from evowiki.memory.files_store import MemoryFileStore
from evowiki.memory.store import PgMemoryStore
from evowiki.retrieval.embed import (
    Embedder,
)
from evowiki.runtime.llm import (
    RUNTIME_RECORD_MAX_ATTEMPTS,
    provider_config_problem,
    runtime_gateway_config,
)
from evowiki.runtime.models import (
    default_model,
    runtime_model_configs,
)
from evowiki.runtime.usage import (
    AreaModelChoice,
    area_default_configs,
    area_default_models,
)
from evowiki.service.wiring.store_wiring import (
    default_new_id,
)
from evowiki.sources.excerpts import PooledSourceExcerpts
from evowiki.sources.importer import LayoutParser
from evowiki.sources.layout_client import ENV_BACKEND, ENV_PYTHON, LayoutWorker
from evowiki.sources.reader import PooledSourceReader
from evowiki.sources.vision import NoVision, VisionReader
from evowiki.sources.vision_pages import VisionPages
from evowiki.store.harness import pack_reader
from evowiki.store.llm_logs import PgAttemptLog, PgCallLog
from evowiki.store.trace import PgRequestLog, PgTraceSink
from evowiki.store.usage import PgUsageMeter, area_model_pick, usage_tz
from evowiki.wikiapp.refine_service import DeepService
from evowiki.wikiapp.refine_spec import WikiSpecSource
from evowiki.wikiapp.repo import PgRepo

if TYPE_CHECKING:
    from evowiki.deep.library import ComponentLibrary
    from evowiki.forge.run import ForgeRuntime

log = logging.getLogger("evowiki.service")


def build_page_readers(env: Mapping[str, str], pool: ConnectionPool, meter: UsageMeter,
                       prices: PriceTable, providers: Mapping[str, Any],
                       clock: Clock, prefer: str | None = None,
                       gateway: Gateway | None = None,
                       ) -> "tuple[VisionReader, VisionReader, LayoutParser | None]":
    """(local, vision_reader, layout) of the import: one LayoutWorker (MinerU / Docling) serves as
    both the local page reader and the layout parser when EVOWIKI_LAYOUT_PYTHON is set (NoVision
    and None otherwise). When `gateway` is supplied, uses vendor-agnostic `VisionPages` routed
    strictly through the user's explicit `vision` role (never silently falling back to another
    vendor or legacy Anthropic eyes gateway); otherwise returns `NoVision`."""

    worker = (LayoutWorker(env[ENV_PYTHON], backend=env.get(ENV_BACKEND) or None)
              if env.get(ENV_PYTHON) else None)
    local: VisionReader = worker if worker is not None else NoVision()
    if gateway is not None:
        return local, VisionPages(gateway, lambda: None), worker
    return local, NoVision(), worker


def user_model(pool: ConnectionPool, configs: Mapping[str, Any],
               default: str, area: Area) -> Callable[[str], ModelPick]:
    """Read the user's explicit model pick for `area` (None = area default)."""
    def pick(user_id: str) -> ModelPick:
        with pool.connection() as conn:
            model, effort = area_model_pick(conn, user_id, area)
        return model, effort
    return pick


def build_deep(pool: ConnectionPool, config: GatewayConfig, providers: Mapping[str, Any],
               meter: UsageMeter, prices: PriceTable, clock: Clock,
               new_id: Callable[[str], str] = default_new_id,
               library: "ComponentLibrary | None" = None,
               harness: "HarnessSource | None" = None,
               embedder: Embedder | None = None,
               forge: "ForgeRuntime | None" = None,
               pick: Callable[[str], ModelPick] | None = None,
               writers: Mapping[str, GatewayConfig] | None = None,
               model_tiers: Mapping[str, GatewayConfig | Mapping[str, GatewayConfig]] | None = None,
               area_defaults: Mapping[Area, GatewayConfig] | None = None,
               memory_files: MemoryFileStore | None = None) -> "DeepService":
    """Deep refine over Postgres: E1's wiki (PgRepo), jobs and assets (migration 0022), the
    default user's teaching spec (R1, `WikiSpecSource`), headless Chromium for the render check.
    Uses the single unified real `providers` mapping and the user's `page` role pick — no silent
    cross-vendor fallback, no legacy fast/good tiers (R4-01/04), no EVOWIKI_VISUAL_MODEL
    override. Non-page hook roles and explicit `vision` LOOK calls route through
    the user's configured 6-role area picks."""

    llm = None
    own_writers = {m: c for m, c in (writers or {}).items()
                   if not provider_config_problem(c, providers)}
    problem = provider_config_problem(config, providers)
    if problem is not None and not own_writers:
        log.warning("deep refine disabled: %s", problem)
    else:
        llm = DeepLLM(config=config, providers=providers, log=PgCallLog(pool), prices=prices,
                      meter=meter, attempts=PgAttemptLog(pool), clock=clock,
                      harness=harness, trace=PgTraceSink(pool, clock),
                      requests=PgRequestLog(pool), pick=pick,
                      writers=own_writers or None, model_tiers=model_tiers,
                      area_defaults=area_defaults)
    repo = PgRepo(pool)
    # the page writer reads the material sections its page maps to (materials); the
    # reader's search needs the embedder (without one: no material tools, sections still given)
    return DeepService(repo=repo, jobs=PgJobStore(pool), assets=PgAssetStore(pool),
                       specs=WikiSpecSource(repo, PgMemoryStore(pool), memory_files=memory_files),
                       checker=PlaywrightChecker(), llm=llm,
                       clock=clock, new_id=new_id, library=library,
                       sources=PooledSourceExcerpts(pool),
                       reader=PooledSourceReader(pool, embedder) if embedder is not None else None,
                       forge=forge, images=OpenImages(HttpxHttp()))


def lab_enabled(env: Mapping[str, str] = os.environ) -> bool:
    return env.get("EVOWIKI_ENABLE_LAB", "").strip().lower() in {"1", "true", "yes", "on"}


def _sees(choice, ref, env):
    from evowiki.llm import live_models
    spec = choice.spec(f"{ref.provider}/{ref.model}") if choice else None
    if (spec and spec.vision) or supports_images(ref.provider, ref.model, env):
        return True
    hints = live_models.load(env).get("hints", {})
    return hints.get(f"{ref.provider}/{ref.model}", {}).get("vision") is True


def _model_gateway(env, pool, clock, health_since, enable_lab):
    meter = PgUsageMeter(pool, clock=clock, tz=usage_tz(env))
    harness = pack_reader(pool)
    config = runtime_gateway_config(env)  # rejects a bad EVOWIKI_RUNTIME_PROVIDER before I/O
    model_configs = runtime_model_configs(env)     # the 6-role model picker (single config per model)
    prices = live_prices(env).overlay(runtime_prices(env))   # prices.toml and the file win over LiteLLM
    catalog = model_specs(env)
    # an unpriced model stays usable: its calls record tokens with no cost (outside the USD limits)
    unpriced = frozenset(spec.id for spec in catalog if prices.price(spec.provider, spec.model) is None)
    unavailable: dict[str, str] = {}
    from evowiki.service import deps

    providers = deps.runtime_providers(env)
    for mid, cfg in model_configs.items():
        if provider_config_problem(cfg, providers):
            unavailable[mid] = "provider_unavailable"
    gateway = None
    routable: dict = {}
    forge_gateway = None
    problem = provider_config_problem(config, providers)
    routable = {m: c for m, c in model_configs.items()
                if provider_config_problem(c, providers) is None}
    if not providers:
        log.warning("no LLM provider configured; ask/note extraction and bridges degrade "
                    "(extraction jobs stay queued). %s", problem)
    elif problem is not None and not routable:
        # Fail closed: no half-working gateway whose calls to the missing provider would fail
        # (and burn extraction attempts). Pages still work; bridges/answers say unavailable.
        log.warning("LLM disabled: %s", problem)
    else:
        # Usage control: calls that carry an account (the wiki flows) are budget-checked,
        # metered and routed through the unified 6-role area resolver.
        usage = UsageControl(meter, prices, tiers=meter, clock=clock,
                             model_configs=routable, default_model=default_model(config),
                             area_defaults=area_default_configs(env))
        # Every call and attempt is persisted: evidence rows reference llm_call by FK.
        gateway = Gateway(config, PgCallLog(pool), mode="record", providers=providers,
                          attempts=PgAttemptLog(pool), clock=clock,
                          record_max_attempts=RUNTIME_RECORD_MAX_ATTEMPTS,  # lease budget
                          usage=usage, harness=harness, requests=PgRequestLog(pool))
        if enable_lab:
            # the forge's model calls (request_tool): same 6-role selection as the main gateway
            forge_gateway = Gateway(config, PgCallLog(pool), mode="record",
                                    providers=providers, attempts=PgAttemptLog(pool), clock=clock,
                                    record_max_attempts=RUNTIME_RECORD_MAX_ATTEMPTS,
                                    usage=usage, requests=PgRequestLog(pool))
    choice = AreaModelChoice(routable, default_model(config), catalog, unavailable, health_since,
                             unpriced, area_defaults=area_default_models(env))
    return gateway, choice, forge_gateway, (config, providers, prices, meter)
