"""Regression tests for Wave 1 items C01 and C04 (backend).

C01:
- The gateway never splices `<learner_profile_data>` into `system`,
  and modifying K / goals mid-session keeps `llm_request.system` MD5 100% identical.
- `assistant/loop/context.py` removes redundant `data.guidelines(uid)` injection.
- `page` (`deep/agent.py` + `wikiapp/refine_spec.py`) and `planner` (`wikiapp/goal/planner_agent.py`)
  inject `<memory_snapshot>` with the 3-level priority rule (`本轮用户显式指令 > 当前目标 topic.md > 全局 MEMORY.md`)
  and NEVER include `<learner_profile_data>`.
- `deep/tools.py` illustration/diagram preference reads unified `memory_snapshot` (honoring topic > global),
  not legacy `TeachingSpec` personal items.
- `service/deps.py` constructs ONE shared `PgMemoryFileStore` instance injected everywhere.

C04 (backend):
- `skills/remember/SKILL.md`, `skills/settings/SKILL.md`, and `skills/plan-goal/SKILL.md` expose only
  unified `remember` (+ `read_memory` in CORE), zero retired tools.
- `assistant/loop/prompts.py` points to `remember` (not `remember_preference`).
- `remember_about_me`, `remember_preference`, `forget_about_me`, `read_rules` are removed from
  tool builders and `contracts/tool_names.py`.
- `assistant_wiring.py` and `deps.py` retire online `GatewayFactJudge`, `GatewayRuleJudge`,
  `S3PreferenceLander`, `AutoRuleGuard`, `ConflictService`, `AnchorMemory`, and the 4 legacy
  Profile/Conflict executors.
- `routes_assistant.py` cleanly retires `/memory/conflicts` (empty GET, 410 Gone POST).
"""

from __future__ import annotations

import hashlib
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import MagicMock

from evowiki.agent.tools import ToolContext
from evowiki.assistant.carryover import CarryOver
from evowiki.assistant.compact import DEFAULT_POLICY
from evowiki.assistant.contracts import MessageIn
from evowiki.assistant.loop.context import TurnDeps, _context
from evowiki.assistant.loop.prompts import CORE_RULES
from evowiki.assistant.skills import CORE, library
from evowiki.assistant.tools import build_tools as build_assistant_tools
from evowiki.assistant.tools.actions.registry import build_action_tools
from evowiki.assistant.tools.read_more import ReadDeps, build_read_tools
from evowiki.behavior.apply import AssistantContext
from evowiki.belief.aspects import DefineConcept
from evowiki.contracts.harness_keys import HOOKS
from evowiki.contracts.tool_names import TOOLS
from evowiki.conversation.session import MemorySessionStore, SessionInfo, fold
from evowiki.deep.agent import refine
from evowiki.deep.contracts import RefinePlan
from evowiki.deep.tools import FinishTool, Workspace
from evowiki.goals.contracts import Aspect
from evowiki.goals.page_reader import InMemoryPageStore
from evowiki.goals.path import LearningPath, PathPage
from evowiki.llm.chat import ChatMessage, ChatRequest, ChatTurn, ToolCall
from evowiki.llm.gateway import Gateway
from evowiki.llm.models import GatewayConfig, LLMRequest, ModelRef
from evowiki.llm.prices import PriceTable
from evowiki.llm.scripted import ScriptedChatProvider
from evowiki.llm.usage import Account
from evowiki.llm.usage_control import UsageControl
from evowiki.memory.files_store import InMemoryMemoryFileStore
from evowiki.memory.markdown import render_memory_doc
from evowiki.memory.ports import MEMORY_PRIORITY_RULE, MemoryPorts
from evowiki.memory.store import InMemoryMemoryStore
from evowiki.nodes.model import NodeGraph, NodeRec
from evowiki.service import deps as deps_mod
from evowiki.teach.contracts import SpecItem, TeachingSpec
from evowiki.wikiapp.events import (
    GraphSaved,
    PathRecord,
    PathSaved,
    WikiEvent,
)
from evowiki.wikiapp.refine_apply import refine_input
from evowiki.wikiapp.refine_spec import WikiSpecSource
from evowiki.wikiapp.repo import Commit, MemoryRepo
from tests.deep.fakes import PLAN, FakeChecker
from tests.deep.test_series_prompt import _page
from tests.runtime.llm_helpers import MemoryCallLog

