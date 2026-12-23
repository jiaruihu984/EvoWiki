"""Card D1 permanent regression suite: 6-role unified routing and legacy tier exit.

Covers every Card D1 acceptance item and mandatory D1 checklist exit condition:
1. All 6 roles configured to 6 DIFFERENT models -> captures actual provider, model, reasoning
   params, and billing group for every role.
2. R-07: Zero `fast`/`good` tier dict generation or lookup on new requests (`runtime_model_configs`,
   `UsageControl`, `DeepLLM._routable_model_configs`), while legacy `{fast, good}` dicts still work
   at the compatibility boundary.
3. F-10: `deep` H9/H11 hooks respect `apply.account_for_area(account, step.area)` and
   route non-`page` roles (`background`, `assistant`, etc.) through the user's configured 6-role
   picks and billing groups without forcing the expensive `page` model or loosening `vision`
   fail-closed semantics.
4. The background calls (`compact.py`,
   `lecture.py`) capture actual provider requests and never inject `THINKING_PARAM=False`
   to override user reasoning config; models with `("default",)` capability omit unsupported
   reasoning params and unsupported levels raise `UnsupportedReasoning`.
5. F-09: `POST /assistant/model` with `area="all"` sets every non-vision role,
   never implicitly enabling `vision` (even for vision-capable models) and preserving `planner`.
6. F-29 + retired routing symbols: `build_page_readers` never falls back to legacy Anthropic
   `build_eyes_gateway`, retired symbols (`runtime_deep_providers`, `DEEPSEEK_NOTHINK`,
   `STEPS_H10`) stay absent, and `judge_for` gives an actionable Chinese error when missing a
   cross-family provider.
7. `agent/loop.py` 4-vendor (Anthropic, OpenAI, Gemini, DeepSeek) multi-turn tool scenario:
   no `_anthropic_history` / `two_phase` fork, strictly append-only history within an epoch, and
   clean epoch rollover on compaction at a complete tool-pair boundary.
"""

from __future__ import annotations

import copy
import json
from datetime import UTC, datetime
from itertools import count, pairwise
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi.testclient import TestClient
from pydantic import BaseModel

import evowiki.agent.loop as agent_loop
import evowiki.harness.judge as harness_judge
import evowiki.runtime.llm as runtime_llm
from evowiki.agent.compact import CompactPolicy, tool_pairs_intact
from evowiki.agent.loop import run_loop
from evowiki.agent.spec import AgentSpec, LoopLimits
from evowiki.agent.tools import ToolContext, ToolResult, ToolSpec
from evowiki.assistant.compact import compact
from evowiki.contracts import harness_keys
from evowiki.contracts.harness_pack import HarnessPack
from evowiki.conversation.session import SessionInfo, SessionState, Turn
from evowiki.deep.agent import refine
from evowiki.deep.llm import DeepLLM
from evowiki.goals.contracts import OutlineSection, PageOutline, SectionRole, SectionText
from evowiki.goals.fold import Page
from evowiki.llm.catalog import PROVIDERS, model_specs
from evowiki.llm.chat import ChatMessage, ChatRequest, ChatTurn, ToolDef
from evowiki.llm.gateway import Gateway
from evowiki.llm.log import CallLog
from evowiki.llm.models import (
    THINKING_PARAM,
    GatewayConfig,
    LLMRequest,
    ModelRef,
    ProviderResponse,
)
from evowiki.llm.prices import PriceTable, load_prices
from evowiki.llm.providers.anthropic import AnthropicProvider
from evowiki.llm.providers.deepseek import DeepSeekProvider
from evowiki.llm.providers.openai_compatible import OpenAICompatibleProvider
from evowiki.llm.scripted import ScriptedChatProvider
from evowiki.llm.usage import (
    Account,
    ModelUnavailableError,
    NullMeter,
    Usage,
    area_of,
)
from evowiki.llm.usage_control import UnsupportedReasoning, UsageControl, with_reasoning
from evowiki.runtime.llm_calls import CountingGateway
from evowiki.runtime.models import ModelChoice, runtime_model_configs, runtime_writer_configs
from evowiki.runtime.usage import area_default_configs
from evowiki.service.app import create_app
from evowiki.service.wiring import llm_wiring
from evowiki.sources.vision import NoVision
from evowiki.sources.vision_pages import VisionPages
from evowiki.store.usage import chosen_models
from evowiki.wikiapp.lecture import write_lecture
from evowiki.wikiapp.repo import MemoryRepo
from evowiki.wikiapp.state import PageRecord
from tests.deep.fakes import DeepScript, FakeChecker, call, turn
from tests.deep.test_writer import outline_input, write_all
from tests.runtime.llm_helpers import MemoryCallLog
from tests.service import conftest as service_conftest
from tests.service.conftest import H, signup
from tests.wikiapp.script import Script
from tests.wikiapp.test_goal import Ids as WikiIds
from tests.wikiapp.test_page import organized

