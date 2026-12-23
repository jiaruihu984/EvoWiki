"""/wiki/*: the goal-driven personal wiki (wire shapes in wikiapp/wiki_schemas.py)."""

# ruff: noqa: F401  -- compatibility re-exports
import logging
import os
import re
from collections.abc import Iterator
from contextlib import contextmanager
from math import isfinite
from typing import Annotated

from fastapi import APIRouter, BackgroundTasks, Body, Depends, HTTPException, Query, Response
from fastapi.sse import EventSourceResponse, ServerSentEvent

from evowiki.belief.aspects import AspectKView
from evowiki.contracts.bot_settings import BotSettings
from evowiki.contracts.intake import IntakeError
from evowiki.deep.evoui import stored_form
from evowiki.deep.store import PgAssetStore, sha256
from evowiki.goals.reading import ReadingRefused, refused_text
from evowiki.llm.usage import AREAS
from evowiki.runtime.llm_calls import LLM_FAILED_DETAIL, CountingGateway, LLMFailed
from evowiki.service import routes_assets, routes_graph, routes_pages, routes_paths, routes_review
from evowiki.service.deps import Services, get_services
from evowiki.service.engine import params_out, prompts_out
from evowiki.service.http_common import llm_flow
from evowiki.service.routes_assets import (
    _with_sources,
    asset_generated,
    get_block_progress,
    get_citation_image,
    get_files,
    post_block_results,
)
from evowiki.service.routes_graph import (
    _draft_out,
    _graph,
    _labels,
    _map_out,
    get_catalog,
    get_engine,
    get_goal_draft,
    get_graph,
    get_k,
    get_map,
    get_wiki_settings,
    post_answers,
    post_enter_region,
    post_graph_places,
    post_map_edits,
    post_stop,
    put_wiki_settings,
)
from evowiki.service.routes_pages import (
    CompletedPageOut,
    FeedbackPageOut,
    SectionFeedbackPageOut,
    SectionPageOut,
    UndoPageOut,
    _organize_events,
    _page_changed_409,
    _run_events,
    _section_page,
    get_changes,
    get_page,
    get_run_stream,
    get_writes,
    post_check,
    post_check_followup,
    post_collapse,
    post_declare,
    post_done,
    post_expand,
    post_feedback,
    post_fold,
    post_hand_edit,
    post_hand_edit_undo,
    post_lecture,
    post_organize,
    post_page_feedback,
    post_page_feedback_undo,
    post_page_fit,
    post_page_open,
    post_pin,
    post_run_cancel,
)
from evowiki.service.routes_paths import (
    _graph_failure,
    _reading_refused,
    get_path,
    get_progress,
    post_node_split,
    post_node_want,
    post_open_unit,
    post_path_edit,
    post_path_next,
    post_path_page_done,
    post_path_replan,
    post_path_row_split,
    post_path_row_split_undo,
    post_review_first,
    post_unit_use,
)
from evowiki.service.routes_review import (
    _bot_zone,
    get_review_page,
    get_review_today,
    post_review_confirm,
    post_review_grade,
)
from evowiki.service.routes_users import registered_user
from evowiki.service.routes_wiki_common import (
    Events,
    Svc,
    User,
    _complete_page,
    _events,
    _optional_gateway,
    _progress_snapshot,
    _runs,
    _tick,
    _with_sections,
    item_events,
    kick_writes,
    log,
    router,
)
from evowiki.service.rsi_runs import rsi_tick, stale_rewrite
from evowiki.service.sse import closing_stream, event
from evowiki.sources import store as source_store
from evowiki.sources.citation_preview import crop_passage
from evowiki.sources.exam_store import exam_counts, frequent_nodes
from evowiki.sources.excerpts import MSG_SPAN_GONE, SpanGone
from evowiki.sources.parsed import ParseError
from evowiki.store import bot as bot_store
from evowiki.store import pinned, usage, user_settings
from evowiki.store.db import StateConflict
from evowiki.store.locks import xact_lock
from evowiki.store.rsi import PgRsiStore, current_infer
from evowiki.store.usage import chosen_models, usage_tz
from evowiki.teach.contracts import PageFeedbackIn
from evowiki.wikiapp import progress, review_first, shelf
from evowiki.wikiapp.block_progress import PgProgressStore
from evowiki.wikiapp.block_results import block_progress, block_results
from evowiki.wikiapp.block_visibility import guard_asset_read, guard_asset_write
from evowiki.wikiapp.events import PageRecord, WikiEvent
from evowiki.wikiapp.feedback import page_fit_flow
from evowiki.wikiapp.feedback_loop import (
    FeedbackUndoOut,
    PageFeedbackOut,
    page_feedback_loop,
    undo_feedback,
)
from evowiki.wikiapp.followup import confirm_answer, followup
from evowiki.wikiapp.goal.common import DraftResult
from evowiki.wikiapp.goal.lifecycle import draft_status, stop_draft
from evowiki.wikiapp.goal.planning import enter_region
from evowiki.wikiapp.goal_sources import (
    PooledEnterSources,
)
from evowiki.wikiapp.graph_layout import ensure_layout
from evowiki.wikiapp.graph_out import graph_out
from evowiki.wikiapp.group_domains import domains_out
from evowiki.wikiapp.group_places import places_with_blocks
from evowiki.wikiapp.hand_edit import hand_edit_flow, undo_hand_edit
from evowiki.wikiapp.kchange import (
    answer_check,
    declare_flow,
    feedback_know,
)
from evowiki.wikiapp.llm import require
from evowiki.wikiapp.map_edits import edit_map
from evowiki.wikiapp.maps import map_out
from evowiki.wikiapp.node_split import split_node
from evowiki.wikiapp.organize import OrganizeItem, PageChanged, organize_stream
from evowiki.wikiapp.page import open_page_flow, set_fold, set_pin, writable_page
from evowiki.wikiapp.page_changes import page_changes
from evowiki.wikiapp.page_runs import milestone_frames
from evowiki.wikiapp.path_edits import edit_path, split_row, undo_split_row, want_node
from evowiki.wikiapp.paths import (
    ahead_pages,
    exam_of,
    next_path_page,
    path_out,
    prefetch_out,
    replan,
)
from evowiki.wikiapp.reading import (
    add_unit_use,
    analyze_unit_with_source,
    start_unit_page,
)
from evowiki.wikiapp.reading_view import unit_out
from evowiki.wikiapp.repo import (
    Commit,
    PageRunStopped,
    PgRepo,
    Snapshot,
    WikiConflict,
    WikiInvalid,
    load_in,
)
from evowiki.wikiapp.review import grade_review, review_page, review_today
from evowiki.wikiapp.settings import get_settings, put_settings, setting_event
from evowiki.wikiapp.source_view import read_source_info, reading_labels
from evowiki.wikiapp.state import WikiState
from evowiki.wikiapp.views import (
    catalog_out,
    citation_groups,
    file_out,
    goal_draft_out,
    k_grid_out,
    page_out,
)
from evowiki.wikiapp.wiki_schemas import (
    AnswersIn,
    AssetGeneratedIn,
    AssetGeneratedOut,
    BlockProgressOut,
    BlockResultsIn,
    BlockResultsOut,
    CatalogOut,
    CheckAnswerIn,
    CheckAnswerOut,
    CheckFollowupIn,
    CheckFollowupOut,
    ConfirmAnswerIn,
    ConfirmAnswerOut,
    DeclareIn,
    DeclareOut,
    DoneOut,
    EngineOut,
    ErrorEvent,
    FeedbackIn,
    FeedbackOut,
    FileOut,
    FoldIn,
    GoalDraftOut,
    GoalMapOut,
    GraphOut,
    GraphPlacesIn,
    GraphPlacesOut,
    HandEditIn,
    HandEditOut,
    KGridOut,
    MapEditIn,
    MapEditOut,
    NodeActionOut,
    NodeWantIn,
    PageChangesOut,
    PageOut,
    PageSourceOut,
    PathEditIn,
    PathEditOut,
    PathNextIn,
    PathNextOut,
    PathOut,
    PathPageDoneOut,
    PinIn,
    ProgressOut,
    ReadingUnitOpenIn,
    ReadingUnitOpenOut,
    ReadingUnitOut,
    ReadingUseIn,
    ReviewFirstIn,
    ReviewGradeIn,
    ReviewGradeOut,
    ReviewTodayOut,
    SectionOut,
    SettingsIO,
    SettingsPatch,
    ShelveOut,
    SignalCreatedOut,
    SplitIn,
    SplitOut,
    SplitUndoIn,
    WriteOut,
)