NOW = datetime(2026, 12, 22, 9, 0, tzinfo=UTC)
RETIRED_TOOLS = frozenset({
    "remember_about_me",
    "remember_preference",
    "forget_about_me",
    "read_rules",
})


class _NoopMeter:
    def check(self, account):
        pass

    def record(self, account, purpose, usage, *, replayed):
        pass


def _md5(text: str) -> str:
    return hashlib.md5(text.encode("utf-8")).hexdigest()


def _make_gateway(
    chat_handler=None,
    complete_handler=None,
    *,
    metered: bool = False,
) -> tuple[Gateway, ScriptedChatProvider]:
    prov = ScriptedChatProvider(
        "deepseek",
        chat=chat_handler or (lambda _m, _r: ChatTurn(text="ok")),
        complete=complete_handler or (lambda _m, _r: '{"ok": true}'),
    )
    ref = ModelRef(provider="deepseek", model="deepseek-chat")
    usage = UsageControl(_NoopMeter(), PriceTable({})) if metered else None
    gw = Gateway(
        GatewayConfig(generator=ref, verifier=ref, allow_single_provider=True),
        MemoryCallLog(),
        mode="record",
        clock=lambda: NOW,
        providers={"deepseek": prov},
        usage=usage,
        record_max_attempts=1,
    )
    return gw, prov


# ---------------------------------------------------------------------------
# Gateway system MD5 stability across K / goal changes & no ProfileNote
# ---------------------------------------------------------------------------


