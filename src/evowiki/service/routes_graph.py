"""Wiki graph."""

import os

from fastapi import APIRouter, HTTPException

from evowiki.service.deps import Services
from evowiki.service.engine import params_out, prompts_out
from evowiki.service.http_common import llm_flow
from evowiki.service.routes_wiki_common import (
    Svc,
    User,
    _runs,
    log,
    planning_gateway,
)
from evowiki.sources import store as source_store
from evowiki.store.rsi import PgRsiStore, current_infer
from evowiki.store.usage import chosen_models, usage_tz
from evowiki.wikiapp.goal.common import DraftResult
from evowiki.wikiapp.goal.lifecycle import draft_status, stop_draft
from evowiki.wikiapp.goal.planning import enter_region
from evowiki.wikiapp.goal_sources import (
    PooledEnterSources,
)
from evowiki.wikiapp.graph_layout import ensure_layout
from evowiki.wikiapp.graph_out import graph_out
from evowiki.wikiapp.group_domains import domains_out
from evowiki.wikiapp.llm import require
from evowiki.wikiapp.map_edits import edit_map
from evowiki.wikiapp.maps import map_out
from evowiki.wikiapp.repo import (
    Snapshot,
    WikiConflict,
    WikiInvalid,
)
from evowiki.wikiapp.settings import get_settings, put_settings
from evowiki.wikiapp.source_view import read_source_info, reading_labels
from evowiki.wikiapp.state import WikiState
from evowiki.wikiapp.views import (
    catalog_out,
    goal_draft_out,
    k_grid_out,
)
from evowiki.wikiapp.wiki_schemas import (
    AnswersIn,
    CatalogOut,
    EngineOut,
    GoalDraftOut,
    GoalMapOut,
    GraphOut,
    GraphPlacesIn,
    GraphPlacesOut,
    KGridOut,
    MapEditIn,
    MapEditOut,
    SettingsIO,
)

graph_router = APIRouter()
settings_router = APIRouter()


def _labels(svc: Services, uid: str, state: WikiState, map_id: str) -> dict[str, str]:
    """「§3.2」 of a 读懂 goal's material (its units' locations); {} without a reading, no query.
    A database error fails the request (never a reading with its locations left out)."""
    if state.reading_of(map_id) is None:
        return {}
    with svc.pool.connection() as conn:
        return reading_labels(conn, uid, state, map_id)


def _map_out(svc: Services, uid: str, snap: Snapshot, map_id: str) -> GoalMapOut:
    reading = snap.state.reading_of(map_id)
    deleted = False
    labels = {}
    if reading is not None:
        with svc.pool.connection() as conn:
            row = source_store.get_source(conn, uid, reading.source_id)
            deleted = row is None or row.deleted_at is not None
            if not deleted:
                labels = reading_labels(conn, uid, snap.state, map_id)
    return map_out(snap.state, snap.k, map_id, svc.clock(), user_id=uid,
                   labels=labels, source_deleted=deleted)


def _draft_out(svc: Services, uid: str, res: DraftResult) -> GoalDraftOut:
    """The flow's result with its goal map attached (whenever the draft belongs to one), read
    back after the commit."""
    from evowiki.service import routes_wiki as wiki

    snap = wiki.PgRepo(svc.pool).load(uid)
    mid = res.map_id or (res.draft.map_id if res.draft is not None else None)
    m = (_map_out(svc, uid, snap, mid) if mid is not None and mid in snap.state.maps else None)
    return goal_draft_out(res, user_id=uid, map_out=m)


@graph_router.get("/goals/{draft_id}")
def get_goal_draft(draft_id: str, svc: Svc, uid: User) -> GoalDraftOut:
    """An open draft's current round, or what it finished as (the learn view after the assistant
    created the goal: `wikiapp.goal.draft_status`). 0 LLM calls."""
    from evowiki.service import routes_wiki as wiki

    with llm_flow():
        res = draft_status(wiki.PgRepo(svc.pool), uid, draft_id)
    return _draft_out(svc, uid, res)