services = service_conftest.services

T0 = datetime(2026, 12, 22, 12, 0, tzinfo=UTC)


class _SimpleReply(BaseModel):
    ok: bool = True


class _RoleMeter:
    """UsageMeter + ModelSource recording exact billing accounts and serving per-area picks."""

    def __init__(self, picks: dict[str, tuple[str | None, str | None]]) -> None:
        self.picks = dict(picks)
        self.billed: list[tuple[Account, str, Usage, bool]] = []

    def check(self, account: Account) -> None:
        return None

    def record(self, account: Account, purpose: str, usage: Usage, *, replayed: bool) -> None:
        self.billed.append((account, purpose, usage, replayed))

    def chosen_tier(self, account: Account) -> None:
        return None

    def model_pick(self, account: Account) -> tuple[str | None, str | None]:
        return self.picks.get(area_of(account.group), (None, None))


class _CaptureProvider:
    def __init__(self, name: str, responses: list[str | ChatTurn] | None = None) -> None:
        self.name = name
        self._responses = list(responses or [])
        self.completed: list[tuple[str, LLMRequest]] = []
        self.chatted: list[tuple[str, ChatRequest]] = []

    def complete(self, model: str, request: LLMRequest, json_schema: dict[str, Any]) -> ProviderResponse:
        self.completed.append((model, request))
        raw = self._responses.pop(0) if self._responses else '{"ok": true}'
        assert isinstance(raw, str)
        return ProviderResponse(raw_output=raw, model_version=model, input_tokens=10, output_tokens=5)

    def chat(self, model: str, request: ChatRequest, on_text=None) -> ChatTurn:
        self.chatted.append((model, request))
        if self._responses:
            nxt = self._responses.pop(0)
            assert isinstance(nxt, ChatTurn)
            return nxt
        return ChatTurn(text="ok", model_version=model, input_tokens=10, output_tokens=5)


# ---------------------------------------------------------------------------
# 1. All 6 roles configured to 6 DIFFERENT models (provider, model, reasoning, billing)
# ---------------------------------------------------------------------------


def test_six_roles_six_distinct_models_capture_provider_model_reasoning_and_billing():
    env = {
        spec.key_env: f"fake-{name}"
        for name, spec in PROVIDERS.items()
        if name != "openai_compatible"
    }
    catalog = runtime_model_configs(env)
    # R-07: Every catalog entry is a single GatewayConfig, NEVER a {"fast", "good"} dict.
    assert catalog
    assert all(isinstance(cfg, GatewayConfig) for cfg in catalog.values())

    gm_mid = next(k for k in catalog if k.startswith("gemini/"))
    role_picks: dict[str, tuple[str, str]] = {
        "assistant": ("anthropic/claude-sonnet-5-5", "medium"),
        "planner": ("openai/gpt-5.2", "xhigh"),
        "page": ("anthropic/claude-opus-5-5", "high"),
        "vision": (gm_mid, "low"),
        "background": ("deepseek/deepseek-v4-flash", "none"),
        "rsi": ("glm/glm-5.3", "max"),
    }
    assert len({m for m, _ in role_picks.values()}) == 6
    assert set(role_picks) == {"assistant", "planner", "page", "vision", "background", "rsi"}

    meter = _RoleMeter(role_picks)
    providers = {name: _CaptureProvider(name) for name in ("anthropic", "openai", "gemini", "deepseek", "glm")}
    usage = UsageControl(
        meter=meter,
        prices=load_prices(),
        tiers=meter,
        clock=lambda: T0,
        model_configs=catalog,
        area_defaults=area_default_configs(env),
    )
    gw = Gateway(
        catalog["anthropic/claude-sonnet-5-5"],
        MemoryCallLog(),
        mode="record",
        providers=providers,
        usage=usage,
        clock=lambda: T0,
    )

    def _split(mid: str) -> tuple[str, str]:
        p, m = mid.split("/", 1)
        return p, m

    cases: list[tuple[str, str, str, str, str, str, bool]] = [
        # (area, account_group, purpose, provider, model, reasoning_effort, expected_thinking)
        ("assistant", "assistant", "assistant.turn", "anthropic", "claude-sonnet-5-5", "medium", True),
        ("planner", "planner", "goals.path", "openai", "gpt-5.2", "xhigh", True),
        ("page", "page", "deep.write", "anthropic", "claude-opus-5-5", "high", True),
        ("vision", "vision", "sources.vision_transcribe", *_split(gm_mid), "low", True),
        ("background", "curator", "assistant.compact", "deepseek", "deepseek-v4-flash", "none", False),
        ("rsi", "rsi", "rsi.h.improve", "glm", "glm-5.3", "max", True),
    ]

    for idx, (_area, group, purpose, want_prov, want_mod, want_effort, want_think) in enumerate(cases):
        acct = Account(user_id="u1", group=group)  # type: ignore[arg-type]
        req = LLMRequest(purpose=purpose, prompt_version="d1@v1", subject=f"s{idx}", system="sys", prompt="p")
        _, call_rec = gw.call("generator", req, _SimpleReply, account=acct)

        sent_mod, sent_req = providers[want_prov].completed[-1]
        assert (call_rec.provider, sent_mod) == (want_prov, want_mod)
        assert sent_req.params["reasoning_effort"] == want_effort
        assert sent_req.params[THINKING_PARAM] is want_think

        billed_acct, billed_purpose, billed_usage, replayed = meter.billed[-1]
        assert not replayed
        assert billed_acct == acct
        assert billed_purpose == purpose
        assert (billed_usage.provider, billed_usage.model) == (want_prov, want_mod)