# Preserve registration order where routes from different domains interleave.
router.include_router(routes_graph.router)
router.include_router(routes_paths.router)
router.include_router(routes_pages.router)
router.include_router(routes_assets.router)
router.include_router(routes_pages.detail_router, prefix="/wiki")
router.include_router(routes_assets.citations_router, prefix="/wiki")
router.include_router(routes_pages.pages_router, prefix="/wiki")
# Extend the existing GET without registering two handlers for the same path.
settings_router = routes_graph.settings_router
for route in list(settings_router.routes):
    if route.endpoint is get_wiki_settings:
        settings_router.routes.remove(route)


def _namespace(conn, uid, name):
    row = user_settings.get_namespace(conn, uid, name)
    if row:
        return row
    payload = {}
    if name in {"language", "review", "refine"}:
        from evowiki.wikiapp.repo import load_in
        state = load_in(conn, uid).state
        payload = ({"language": state.language} if name == "language"
                   else getattr(state, name).model_dump(mode="json"))
    elif name == "bot":
        payload = bot_store.get_settings(conn, uid).model_dump(mode="json")
    elif name == "usage":
        s = usage.get_settings(conn, uid)
        payload = {"daily_limit_usd": s.daily_limit_usd, "monthly_limit_usd": s.monthly_limit_usd,
                   "budget_confirmed": s.budget_confirmed}
    return {"namespace": name, "version": 0, "payload": payload, "updated_at": None}