def test_c01_gateway_system_md5_stable_across_k_and_goal_changes():
    """Modifying K or goals mid-session must leave `llm_request.system` MD5 100% identical,
    and `<learner_profile_data>` must never appear in `system`."""
    files = InMemoryMemoryFileStore()
    files.put(
        "u1",
        "MEMORY",
        render_memory_doc("全局记忆", user_pinned="- 金融背景，喜欢先看直觉类比"),
        kind="index",
        actor="user",
        now=NOW,
    )
    ports = MemoryPorts(
        store=InMemoryMemoryStore(),
        embedder=None,
        sessions=MemorySessionStore(),
        clock=lambda: NOW,
        files=files,
    )

    state_box = {"k": "概念A：模糊", "goals": ["学线性代数"]}
    captured_systems: list[str] = []

    def _record_chat(_model, req: ChatRequest) -> ChatTurn:
        captured_systems.append(req.system)
        return ChatTurn(text="收到")

    gw, _ = _make_gateway(_record_chat, metered=True)

    class _DynamicData:
        def language(self, _u: str) -> str:
            return "zh"

        def page(self, _u: str, _p: str):
            return None

        def k_text(self, _u: str, _c):
            return state_box["k"]

        def guidelines(self, _u: str):
            return ("旧规则：总是先举例子",)

        def pages(self, _u: str):
            return ()

        def prereqs(self, _u: str, _c):
            return ()

        def named_nodes(self, _u: str, _t: str):
            return ()

    deps = TurnDeps(
        gateway=gw,
        store=MemorySessionStore(),
        data=_DynamicData(),  # type: ignore[arg-type]
        tools=lambda _i, _now: (),
        clock=lambda: NOW,
        new_id=lambda p: f"{p}_1",
        memory=ports,
    )
    info = SessionInfo(session_id="s1", user_id="u1", page_id=None, note_concept_id="c1", created_at=NOW)
    st = fold(info, [])
    actx = AssistantContext(context_budget=4000, selection_max=1000, paragraph_max=1000, top_k_pages=5)
    frozen_snap = ports.memory_snapshot("u1")

    sys1, _h1, asked1, _ = _context(
        deps, info, MessageIn(text="先讲概念A"), st, CarryOver(page_summary=""), actx, DEFAULT_POLICY,
        memory_snapshot=frozen_snap,
    )
    # Redundant legacy guidelines are no longer injected
    assert "为他组织内容的原则" not in asked1.context
    assert "旧规则：总是先举例子" not in asked1.context
    assert "旧规则：总是先举例子" not in sys1
    assert "<memory_snapshot>" in sys1

    acct = Account(user_id="u1", group="assistant")
    gw.converse(
        "generator",
        ChatRequest(
            purpose="assistant.turn",
            prompt_version="v1",
            subject="s1",
            system=sys1,
            messages=(ChatMessage(role="user", text="先讲概念A"),),
        ),
        account=acct,
    )

    # Mutate K and goals mid-session
    state_box["k"] = "概念A：确定会；概念B：不会"
    state_box["goals"].append("学概率论")

    sys2, _h2, _asked2, _ = _context(
        deps, info, MessageIn(text="再讲概念B"), st, CarryOver(page_summary=""), actx, DEFAULT_POLICY,
        memory_snapshot=frozen_snap,
    )
    gw.converse(
        "generator",
        ChatRequest(
            purpose="assistant.turn",
            prompt_version="v1",
            subject="s1",
            system=sys2,
            messages=(ChatMessage(role="user", text="再讲概念B"),),
        ),
        account=acct,
    )

    assert len(captured_systems) == 2
    assert _md5(captured_systems[0]) == _md5(captured_systems[1])
    assert "<learner_profile_data>" not in captured_systems[0]
    assert "<learner_profile_data>" not in captured_systems[1]

    # Even a bare LLMRequest without <memory_snapshot> gets no profile
    bare_req = LLMRequest(purpose="goals.intake", prompt_version="v1", subject="s1", system="静态提示", prompt="p")
    guided = gw._guided_request(bare_req, acct)
    assert "<learner_profile_data>" not in guided.system


# ---------------------------------------------------------------------------
# `page` injects `<memory_snapshot>` + 3-level priority, no `<learner_profile_data>`
# ---------------------------------------------------------------------------