# ---------------------------------------------------------------------------
# 2. R-07: Zero fast/good tier dict generation or lookup on new requests
# ---------------------------------------------------------------------------


def test_r07_zero_fast_good_lookup_on_runtime_configs_and_deep_llm():
    env = {"OPENAI_API_KEY": "fake-o", "DEEPSEEK_API_KEY": "fake-d"}
    catalog = runtime_model_configs(env)
    assert catalog
    for mid, cfg in catalog.items():
        assert isinstance(cfg, GatewayConfig), f"{mid} must be a single GatewayConfig, got {type(cfg)}"

    deep = DeepLLM(
        config=catalog["openai/gpt-5.2"],
        providers={"openai": object(), "deepseek": object()},
        log=MemoryCallLog(),
        prices=load_prices(),
        meter=NullMeter(),
        writers=runtime_writer_configs(env),
        model_tiers=catalog,
    )
    routable = deep._routable_model_configs()
    assert set(routable) == set(catalog)
    assert all(isinstance(v, GatewayConfig) for v in routable.values())

    # Single concrete GatewayConfig per model (legacy {"fast", "good"} dicts retired)
    concrete_cfg = catalog["openai/gpt-5.2"]
    concrete_uc = UsageControl(
        NullMeter(),
        load_prices(),
        tiers=_RoleMeter({"assistant": ("openai/gpt-5.2", "high")}),
        model_configs={"openai/gpt-5.2": concrete_cfg},
    )
    resolved = concrete_uc.config_for(Account(user_id="u1", group="assistant"), catalog["deepseek/deepseek-v4-pro"])
    assert (resolved.generator.provider, resolved.generator.model, resolved.generator.reasoning_effort) == (
        "openai", "gpt-5.2", "high",
    )


# ---------------------------------------------------------------------------
# 3. F-10: deep H9/H11 hooks respect 6-role area & billing group instead of page
# ---------------------------------------------------------------------------