@graph_router.post("/goals/{draft_id}/answers", status_code=201)
def post_answers(draft_id: str, body: AnswersIn, svc: Svc, uid: User) -> GoalDraftOut:
    """`skip: true` = stop now (the finished result). The diagnosis's questions are asked and
    answered in the chat (next_check / ask_check), so `answers` is refused (422)."""
    from evowiki.service import routes_wiki as wiki

    if not body.skip:
        raise WikiInvalid("摸底题在聊天里回答")
    gw = planning_gateway(svc, uid)
    with llm_flow():
        res = stop_draft(wiki.PgRepo(svc.pool), gw, uid, draft_id, now=svc.clock(), new_id=svc.new_id)
    wiki.kick_writes(svc, uid)
    return _draft_out(svc, uid, res)


@graph_router.post("/goals/{draft_id}/stop", status_code=201)
def post_stop(draft_id: str, svc: Svc, uid: User) -> GoalDraftOut:
    """「够了，开始学」: finish now with the evidence so far (the open round adds none)."""
    from evowiki.service import routes_wiki as wiki

    gw = planning_gateway(svc, uid)
    with llm_flow():
        res = stop_draft(wiki.PgRepo(svc.pool), gw, uid, draft_id, now=svc.clock(),
                         new_id=svc.new_id)
    wiki.kick_writes(svc, uid)
    return _draft_out(svc, uid, res)


@graph_router.get("/maps/{map_id}")
def get_map(map_id: str, svc: Svc, uid: User) -> GoalMapOut:
    from evowiki.service import routes_wiki as wiki

    with llm_flow():
        snap = wiki.PgRepo(svc.pool).load(uid)
        return _map_out(svc, uid, snap, map_id)


@graph_router.post("/maps/{map_id}/edits")
def post_map_edits(map_id: str, body: MapEditIn, svc: Svc, uid: User) -> MapEditOut:
    """The 学习路径 card's edits (reorder / drop / rename / add, or insert = 撤销 of a drop), all or
    none (`wikiapp.map_edits`); `undo`: their inverse ops. 0 LLM calls."""
    from evowiki.service import routes_wiki as wiki

    repo = wiki.PgRepo(svc.pool)
    with llm_flow():
        done = edit_map(repo, uid, map_id, body.ops, now=svc.clock(), new_id=svc.new_id)
        snap = repo.load(uid)
        return MapEditOut(map=_map_out(svc, uid, snap, map_id),
                          undo=list(done.undo))


def _graph(svc: Services, uid: str, snap, now) -> GraphOut:
    """The graph with the materials' § labels and coverage (read here, so a database error fails
    the request instead of leaving the material info out)."""
    with svc.pool.connection() as conn:
        info = read_source_info(conn, uid, snap.state)
    out = graph_out(snap.state, snap.k, now, source_info=info, runs=_runs(svc, uid, snap.state))
    out.domains = domains_out(snap.state, out.groups)
    return out


@graph_router.get("/graph")
def get_graph(svc: Svc, uid: User) -> GraphOut:
    """The whole node graph. 0 LLM calls, before or after
    the response: groups with no name are served with their fallback names; the graph change
    that made them enqueued their naming (`wikiapp.group_naming`). A graph
    placed by an older layout is laid out again once first (`wikiapp.graph_layout`); when that
    fails (a lost race, anything) the stored positions are served and the next read tries again."""
    from evowiki.service import routes_wiki as wiki

    with llm_flow():
        repo = wiki.PgRepo(svc.pool)
        snap = repo.load(uid)
        try:
            snap = ensure_layout(repo, snap, now=svc.clock(), new_id=svc.new_id, embedder=svc.embedder)
        except WikiConflict:
            log.warning("graph relayout for %s lost a race; the next read retries", uid)
        except Exception:  # noqa: BLE001 - layout is best-effort on reads
            log.exception("graph relayout for %s failed; serving the stored positions", uid)
        return wiki._graph(svc, uid, snap, svc.clock())