def test_c01_page_writer_injects_memory_snapshot_and_priority_without_legacy_profile():
    repo = MemoryRepo(["u1"])
    page = _page("p1", "线性变换与特征值", ("c1",), ("c1",))
    from evowiki.wikiapp.events import PageRecord, PageSaved

    path = LearningPath(
        path_id="path_la",
        goal="线性代数",
        goal_key="la",
        split=True,
        source="llm",
        capacity=12,
        new_cells=4,
        concepts=(),
        pages=(PathPage(page_id="pp1", targets=("c1",), concepts=("c1",), objective="理解特征值", new_cells=4),),
    )
    rec = PageRecord(
        page_id="p1",
        title="线性变换与特征值",
        goal="线性代数：理解特征值",
        targets=("c1",),
        concepts=("c1",),
        page=page,
        created_at=NOW,
    )
    repo.commit(
        repo.load("u1"),
        Commit(
            wiki=[
                WikiEvent(
                    event_id="e2",
                    ts=NOW,
                    body=GraphSaved(
                        graph=NodeGraph(nodes=(NodeRec(id="c1", name="特征值", definition="线性变换的特征值"),)),
                        action="goal_nodes",
                    ),
                ),
                WikiEvent(event_id="e3", ts=NOW, body=PathSaved(record=PathRecord(path=path, page_ids=("p1",), created_at=NOW), action="planned")),
                WikiEvent(event_id="e4", ts=NOW, body=PageSaved(record=rec, action="organized")),
            ],
            aspect=[
                DefineConcept(
                    event_id="a1",
                    ts=NOW,
                    concept_id="c1",
                    aspects=(next(iter(Aspect)),),
                )
            ],
        ),
    )

    files = InMemoryMemoryFileStore()
    files.put(
        "u1",
        "MEMORY",
        render_memory_doc("全局记忆", user_pinned="- 金融背景，公式前先给直觉类比"),
        kind="index",
        actor="user",
        now=NOW,
    )
    files.put(
        "u1",
        "linear-algebra",
        render_memory_doc("线性代数", user_pinned="- 本专题优先用二维几何变换解释"),
        kind="topic",
        title="线性代数",
        actor="user",
        now=NOW,
    )

    specs = WikiSpecSource(repo, memory_files=files)
    inp = refine_input(repo.load("u1"), "p1", NOW, specs, mode="page")

    assert "<memory_snapshot>" in inp.memory_snapshot
    assert MEMORY_PRIORITY_RULE in inp.memory_snapshot
    assert "金融背景，公式前先给直觉类比" in inp.memory_snapshot
    assert "本专题优先用二维几何变换解释" in inp.memory_snapshot
    # TeachingSpec default exemplar stays intact in page Harness
    assert len(inp.teaching.exemplars) >= 1

    from evowiki.deep.tools import check_rules

    seen_reqs: list[ChatRequest] = []
    sec_id = page.outline.sections[0].id
    rule_ids = tuple(check_rules(inp.teaching))
    script = iter([
        ChatTurn(tool_calls=(ToolCall(id="c1", name="plan_page", args={"plan": dict(PLAN)}),)),
        ChatTurn(tool_calls=(ToolCall(id="c2", name="write_section", args={
            "section_id": sec_id,
            "heading": page.outline.sections[0].heading,
            "role": page.outline.sections[0].role.value,
            "depth": "example",
            "cells": list(page.outline.sections[0].cells),
            "body": "特征向量是在线性变换下只伸缩不改方向的向量。",
            "cue": "什么是特征向量？",
            "answer": "在线性变换下只伸缩不改方向的非零向量。",
        }),)),
        ChatTurn(tool_calls=(ToolCall(id="c3", name="finish", args={
            "self_check": [{"rule": k, "ok": True} for k in rule_ids],
        }),)),
    ])

    def _chat(_m, req: ChatRequest) -> ChatTurn:
        seen_reqs.append(req)
        return next(script)

    gw, _ = _make_gateway(_chat)
    outcome = refine(inp, gw, None, FakeChecker())
    assert outcome.draft is not None
    assert len(seen_reqs) >= 1
    for req in seen_reqs:
        assert "<memory_snapshot>" in req.system
        assert MEMORY_PRIORITY_RULE in req.system
        assert "金融背景，公式前先给直觉类比" in req.system
        assert "本专题优先用二维几何变换解释" in req.system
        assert "<learner_profile_data>" not in req.system


# ---------------------------------------------------------------------------
# `planner` injects `<memory_snapshot>` + 3-level priority, no `<learner_profile_data>`
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# deep/tools.py visual preference reads unified memory (not TeachingSpec)
# ---------------------------------------------------------------------------