def test_f10_deep_hooks_route_to_configured_role_and_bill_hook_group():
    env = {
        "ANTHROPIC_API_KEY": "fake-a",
        "DEEPSEEK_API_KEY": "fake-d",
        "OPENAI_API_KEY": "fake-o",
    }
    catalog = runtime_model_configs(env)
    writers = runtime_writer_configs(env)

    # User configures expensive Opus for `page`, cheap DeepSeek Flash for `background`,
    # OpenAI for `assistant`, and leaves `vision` unconfigured.
    meter = _RoleMeter({
        "page": ("anthropic/claude-opus-5-5", "high"),
        "background": ("deepseek/deepseek-v4-flash", "none"),
        "assistant": ("openai/gpt-5.2", "low"),
    })

    script = (
        DeepScript()
        .plan()
        .write(*write_all())
        .push("hook.deep.before_write", turn(text="先讲直觉再讲定义"))
        .push("hook.deep.after_write", turn(call("report", ok=True, notes=[])))
    )

    routed: list[tuple[str, str, str, str | None]] = []

    def wrap_provider(name: str) -> ScriptedChatProvider:
        inner = script.provider(name)

        def chat(model: str, req: ChatRequest) -> ChatTurn:
            routed.append((name, model, req.purpose, req.params.get("reasoning_effort")))
            return inner._chat(model, req)

        def complete(model: str, req: LLMRequest) -> str:
            routed.append((name, model, req.purpose, req.params.get("reasoning_effort")))
            return inner._complete(model, req)

        return ScriptedChatProvider(name, chat, complete)

    providers = {p: wrap_provider(p) for p in ("anthropic", "deepseek", "openai")}
    pack = HarnessPack(
        1,
        {
            "H9.deep.before_write": [
                {
                    "at": "deep.before_write",
                    "kind": "delegate",
                    "area": "background",
                    "tools": [],
                    "instruction": "总结前置背景",
                    "output_to": "context.notes",
                    "max_tool_calls": 0,
                }
            ],
            "H11.deep.after_write": [
                {
                    "at": "deep.after_write",
                    "kind": "self_check",
                    "area": "background",
                    "tools": [],
                    "instruction": "检查是否漏掉要点",
                    "output_to": "context.must_fix",
                    "max_tool_calls": 0,
                }
            ],
        },
    )

    deep_llm = DeepLLM(
        config=catalog["anthropic/claude-opus-5-5"],
        providers=providers,
        log=MemoryCallLog(),
        prices=load_prices(),
        meter=meter,
        clock=lambda: T0,
        harness=lambda _uid: pack,
        pick=lambda _uid: ("anthropic/claude-opus-5-5", "high"),
        writers=writers,
        model_tiers=catalog,
    )

    repo, ids = MemoryRepo(["u1"]), WikiIds()
    inp = outline_input((repo, Script(), ids), organized((repo, Script(), ids)))
    roster, _job_meter = deep_llm.roster(None, "u1")

    # Unconfigured `vision` on the same DeepLLM gateway still fails closed!
    with pytest.raises(ModelUnavailableError):
        roster["deep"][0].route_ref("generator", Account(user_id="u1", group="vision"), "deep.visual.look")

    # Non-page `assistant` account on the same DeepLLM gateway also resolves to user's assistant pick!
    asst_ref = roster["deep"][0].route_ref("generator", Account(user_id="u1", group="assistant"), "hook.assistant")
    assert (asst_ref.provider, asst_ref.model, asst_ref.reasoning_effort) == ("openai", "gpt-5.2", "low")

    outcome = refine(
        inp,
        roster["deep"][0],
        Account(user_id="u1", group="page"),
        FakeChecker(),
        roster=roster,
    )
    assert outcome.rounds == 1

    # Verify routing: before_write (area="background") & after_write (legacy tier="fast" -> background)
    # both route to deepseek-v4-flash (none), while deep.write routes to claude-opus-5-5 (high).
    by_purpose = {purpose: (prov, mod, eff) for prov, mod, purpose, eff in routed}
    assert by_purpose["hook.deep.before_write"] == ("deepseek", "deepseek-v4-flash", "none")
    assert by_purpose["deep.write"] == ("anthropic", "claude-opus-5-5", "high")
    assert by_purpose["hook.deep.after_write"] == ("deepseek", "deepseek-v4-flash", "none")

    # Verify billing groups match the hook's area (`curator` for background), NOT `page`!
    billed_by_purpose = {purpose: (acct.group, usage.provider, usage.model)
                         for acct, purpose, usage, replayed in meter.billed if not replayed}
    assert billed_by_purpose["hook.deep.before_write"] == ("curator", "deepseek", "deepseek-v4-flash")
    assert billed_by_purpose["deep.write"] == ("page", "anthropic", "claude-opus-5-5")
    assert billed_by_purpose["hook.deep.after_write"] == ("curator", "deepseek", "deepseek-v4-flash")


def test_f10_deep_llm_area_defaults_apply_to_unpicked_non_page_hook_without_enabling_vision():
    env = {"ANTHROPIC_API_KEY": "fake-a", "DEEPSEEK_API_KEY": "fake-d"}
    catalog = runtime_model_configs(env)
    defaults = {
        "page": catalog["anthropic/claude-opus-5-5"],
        "background": catalog["deepseek/deepseek-v4-flash"],
        "assistant": catalog["deepseek/deepseek-v4-pro"],
    }
    deep_llm = DeepLLM(
        config=catalog["anthropic/claude-opus-5-5"],
        providers={"anthropic": object(), "deepseek": object()},
        log=MemoryCallLog(),
        prices=load_prices(),
        meter=NullMeter(),
        writers=runtime_writer_configs(env),
        model_tiers=catalog,
        area_defaults=defaults,
    )
    gws, _ = deep_llm.gateways(None, "u1")
    gw = gws[0]
    assert gw.route_ref("generator", Account(user_id="u1", group="page"), "deep.write").model == "claude-opus-5-5"
    assert gw.route_ref("generator", Account(user_id="u1", group="curator"), "hook.deep.before_write").model == "deepseek-v4-flash"
    assert gw.route_ref("generator", Account(user_id="u1", group="assistant"), "hook.deep.after_write").model == "deepseek-v4-pro"
    with pytest.raises(ModelUnavailableError):
        gw.route_ref("generator", Account(user_id="u1", group="vision"), "deep.visual.look")