@graph_router.post("/graph/places")
def post_graph_places(body: GraphPlacesIn, svc: Svc, uid: User) -> GraphPlacesOut:
    """Where a new goal's blocks stand among his groups, similar ones near, before and after they are confirmed. Stores
    nothing, no LLM (the local embedder). A failed layout is retryable; the view keeps its existing map."""
    from evowiki.service import routes_wiki as wiki

    out = wiki._graph(svc, uid, wiki.PgRepo(svc.pool).load(uid), svc.clock())
    try:
        ids = {b.id for b in body.blocks}
        mine = {g.map_id for g in out.goals if ids & set(g.nodes)}
        others = [g for g in out.groups if g.map_id not in mine or g.map_id is None]
        graph = wiki.PgRepo(svc.pool).load(uid).state.graph
        places, links = wiki.places_with_blocks(graph, others, {n.id: n.name for n in out.nodes},
                                           [(b.id, b.name, b.scope) for b in body.blocks], svc.embedder)
    except Exception as exc:
        log.exception("places of a goal's blocks for %s failed", uid)
        raise HTTPException(status_code=503, detail="知识图谱布局暂时不可用，请重试。") from exc
    return GraphPlacesOut(places=places, links=links)


@graph_router.post("/maps/{map_id}/regions/{region_id}/enter", status_code=201)
def post_enter_region(map_id: str, region_id: str, svc: Svc, uid: User) -> GoalDraftOut:
    """Enter any map node (`MapNodeOut.enter`): split it one level (one
    intake call) or show the parts it has (0 calls) → `map_id`; a point → its diagnosis
    (`draft_id`, only when K has no evidence on it) or its path (`path_id`); pages are produced
    via POST /wiki/paths/{path_id}/next. 502 when the split is unusable twice (nothing stored)."""
    from evowiki.service import routes_wiki as wiki

    provider = svc.gateway
    gw = require(planning_gateway(svc, uid))
    with llm_flow():
        res = enter_region(wiki.PgRepo(svc.pool), gw, uid, map_id, region_id, now=svc.clock(),
                           new_id=svc.new_id, sources=PooledEnterSources(svc.pool),
                           prefetcher=svc.page_fit_prefetcher,
                           cancelled_fn=lambda: svc.gateway is not provider)
    return _draft_out(svc, uid, res)


@settings_router.get("")
def get_catalog(svc: Svc, uid: User) -> CatalogOut:
    from evowiki.service import routes_wiki as wiki

    with llm_flow():
        snap = wiki.PgRepo(svc.pool).load(uid)
        return catalog_out(snap.state, snap.k, svc.clock(), user_id=uid)


@settings_router.get("/k")
def get_k(svc: Svc, uid: User) -> KGridOut:
    from evowiki.service import routes_wiki as wiki

    with llm_flow():
        snap = wiki.PgRepo(svc.pool).load(uid)
        return k_grid_out(snap.state, snap.k, svc.clock(), user_id=uid)


@settings_router.get("/engine")
def get_engine(svc: Svc, uid: User) -> EngineOut:
    """The 参数 tab (read-only): each step's prompt versions, the model this user's calls would go
    to now and the prompt text; then θ_infer,u per tunable path with 「默认」 or when / why it was
    tuned. No LLM call."""
    with svc.pool.connection() as conn:
        infer = current_infer(conn, uid)
        picks = chosen_models(conn, uid)
    patches = PgRsiStore(svc.pool).patches(uid)
    return EngineOut(prompts=prompts_out(os.environ, uid, picks=picks,
                                         configured=svc.gateway is not None, models=svc.models),
                     params=params_out(infer, patches, usage_tz()))


@settings_router.get("/settings")
def get_wiki_settings(svc: Svc, uid: User) -> SettingsIO:
    from evowiki.service import routes_wiki as wiki

    with llm_flow():
        return get_settings(wiki.PgRepo(svc.pool), uid)


@settings_router.put("/settings")
def put_wiki_settings(body: SettingsIO, svc: Svc, uid: User) -> SettingsIO:
    from evowiki.service import routes_wiki as wiki

    with llm_flow():
        return put_settings(wiki.PgRepo(svc.pool), uid, body, now=svc.clock(), new_id=svc.new_id)


router = APIRouter()
router.include_router(graph_router, prefix="/wiki")