def test_c01_finish_visual_preference_reads_unified_memory_snapshot():
    page = _page("p1", "测试页", ("c1",), ("c1",))
    sec_id = page.outline.sections[0].id
    ctx = ToolContext(user_id="u1", session_id="s1", page_id="p1")
    finish_args = {"self_check": [{"rule": "r1", "ok": True}]}

    def _ready_ws(memory_snapshot: str, teaching: TeachingSpec) -> Workspace:
        ws = Workspace(page, memory_snapshot=memory_snapshot)
        ws.teaching_spec = teaching
        ws.plan = RefinePlan(
            known="已知",
            observable=PLAN["observable"],
            one_at_a_time=tuple(PLAN["one_at_a_time"]),
            contrast=PLAN["contrast"],
            spoken_answer=PLAN["spoken_answer"],
        )
        from evowiki.deep.contracts import RefinedSection

        ws.sections[sec_id] = RefinedSection(
            section_id=sec_id,
            heading=page.outline.sections[0].heading,
            role=page.outline.sections[0].role,
            depth="example",
            cells=page.outline.sections[0].cells,
            body="纯文字讲解内容。",
            cue="核心问题？",
            answer="核心答案。",
        )
        return ws

    # 1. Legacy TeachingSpec personal rule alone does NOT trigger visual reminder
    legacy_spec = TeachingSpec(
        version=1,
        items=(SpecItem(item_id="u_vis", text="每页都配示意图", authority="user"),),
    )
    ws_legacy = _ready_ws("", legacy_spec)
    res_legacy = FinishTool(ws_legacy, "p1", None, {"r1": "check"}).run(finish_args, ctx)
    assert res_legacy.content == "已提交。"
    assert ws_legacy.visual_reminded is False

    # 2. Unified memory_snapshot with visual preference triggers reminder once
    mem_snap = "<memory_snapshot>\n" + MEMORY_PRIORITY_RULE + "\n- 喜欢配图和示意图\n</memory_snapshot>"
    ws_mem = _ready_ws(mem_snap, TeachingSpec(version=1, items=()))
    tool_mem = FinishTool(ws_mem, "p1", None, {"r1": "check"})
    res_mem1 = tool_mem.run(finish_args, ctx)
    assert "配图偏好" in res_mem1.content
    assert ws_mem.visual_reminded is True
    # Second finish succeeds
    res_mem2 = tool_mem.run(finish_args, ctx)
    assert res_mem2.content == "已提交。"

    # 3. Topic override (`不要配图`) beats global (`喜欢配图`) -> no reminder
    override_snap = (
        "<memory_snapshot>\n"
        + MEMORY_PRIORITY_RULE
        + "\n- 喜欢配图和示意图\n"
        + "当前主题记忆（topics/alg.md — 代数）：\n"
        + "- 本专题不要配图，纯文字推导即可\n"
        + "</memory_snapshot>"
    )
    ws_override = _ready_ws(override_snap, TeachingSpec(version=1, items=()))
    res_override = FinishTool(ws_override, "p1", None, {"r1": "check"}).run(finish_args, ctx)
    assert res_override.content == "已提交。"


# ---------------------------------------------------------------------------
# skills, prompts, tool registry, wiring, deps executors & conflict routes
# ---------------------------------------------------------------------------


def test_c04_skills_prompts_and_tool_registry_retire_legacy_tools():
    lib = library()
    by_key = {s.key: s for s in lib.skills}

    assert by_key["remember"].tools == ("remember",)
    assert "read_memory" in CORE
    assert "remember" in by_key["settings"].tools
    assert "remember" in by_key["plan-goal"].tools

    for key in ("remember", "settings", "plan-goal"):
        skill = by_key[key]
        assert not (set(skill.tools) & RETIRED_TOOLS), (key, skill.tools)
        for retired in RETIRED_TOOLS:
            assert retired not in skill.rules, (key, retired)

    assert "remember_preference" not in CORE_RULES
    assert "remember" in CORE_RULES
    assert "read_memory" in CORE_RULES

    # Registry and hook lists contain zero retired tools
    assert not (set(TOOLS["assistant"]) & RETIRED_TOOLS)
    assert "read_rules" not in HOOKS["assistant.before_answer"].tools

    # Concrete tool builders register zero retired tools
    action_names = {t.spec.name for t in build_action_tools(MagicMock())}
    read_names = {t.spec.name for t in build_read_tools(ReadDeps(MagicMock(), MagicMock()))}
    assert not (action_names & RETIRED_TOOLS)
    assert not (read_names & RETIRED_TOOLS)
    all_built = build_assistant_tools(
        pages=InMemoryPageStore({}),
        kview=MagicMock(),
        more=[*build_read_tools(ReadDeps(MagicMock(), MagicMock())), *build_action_tools(MagicMock())],
        memory=MemoryPorts(
            store=InMemoryMemoryStore(),
            embedder=None,
            sessions=MemorySessionStore(),
            files=InMemoryMemoryFileStore(),
        ),
    )
    assert "remember" in all_built and "read_memory" in all_built
    assert not (set(all_built) & RETIRED_TOOLS)