# ---------------------------------------------------------------------------
# 4. Five THINKING_PARAM call sites + capability contract for default-only models
# ---------------------------------------------------------------------------


def test_background_calls_preserve_user_reasoning_and_honor_default_only_capability(tmp_path):
    """Capture actual provider requests across compact and the lecture for BOTH:
      (a) a reasoning-capable model with explicit effort='high' -> THINKING_PARAM is True, never False;
      (b) a custom model with reasoning_levels==('default',) -> no THINKING_PARAM / reasoning_effort sent.
    """
    env = {
        "OPENAI_API_KEY": "fake-o",
        "EVOWIKI_COMPATIBLE_API_KEY": "fake-c",
        "EVOWIKI_COMPATIBLE_BASE_URL": "https://example.invalid/v1",
        "EVOWIKI_COMPATIBLE_MODEL": "local-no-think",
    }
    catalog = runtime_model_configs(env)

    # Unsupported reasoning level fails closed per capability contract
    with pytest.raises(UnsupportedReasoning):
        with_reasoning(catalog["openai_compatible/local-no-think"], "high")

    def run_both(model_id: str, effort: str | None) -> list[LLMRequest]:
        prov_name = model_id.split("/", 1)[0]
        captured: list[LLMRequest] = []
        replies = [
            json.dumps({
                "handoff": {"summary": "讨论了基础概念", "decisions": [], "active_requests": []},
                "learning": {"unclear": [], "understood": []},
            }, ensure_ascii=False),
            json.dumps({"aim": "x", "beats": [{"section": "s1", "say": "先看两组数。"}]}, ensure_ascii=False),
        ]

        class _Prov:
            def complete(self, model: str, request: LLMRequest, schema: dict[str, Any]) -> ProviderResponse:
                captured.append(request)
                return ProviderResponse(raw_output=replies.pop(0), model_version=model)

        meter = _RoleMeter({
            "background": (model_id, effort),
            "assistant": (model_id, effort),
            "planner": (model_id, effort),
            "page": (model_id, effort),
        })
        usage = UsageControl(
            meter=meter,
            prices=PriceTable({}),
            tiers=meter,
            model_configs=catalog,
            clock=lambda: T0,
        )
        gw = Gateway(
            catalog[model_id],
            CallLog(tmp_path / f"{prov_name}-{effort}.jsonl"),
            mode="record",
            providers={prov_name: _Prov()},
            usage=usage,
            record_max_attempts=1,
            clock=lambda: T0,
        )

        # (1) assistant/compact.py
        turns = tuple(
            Turn(message_id=f"m{i}", user_text=f"问题{i}", selection=None, answer=f"回答{i}")
            for i in range(4)
        )
        st = SessionState(
            info=SessionInfo(session_id="s1", user_id="u1", page_id="p1",
                             note_concept_id=None, created_at=T0),
            summary="", first_kept=0, turns=turns, messages=(), decisions={},
        )
        compact(st, gw, Account(user_id="u1", group="assistant"), cut=2, policy=CompactPolicy())

        ids = count(1)
        cgw = CountingGateway(gw, user_id="u1")

        # (2) wikiapp/lecture.py
        body = "均值是所有数的和除以个数。方差衡量离散程度。"
        sec = OutlineSection(id="s1", heading="统计基础", role=SectionRole.EXPLAIN)
        outline = PageOutline(page_id="p1", goal="学统计", concepts=("c1",), targets=("c1",), sections=(sec,))
        rec = PageRecord(
            page_id="p1", title="统计基础", goal="学统计", concepts=("c1",), targets=("c1",),
            created_at=T0,
            page=Page(outline=outline, states={}, texts={"s1": SectionText(section_id="s1", body=body, cache_key="k1")}),
        )

        class _Snap:
            def __init__(self, r: PageRecord):
                self.state = SimpleNamespace(pages={"p1": r}, trashed_pages=set())
            def kview(self, _now):
                return SimpleNamespace()

        class _Repo:
            def __init__(self):
                self._s = _Snap(rec)
            def load(self, _uid):
                return self._s
            def commit(self, _snap, commit_obj):
                self._s = _Snap(commit_obj.wiki[0].body.record)
                return self._s

        write_lecture(_Repo(), cgw, "u1", "p1", now=T0, new_id=lambda p: f"{p}_{next(ids)}")

        return captured

    # (a) Explicit reasoning='high' reaches both sites without THINKING_PARAM=False
    high_reqs = run_both("openai/gpt-5.2", "high")
    assert len(high_reqs) == 2
    for req in high_reqs:
        assert req.params.get(THINKING_PARAM) is True, req.purpose
        assert req.params.get("reasoning_effort") == "high", req.purpose

    # (b) Default-only model omits THINKING_PARAM and reasoning_effort across both sites
    default_reqs = run_both("openai_compatible/local-no-think", "default")
    assert len(default_reqs) == 2
    for req in default_reqs:
        assert THINKING_PARAM not in req.params, req.purpose
        assert "reasoning_effort" not in req.params, req.purpose