@settings_router.get("/settings")
def read_wiki_settings(svc: Svc, uid: User, namespace: str | None = None) -> SettingsIO | dict:
    if namespace is None:
        return get_wiki_settings(svc, uid)
    with svc.pool.connection() as conn:
        return _namespace(conn, uid, namespace)


def _legacy_patch(conn, svc, uid, name, values):
    now = svc.clock()
    if name == "bot":
        from evowiki.service.routes_bot import _kick, _stop_idle

        before = bot_store.get_settings(conn, uid)
        data = before.model_dump()
        if values.keys() - data.keys():
            raise ValueError("Unknown bot setting")
        for key, value in values.items():
            if isinstance(data[key], dict) and isinstance(value, dict):
                value = {**data[key], **value}
            data[key] = value
        after = BotSettings.model_validate(data)
        bot_store.put_settings(conn, uid, after, now)
        if ((before.kinds.get("idle_write") and not after.kinds.get("idle_write"))
                or (before.paused == "no" and after.paused != "no")):
            pinned.after_commit(lambda: _stop_idle(svc, uid))
        pinned.after_commit(lambda: _kick(svc, uid))
    elif name == "usage":
        if values.keys() - {"daily_limit_usd", "monthly_limit_usd"}:
            raise ValueError("Unknown usage setting")
        usage.update_settings(conn, uid, now=now, **values)
    else:
        if values.keys() - set(AREAS) - {usage.reasoning_key(a) for a in AREAS}:
            raise ValueError("Unknown model area")
        picks = {**usage.chosen_models(conn, uid), **values}
        for area in AREAS:
            key = usage.reasoning_key(area)
            if area not in values and key not in values:
                continue
            if area == "vision" and area in values and values[area] is None:
                usage.clear_model_choice(conn, uid, ("vision",), now=now)
                continue
            model = picks.get(area)
            spec = svc.models.spec(model) if svc.models and isinstance(model, str) else None
            if not spec:
                raise ValueError("Model unavailable")
            if area == "vision" and not spec.vision:
                raise HTTPException(
                    status_code=409,
                    detail={
                        "code": "model_no_vision",
                        "message": "The selected model does not support viewing images.",
                    },
                )
            level = picks.get(key, spec.default_reasoning)
            if not isinstance(level, str) or level not in spec.levels:
                raise ValueError("Unsupported reasoning level")
            usage.set_model_choice(conn, uid, [area], model, level, now=now)


@settings_router.patch("/settings")
def patch_wiki_settings(body: SettingsPatch, svc: Svc, uid: User) -> dict:
    name, values = body.namespace, body.payload
    try:
        with pinned.wiki_transaction(svc.pool) as conn:
            if name in {"language", "review", "refine"}:
                repo = PgRepo(svc.pool)
                snap = repo.load(uid)  # pinned writer lock through version check and append
                event_body = setting_event(snap.state, name, values)
            elif name in {"bot", "usage", "models"}:
                # Match the lock order of the legacy table -> projection triggers.
                # Serialize first writes too, when SELECT FOR UPDATE has no row yet.
                table = "bot" if name == "bot" else "usage"
                xact_lock(conn, f"settings:{table}:{uid}")
                if name == "bot":
                    bot_store.lock_settings(conn, uid)
                else:
                    usage.lock_settings(conn, uid)
            else:
                return user_settings.patch_namespace(conn, uid, name, values, body.expected_version)
            current = _namespace(conn, uid, name)
            if body.expected_version is not None and current["version"] != body.expected_version:
                raise StateConflict("Settings version changed")
            if name in {"bot", "usage", "models"}:
                _legacy_patch(conn, svc, uid, name, values)
            else:
                event = WikiEvent(event_id=svc.new_id("wev"), ts=svc.clock(), body=event_body)
                repo.commit(snap, Commit(wiki=[event]))
            return _namespace(conn, uid, name)
    except HTTPException:
        raise
    except StateConflict as exc:
        raise HTTPException(409, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc


router.include_router(settings_router, prefix="/wiki")
router.include_router(routes_paths.paths_router, prefix="/wiki")
router.include_router(routes_review.router)
router.include_router(routes_assets.assets_router, prefix="/wiki")
router.include_router(routes_review.confirm_router, prefix="/wiki")