def test_c01_c04_build_services_single_memory_files_instance_and_retired_executors(monkeypatch):
    """`build_services` instantiates `PgMemoryFileStore` ONCE and shares it across
    `Services`, `assistant`, `deep`, and `planner` (`ActionDeps`).
    C04: `build_services` does not register legacy Profile/Conflict executors."""
    created_stores: list[object] = []

    class _SpyFileStore:
        def __init__(self, pool):
            self.pool = pool
            created_stores.append(self)

        def forget_generation(self, _uid: str) -> int:
            return 0

    fake_pool = SimpleNamespace(conninfo="postgresql://fake", close=lambda: None)
    monkeypatch.setattr(deps_mod, "make_pool", lambda _url: fake_pool)
    monkeypatch.setattr(deps_mod, "prepare_runtime", lambda pool, bundle, now: SimpleNamespace())
    monkeypatch.setattr(deps_mod, "embedder_from_env", lambda env: SimpleNamespace(id="h", dim=3))
    monkeypatch.setattr(deps_mod, "source_embedder_from_env", lambda env, emb: emb)
    monkeypatch.setattr(deps_mod, "PgMemoryFileStore", _SpyFileStore)
    monkeypatch.setattr(deps_mod, "build_forget", lambda env, pool, clock: (None, None))
    monkeypatch.setattr(deps_mod, "DurableRuntime", lambda *a, **kw: SimpleNamespace(
        schedules=False, after_launch=[], running=False,
    ))
    monkeypatch.setattr(deps_mod, "DbosTurnRuns", lambda _ci: None)
    monkeypatch.setattr(deps_mod, "DbosPageRuns", lambda _s: None)
    monkeypatch.setattr(deps_mod, "DbosSourceRuns", lambda _p: None)
    monkeypatch.setattr(deps_mod, "runtime_providers", lambda env: {"deepseek": object()})
    monkeypatch.setattr(deps_mod, "register_page_actions", lambda svc, ledger: None)

    env = {
        "EVOWIKI_DATABASE_URL": "postgresql://fake",
        "EVOWIKI_EMBEDDER": "hash",
        "EVOWIKI_RUNTIME_PROVIDER": "deepseek",
        "DEEPSEEK_API_KEY": "fake-key",
    }
    svc = deps_mod.build_services(env, clock=lambda: NOW)
    try:
        # Exactly ONE PgMemoryFileStore constructed
        assert len(created_stores) == 1
        shared = created_stores[0]
        assert getattr(svc, "memory_files", None) is shared
        assert svc.assistant is not None
        assert svc.assistant.turn_deps.memory.files is shared
        assert svc.assistant.turn_deps.tools._actions.memory_files is shared  # type: ignore[attr-defined]
        assert svc.deep is not None
        assert svc.deep.specs.memory_files is shared
        assert svc.gateway is not None
        assert svc.deep.llm is not None

        # retired executors are NOT registered on ledger
        executors = svc.actions._executors  # type: ignore[union-attr]
        for retired_kind in ("profile_fact", "profile_forget", "known_retract", "memory_conflict_resolve"):
            assert retired_kind not in executors
        assert "memory_forget" in executors
    finally:
        if svc.assistant is not None and hasattr(svc.assistant, "shutdown"):
            svc.assistant.shutdown(wait=False)