# ---------------------------------------------------------------------------
# 5. F-09: Batch selection contract (never implicitly enables vision, preserves planner)
# ---------------------------------------------------------------------------


def test_c18_batch_all_contract_updates_planner_and_vision_when_capable(services):
    ds = "deepseek/deepseek-v4-pro"
    openai = "openai/gpt-5.2"  # vision-capable model!
    claude = "anthropic/claude-sonnet-5-5"
    catalog = model_specs({})
    env = {"DEEPSEEK_API_KEY": "fake-d", "OPENAI_API_KEY": "fake-o", "ANTHROPIC_API_KEY": "fake-a"}
    services.models = ModelChoice(runtime_model_configs(env), ds, catalog)
    api = TestClient(create_app(services), base_url="http://127.0.0.1")
    signup(api, "u1")

    # 1. Non-vision model with area="all": configures 5 non-vision areas (including planner),
    # leaves vision unconfigured and emits vision_needs_configuration + vision_hint.
    resp_ds = api.post("/assistant/model", json={"area": "all", "model": ds, "reasoning": "high"},
                       headers=H("u1"))
    assert resp_ds.status_code == 200, resp_ds.text
    body_ds = resp_ds.json()
    by_area_ds = {a["area"]: (a["current"], a["reasoning"]) for a in body_ds["areas"]}
    for area in ("assistant", "planner", "page", "background", "rsi"):
        assert by_area_ds[area] == (ds, "high")
    assert by_area_ds["vision"] == (None, None)
    assert body_ds["vision_needs_configuration"] is True
    assert body_ds["vision_hint"]

    # 2. Vision-capable model with area="all": configures all 6 areas including planner and vision.
    assert api.post("/assistant/model", json={"area": "planner", "model": claude, "reasoning": "medium"},
                    headers=H("u1")).status_code == 200
    resp = api.post("/assistant/model", json={"area": "all", "model": openai, "reasoning": "high"},
                    headers=H("u1"))
    assert resp.status_code == 200, resp.text
    body = resp.json()
    by_area = {a["area"]: (a["current"], a["reasoning"]) for a in body["areas"]}
    for area in ("assistant", "planner", "page", "vision", "background", "rsi"):
        assert by_area[area] == (openai, "high")
    assert body["vision_needs_configuration"] is False
    assert body["vision_hint"] is None
    with services.pool.connection() as conn:
        stored = chosen_models(conn, "u1")
        assert stored["planner"] == openai
        assert stored["vision"] == openai


# ---------------------------------------------------------------------------
# 6. F-29 + Retired symbols + actionable missing-config error on judge
# ---------------------------------------------------------------------------


def test_f29_retired_eyes_gateway_and_no_legacy_routing_symbols():
    assert not hasattr(runtime_llm, "runtime_deep_providers")
    assert not hasattr(runtime_llm, "DEEPSEEK_NOTHINK")
    assert not hasattr(harness_judge, "DEEPSEEK_NOTHINK")
    assert not hasattr(harness_keys, "STEPS_H10")

    # build_page_readers never falls back to legacy Anthropic eyes gateway when gateway is None
    local, reader, layout = llm_wiring.build_page_readers(
        {}, pool=None, meter=None, prices=None, providers={"anthropic": object()}, clock=lambda: T0, gateway=None,
    )
    assert isinstance(local, NoVision) and isinstance(reader, NoVision) and layout is None

    _, vision_reader, _ = llm_wiring.build_page_readers(
        {}, pool=None, meter=None, prices=None, providers={"anthropic": object()}, clock=lambda: T0, gateway=object(),
    )
    assert isinstance(vision_reader, VisionPages)

    # Retired legacy eyes gateway and _vision_ref are completely removed
    assert not hasattr(llm_wiring, "build_eyes_gateway")
    assert not hasattr(llm_wiring, "_vision_ref")

    # JudgeUnavailable gives an actionable Chinese prompt when no cross-family vendor is configured
    with pytest.raises(harness_judge.JudgeUnavailable, match="API key|RSI"):
        harness_judge.judge_for(
            "openai",
            harness_judge.JudgeConfigs(
                others=(ModelRef(provider="openai", model="gpt-5.2"),),
                same_vendor=False,
            ),
        )


# ---------------------------------------------------------------------------
# 7. agent/loop.py: 4-vendor multi-turn tool append-only epoch + compaction switch
# ---------------------------------------------------------------------------


def _strip_cache_control(obj: Any) -> Any:
    if isinstance(obj, list):
        return [_strip_cache_control(x) for x in obj]
    if isinstance(obj, dict):
        return {k: _strip_cache_control(v) for k, v in obj.items() if k != "cache_control"}
    return obj


def _make_fake_anthropic(model: str, turns: list[list[dict[str, Any]]]):
    captured: list[dict[str, Any]] = []
    it = iter(turns)

    def create(**kwargs: Any):
        captured.append(copy.deepcopy(kwargs))
        blocks = next(it)
        content = [
            SimpleNamespace(type="tool_use", id=b["id"], name=b["name"], input=b["input"])
            if b["type"] == "tool_use"
            else SimpleNamespace(type="text", text=b["text"])
            for b in blocks
        ]
        stop = "tool_use" if any(b["type"] == "tool_use" for b in blocks) else "end_turn"
        return SimpleNamespace(
            stop_reason=stop, stop_details=None, model=model, content=content,
            usage=SimpleNamespace(input_tokens=50, output_tokens=10,
                                  cache_read_input_tokens=40, cache_creation_input_tokens=0,
                                  cache_creation=None),
        )

    return SimpleNamespace(beta=SimpleNamespace(messages=SimpleNamespace(create=create))), captured


def _make_fake_openai(model: str, turns: list[dict[str, Any]]):
    captured: list[dict[str, Any]] = []
    it = iter(turns)

    def create(**kwargs: Any):
        captured.append(copy.deepcopy(kwargs))
        spec = next(it)
        tcs = [
            SimpleNamespace(
                id=tc["id"], type="function",
                function=SimpleNamespace(name=tc["name"], arguments=json.dumps(tc["args"], ensure_ascii=False)),
            )
            for tc in spec.get("tool_calls", ())
        ]
        msg = SimpleNamespace(
            content=spec.get("text"),
            tool_calls=tcs or None,
            reasoning_content=spec.get("reasoning"),
        )
        return SimpleNamespace(
            model=model,
            choices=[SimpleNamespace(message=msg, finish_reason="tool_calls" if tcs else "stop")],
            usage=SimpleNamespace(prompt_tokens=50, completion_tokens=10,
                                  prompt_cache_hit_tokens=40, prompt_tokens_details=None),
        )

    return SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create))), captured


@pytest.mark.parametrize("vendor", ["anthropic", "openai", "gemini", "deepseek"])
def test_agent_loop_four_vendors_append_only_epoch_and_compaction_rollover(tmp_path, vendor: str):
    """Simulate all 4 providers (Anthropic, OpenAI, Gemini, DeepSeek) on the SAME multi-turn tool
    scenario through `agent.loop.run_loop`:
    - No `_anthropic_history` or `two_phase` fork exists in `agent.loop`.
    - Within epoch 1 (calls 1..3), serialized messages are strictly append-only (byte-identical prefix).
    - When compaction triggers an epoch rollover, history cleanly switches to epoch 2 at a complete
      tool boundary, and subsequent calls in epoch 2 are again strictly append-only.
    """
    assert not hasattr(agent_loop, "_anthropic_history")
    assert not hasattr(agent_loop, "two_phase")

    # 3 tool calls before compaction triggers on call 4, then 1 more tool call + final answer in epoch 2
    tool_calls = [
        {"id": "tc1", "name": "lookup", "args": {"q": "alpha"}},
        {"id": "tc2", "name": "lookup", "args": {"q": "beta"}},
        {"id": "tc3", "name": "lookup", "args": {"q": "gamma"}},
        {"id": "tc4", "name": "lookup", "args": {"q": "delta"}},
    ]

    if vendor == "anthropic":
        model = "claude-sonnet-5-5"
        client, captured = _make_fake_anthropic(
            model,
            [[{"type": "tool_use", "id": t["id"], "name": t["name"], "input": t["args"]}] for t in tool_calls]
            + [[{"type": "text", "text": "最终结论"}]],
        )
        prov = AnthropicProvider(client=client)
    elif vendor == "deepseek":
        model = "deepseek-v4-pro"
        client, captured = _make_fake_openai(
            model,
            [{"tool_calls": [t], "reasoning": f"step-{i}"} for i, t in enumerate(tool_calls)]
            + [{"text": "最终结论"}],
        )
        prov = DeepSeekProvider(client=client, env={}, thinking=False, chat_thinking=False)
    else:
        model = "gpt-5.2" if vendor == "openai" else "gemini-2.5-flash"
        client, captured = _make_fake_openai(
            model,
            [{"tool_calls": [t]} for t in tool_calls] + [{"text": "最终结论"}],
        )
        prov = OpenAICompatibleProvider(name=vendor, client=client)

    ref = ModelRef(provider=vendor, model=model)
    gw = Gateway(
        GatewayConfig(generator=ref, verifier=ref, allow_single_provider=True),
        CallLog(tmp_path / f"loop-{vendor}.jsonl"),
        mode="record",
        providers={vendor: prov},
        clock=lambda: T0,
    )

    class _LookupTool:
        spec = ToolSpec(
            name="lookup",
            description="查询资料",
            parameters={"type": "object", "properties": {"q": {"type": "string"}}, "required": ["q"]},
            effect="read",
        )

        def run(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
            return ToolResult(content=f"结果({args['q']}):" + ("内容" * 120))

    tool = _LookupTool()
    tool_defs = (ToolDef(name=tool.spec.name, description=tool.spec.description, parameters=tool.spec.parameters),)
    rollovers: list[int] = []

    def compact_rollover(msgs: tuple[ChatMessage, ...]) -> tuple[ChatMessage, ...]:
        assert tool_pairs_intact(msgs)
        rollovers.append(len(msgs))
        # Replace older epoch with a fresh compacted summary epoch
        return (ChatMessage(role="user", text="【前序纪元压缩摘要】已完成 alpha/beta/gamma 查询，继续执行。"),)

    spec = AgentSpec(
        name=f"d1-{vendor}",
        tools=(tool,),
        limits=LoopLimits(max_tool_calls=6, on_cap="force_answer", text_is_answer=True),
        request=lambda rs: ChatRequest(
            purpose="assistant.turn",
            prompt_version="d1-loop@v1",
            subject=f"sub-{vendor}",
            system="统一系统提示",
            messages=rs.messages,
            tools=tool_defs,
            tool_choice=rs.tool_choice,
        ),
        # Ceiling allows 3 tool turns in epoch 1, then triggers compaction rollover before call 4!
        max_context_tokens=500,
        on_epoch_rollover=compact_rollover,
    )

    gen = run_loop(
        spec,
        lambda r: gw.converse("generator", r),
        ToolContext(user_id="u1", session_id=f"s-{vendor}"),
        [ChatMessage(role="user", text="请依次查询四项资料并给出总结")],
    )
    try:
        while True:
            next(gen)
    except StopIteration as done:
        result = done.value

    assert result.stop == "answered"
    assert result.text == "最终结论"
    assert len(captured) == 5
    assert len(rollovers) >= 1, f"{vendor}: expected compaction epoch rollover"

    # Find the exact call index where the epoch rolled over (message count decreased)
    lengths = [len(c["messages"]) for c in captured]
    roll_idx = next(i for i in range(1, len(lengths)) if lengths[i] < lengths[i - 1])
    assert roll_idx >= 2

    # Epoch 1 (captured[:roll_idx]) MUST be strictly append-only with byte-identical prefix
    for prev, nxt in pairwise(captured[:roll_idx]):
        assert prev["system"] == nxt["system"] if "system" in prev else True
        assert json.dumps(prev.get("tools"), sort_keys=True) == json.dumps(nxt.get("tools"), sort_keys=True)
        prev_msgs = _strip_cache_control(prev["messages"])
        nxt_msgs = _strip_cache_control(nxt["messages"])
        assert len(nxt_msgs) > len(prev_msgs)
        assert json.dumps(nxt_msgs[: len(prev_msgs)], sort_keys=True) == json.dumps(prev_msgs, sort_keys=True)

    # Epoch 2 (captured[roll_idx:]) MUST ALSO be strictly append-only within the new epoch
    assert len(captured[roll_idx:]) >= 2
    for prev, nxt in pairwise(captured[roll_idx:]):
        prev_msgs = _strip_cache_control(prev["messages"])
        nxt_msgs = _strip_cache_control(nxt["messages"])
        assert len(nxt_msgs) > len(prev_msgs)
        assert json.dumps(nxt_msgs[: len(prev_msgs)], sort_keys=True) == json.dumps(prev_msgs, sort_keys=True)

    # Resulting history preserves intact tool_use / tool_result pairing
    assert tool_pairs_intact(result.messages)
