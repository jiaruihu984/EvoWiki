"""Wave 2 regression tests for C14 (concurrent section prefix & deterministic order),
C19 (prefab LOOK skip, 5-field PageCard in FinishArgs -> page_fit, stripped finish_schema titles),
C13 (dead READ_STUB/WRITE_STUB removal), and C17 (DeepLLM fast/good tier shell removal)."""

from __future__ import annotations

import hashlib
import json
import threading
import time
from datetime import UTC, datetime
from typing import Any

from evowiki.agent.tools import ToolContext
from evowiki.contracts.harness_pack import EMPTY
from evowiki.deep import llm as deep_llm_mod
from evowiki.deep import tools as deep_tools
from evowiki.deep.agent import _run_round, write_message
from evowiki.deep.contracts import (
    BlockLook,
    PageCard,
    RefinePlan,
    RenderCheck,
)
from evowiki.deep.language import output_rule
from evowiki.deep.llm import DeepLLM, _NonPageRolePicks
from evowiki.deep.tools import (
    FinishTool,
    Workspace,
    WriteSectionTool,
    build_tools,
    check_rules,
    finish_schema,
)
from evowiki.deep.visual import Brief, VisualStep
from evowiki.goals.contracts import OutlineSection, PageOutline, SectionRole, SectionText
from evowiki.goals.fold import Page
from evowiki.goals.page_fit import (
    PageCardCandidate,
    PageFitCoarseOut,
    coarse_screen_fit,
)
from evowiki.llm.chat import ChatRequest, ChatTurn, ToolCall
from evowiki.llm.models import GatewayConfig, LLMCall, ModelRef
from evowiki.llm.prices import load_prices
from evowiki.llm.usage import Account, NullMeter
from evowiki.teach.default_spec import default_spec
from evowiki.wikiapp.events import PageRecord, PageSummaryCard
from evowiki.wikiapp.page_version import page_card_fields, summary_content_version
from evowiki.wikiapp.repo import MemoryRepo
from tests.deep.fakes import PLAN, FakeChecker, component, self_check
from tests.deep.test_writer import outline_input
from tests.runtime.llm_helpers import MemoryCallLog
from tests.wikiapp.script import Script
from tests.wikiapp.test_goal import Ids
from tests.wikiapp.test_page import organized

NOW = datetime(2026, 12, 22, 10, 0, tzinfo=UTC)
CTX = ToolContext(user_id="u1", session_id="s-w2", page_id="p1")


def _prefix_hash(req: ChatRequest, prefix_len: int) -> str:
    payload = {
        "system": req.system,
        "tools": [t.model_dump(mode="json") for t in req.tools],
        "messages": [m.model_dump(mode="json") for m in req.messages[:prefix_len]],
    }
    return hashlib.sha256(json.dumps(payload, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def _collect_keys(node: Any) -> list[str]:
    keys: list[str] = []
    if isinstance(node, dict):
        for k, v in node.items():
            keys.append(k)
            keys.extend(_collect_keys(v))
    elif isinstance(node, list):
        for item in node:
            keys.extend(_collect_keys(item))
    return keys


# ---------------------------------------------------------------------------
# concurrent section writing shared prefix hash & deterministic ordering
# ---------------------------------------------------------------------------


def test_c14_parallel_sections_share_prefix_hash_and_order_notes_and_calls_deterministically():
    """Writing 3 independent sections concurrently:
    (a) all 3 worker requests + main loop Turn 2 share the exact same prefix hash, with
        `_language_message` (transient=True) strictly as the final message on every request;
    (b) `progress` is part of the traced request passed to `trace.model`;
    (c) `notes` in `progress` and worker `calls` are ordered deterministically by planned
        section order (`s1`, `s2`, `s3`) even when worker `s3` finishes first and `s1` finishes last."""
    env = MemoryRepo(["u1"]), Script(), Ids()
    pid = organized(env)
    inp_base = outline_input(env, pid)
    page = Page(
        outline=PageOutline(
            page_id=pid,
            goal=inp_base.goal,
            concepts=inp_base.page.outline.concepts if inp_base.page else ("c1",),
            targets=inp_base.page.outline.targets if inp_base.page else ("c1",),
            sections=(
                OutlineSection(id="s1", heading="第一段", role=SectionRole.EXPLAIN),
                OutlineSection(id="s2", heading="第二段", role=SectionRole.EXPLAIN),
                OutlineSection(id="s3", heading="第三段", role=SectionRole.EXPLAIN),
                OutlineSection(id="s4", heading="收尾", role=SectionRole.RECAP),
            ),
        ),
        states={},
        texts={},
        snapshot={},
    )
    inp = outline_input(env, pid)
    inp = type(inp)(**{**inp.__dict__, "page": page, "mode": "page", "required": ("s1", "s2", "s3", "s4")})
    ws = Workspace(page, page_cells=inp.page_cells, required=("s1", "s2", "s3", "s4"))
    tools = build_tools(
        ws,
        user_id=inp.user_id,
        page_id=inp.page_id,
        title=inp.title,
        kview=inp.kview,
        names=inp.names,
        teaching=inp.teaching,
        checker=FakeChecker(),
        known=inp.known,
    )

    class _SpyTrace:
        def __init__(self) -> None:
            self.model_requests: list[ChatRequest] = []

        def start(self, *a, **kw): ...
        def finish(self, *a, **kw): ...
        def tool(self, *a, **kw): ...

        def model(self, run_id, step, req, turn, call_id, error):
            self.model_requests.append(req)

    # Artificial reversed delays so s3 finishes first, s2 second, s1 last
    delays = {"s1": 0.08, "s2": 0.04, "s3": 0.0}
    lock = threading.Lock()
    worker_reqs: dict[str, ChatRequest] = {}
    main_reqs: list[ChatRequest] = []

    class _ConcurrentGw:
        def as_sent(self, req: ChatRequest, account: Any = None, guidance: Any = None) -> ChatRequest:
            return req

        def converse(self, role: str, req: ChatRequest, *, account: Any = None) -> tuple[ChatTurn, LLMCall]:
            # Identify worker calls by their user prompt (second-to-last message before transient tail)
            probe_text = req.messages[-2].text if len(req.messages) >= 2 else ""
            for sid in ("s1", "s2", "s3"):
                if f"写独立段 {sid}" in probe_text:
                    time.sleep(delays[sid])
                    with lock:
                        worker_reqs[sid] = req
                    turn = ChatTurn(tool_calls=(ToolCall(
                        id=f"w-{sid}",
                        name="write_section",
                        args={
                            "section_id": sid,
                            "heading": f"标题-{sid}",
                            "role": "explain",
                            "depth": "quick",
                            "cue": f"回忆点-{sid}",
                            "answer": f"答案-{sid}",
                            "body": f"正文内容-{sid}",
                        },
                    ),))
                    call = LLMCall(
                        id=f"call-{sid}", input_hash=f"h-{sid}", purpose="deep.write",
                        prompt_version="v", subject=pid, provider="fake", model="m",
                        model_version=None, params={}, raw_output="", parsed_output=None,
                        cost=0.0, latency=0.01, ts=NOW,
                    )
                    return turn, call

            with lock:
                main_reqs.append(req)
                turn_idx = len(main_reqs)

            if turn_idx == 1:
                turn = ChatTurn(tool_calls=(ToolCall(
                    id="plan-1",
                    name="plan_page",
                    args={"plan": {**PLAN, "independent_sections": ["s1", "s2", "s3"]}},
                ),))
            elif turn_idx == 2:
                turn = ChatTurn(tool_calls=(ToolCall(
                    id="sec-4",
                    name="write_section",
                    args={
                        "section_id": "s4",
                        "heading": "收尾",
                        "role": "recap",
                        "depth": "quick",
                        "cue": "回顾要点",
                        "answer": "总结答案",
                        "body": "最后一段总结正文。",
                    },
                ),))
            else:
                turn = ChatTurn(tool_calls=(ToolCall(
                    id="fin-1",
                    name="finish",
                    args={"self_check": self_check()},
                ),))
            call = LLMCall(
                id=f"call-main-{turn_idx}", input_hash=f"h-main-{turn_idx}", purpose="deep.write",
                prompt_version="v", subject=pid, provider="fake", model="m",
                model_version=None, params={}, raw_output="", parsed_output=None,
                cost=0.0, latency=0.01, ts=NOW,
            )
            return turn, call

    calls: list[LLMCall] = []
    trace = _SpyTrace()
    first = write_message(inp, (), ws)
    stop = _run_round(
        inp, _ConcurrentGw(), None, tools, first, "WRITE_SYS", (), 0, calls,
        pack=EMPTY, cancel=None, trace=trace, run_id="run-c14",
        finished=lambda: ws.finished is not None, workspace=ws,
    )
    assert stop == "finished"
    assert set(worker_reqs) == {"s1", "s2", "s3"}
    assert len(main_reqs) >= 2

    # 1. Every worker request AND main loop Turn 2 have `_language_message` (transient=True) ONLY at [-1]
    for label, req in [*worker_reqs.items(), ("main-turn-2", main_reqs[1])]:
        assert req.messages[-1].transient is True, f"{label} tail must be transient"
        assert req.messages[-1].text == output_rule(inp.language)
        assert all(not m.transient for m in req.messages[:-1]), f"{label} has mid-history transient!"

    # 2. Exact identical prefix hash across all 3 workers AND main loop Turn 2!
    # Prefix before worker prompt / progress is messages[:3] = (first, assistant(plan_page), tool(plan_page))
    main_t2 = main_reqs[1]
    expected_prefix_len = len(main_t2.messages) - 2
    expected_hash = _prefix_hash(main_t2, expected_prefix_len)
    for sid in ("s1", "s2", "s3"):
        assert len(worker_reqs[sid].messages) == len(main_t2.messages)
        assert _prefix_hash(worker_reqs[sid], expected_prefix_len) == expected_hash

    # 3. `progress` is in trace.model (Turn 2) and notes inside progress are deterministically s1 -> s2 -> s3
    traced_t2 = trace.model_requests[1]
    progress_text = traced_t2.messages[-2].text
    assert "以下独立段已经写入" in progress_text
    idx_s1 = progress_text.index("已写入草稿：s1")
    idx_s2 = progress_text.index("已写入草稿：s2")
    idx_s3 = progress_text.index("已写入草稿：s3")
    assert idx_s1 < idx_s2 < idx_s3

    # 4. `calls` recorded worker calls in deterministic planned order: main-1, s1, s2, s3, main-2, main-3
    assert [c.id for c in calls[:5]] == [
        "call-main-1", "call-s1", "call-s2", "call-s3", "call-main-2",
    ]


# ---------------------------------------------------------------------------
# green prefab component skips look_interactive; finish_schema titles; 5-field PageCard -> page_fit
# ---------------------------------------------------------------------------


def test_c19_green_prefab_component_skips_look_interactive_while_flagged_check_runs_look():
    """Green deterministic prefab component skips `look_interactive` even when vision IS available;
    a component whose deterministic check flags an issue (e.g. overflow_px > 0) still runs LOOK."""
    comp = component("walk")
    shot_b64 = "aW1n"

    class _CountingChecker:
        def __init__(self, *, overflow_px: int = 0) -> None:
            self.overflow_px = overflow_px
            self.look_interactive_calls = 0

        def check(self, draft: Any) -> RenderCheck:
            return RenderCheck(
                interactive_id=draft.interactive_id,
                ok=True,
                probes_passed=1,
                probes_total=1,
                overflow_px=self.overflow_px,
            )

        def look_interactive(self, draft: Any) -> BlockLook:
            self.look_interactive_calls += 1
            return BlockLook(shots=(("opened", shot_b64),), notes=("ok",))

        def check_block(self, *a, **kw): ...
        def look_block(self, *a, **kw): ...

    class _VisionCapableGw:
        def __init__(self, replies: list[str]) -> None:
            self._replies = list(replies)
            self.requests: list[ChatRequest] = []

        def route_ref(self, role: str, account: Any, purpose: str) -> ModelRef:
            return ModelRef(provider="openai", model="gpt-5.2")

        def converse(self, role: str, req: ChatRequest, *, account: Any = None):
            self.requests.append(req)
            return ChatTurn(text=self._replies.pop(0)), LLMCall(
                id=f"c{len(self.requests)}", input_hash="h", purpose=req.purpose,
                prompt_version="v", subject="p1", provider="openai", model="gpt-5.2",
                model_version=None, params={}, raw_output="", parsed_output=None,
                cost=0.0, latency=0.01, ts=NOW,
            )

    brief = Brief(
        block_id="viz-1", section_id="s1", heading="演示", body="正文",
        invisible="过程", draw="动态图", touch="点按钮", route="component",
    )

    # Case 1: 100% green deterministic check -> skips look_interactive with 0 LOOK calls
    green_checker = _CountingChecker(overflow_px=0)
    gw_green = _VisionCapableGw(['<design>预制组件</design><component>{"id":"walk"}</component>'])
    step_green = VisualStep(
        gw=gw_green, account=Account(user_id="u1", group="page"), checker=green_checker,
        images=None, page_id="p1", title="测试", goal="目标", known="入门",
        components={comp.component_id: comp},
    )
    drawn_green = step_green.draw(brief)
    assert drawn_green.route == "component"
    assert drawn_green.look_status == "skipped_deterministic"
    assert green_checker.look_interactive_calls == 0
    assert len(gw_green.requests) == 1

    # Case 2: deterministic check flags overflow_px > 0 -> still runs LOOK!
    flagged_checker = _CountingChecker(overflow_px=12)
    gw_flagged = _VisionCapableGw([
        '<design>预制组件</design><component>{"id":"walk"}</component>',
        "<keep/>",
    ])
    step_flagged = VisualStep(
        gw=gw_flagged, account=Account(user_id="u1", group="page"), checker=flagged_checker,
        images=None, page_id="p1", title="测试", goal="目标", known="入门",
        components={comp.component_id: comp},
    )
    drawn_flagged = step_flagged.draw(brief)
    assert drawn_flagged.route == "component"
    assert drawn_flagged.look_status == "ran"
    assert flagged_checker.look_interactive_calls == 1
    assert len(gw_flagged.requests) == 2


def test_c19_finish_schema_has_zero_title_keys_and_persists_5_field_page_card_to_page_fit():
    """`finish_schema()` strips all Pydantic `title` metadata keys; `FinishTool` persists the
    5-field `PageCard` on `RefineDraft` + synthesizes `.summary` consumed by `page_fit` Listwise."""
    rules = check_rules(default_spec())
    schema = finish_schema(rules)
    assert "title" not in _collect_keys(schema)
    assert "page_card" in schema["properties"]

    page = Page(
        outline=PageOutline(
            page_id="pg-1", goal="养黑壳虾 · 过滤系统", concepts=("c1",), targets=("c1",),
            sections=(
                OutlineSection(id="s1", heading="为什么需要水妖精", role=SectionRole.EXPLAIN),
                OutlineSection(id="s2", heading="水流与幼虾安全", role=SectionRole.EXPLAIN),
            ),
        ),
        states={},
        texts={},
        snapshot={},
    )
    ws = Workspace(page, page_cells=("c1.term",), required=("s1", "s2"))
    ws.plan = RefinePlan(known="已知", **PLAN)
    write = WriteSectionTool(ws)
    for sid, h in (("s1", "为什么需要水妖精"), ("s2", "水流与幼虾安全")):
        res = write.run({
            "section_id": sid, "heading": h, "role": "explain", "depth": "quick",
            "cue": f"回忆-{sid}", "answer": f"答-{sid}", "body": f"围绕黑壳虾讲解{h}。",
        }, CTX)
        assert res.error is None

    fin = FinishTool(ws, "pg-1", None, rules)
    fin_res = fin.run({
        "self_check": [{"rule": r, "ok": True} for r in rules],
        "page_card": {
            "written_for": "养黑壳虾",
            "generality": "object_bound",
            "bound_object": "黑壳虾",
            "core_question": "如何为黑壳虾缸选择不吸幼虾的过滤系统",
            "headings": ["为什么需要水妖精", "水流与幼虾安全"],
        },
    }, CTX)
    assert fin_res.error is None, fin_res.content
    draft = ws.finished
    assert draft is not None
    assert draft.page_card == PageCard(
        written_for="养黑壳虾",
        generality="object_bound",
        bound_object="黑壳虾",
        core_question="如何为黑壳虾缸选择不吸幼虾的过滤系统",
        headings=("为什么需要水妖精", "水流与幼虾安全"),
    )
    assert draft.summary is not None and "黑壳虾" in draft.summary

    # Persist into PageRecord.summary_card and verify `page_fit` coarse screening consumes all 5 fields
    rec = PageRecord(
        page_id="pg-1",
        title="黑壳虾过滤系统",
        goal="养黑壳虾 · 过滤系统",
        concepts=("c1",),
        targets=("c1",),
        created_at=NOW,
        page=page.model_copy(update={"texts": {
            "s1": SectionText(section_id="s1", cache_key="k1", body="正文1"),
            "s2": SectionText(section_id="s2", cache_key="k2", body="正文2"),
        }}),
    )
    card = PageSummaryCard(
        summary=draft.summary,
        content_version=summary_content_version(rec),
        covered_concepts=("c1",),
        section_count=2,
        generated_at=NOW,
        source="finish",
    )
    rec = rec.model_copy(update={"summary_card": card})
    fields = page_card_fields(rec, written_for="养黑壳虾")
    assert fields["written_for"] == "养黑壳虾"
    assert fields["generality"] == "object_bound"
    assert fields["bound_object"] == "黑壳虾"
    assert fields["core_question"] == "如何为黑壳虾缸选择不吸幼虾的过滤系统"
    assert fields["headings"] == ("为什么需要水妖精", "水流与幼虾安全")

    seen_prompts: list[str] = []

    def fake_llm(role, purpose, prompt, schema_cls, **kw):
        seen_prompts.append(prompt)
        return PageFitCoarseOut(best_page_id=None, confidence="none", reason="绑定对象是黑壳虾，不适合孔雀鱼")

    cand = PageCardCandidate(page_id="pg-1", title=rec.title, **fields)
    out = coarse_screen_fit(
        fake_llm,
        goal="养孔雀鱼",
        point="过滤系统",
        definition="鱼缸过滤",
        scope="孔雀鱼过滤选择",
        candidates=(cand,),
    )
    assert out.best_page_id is None
    assert "对象绑定" in seen_prompts[0]
    assert "绑定对象：黑壳虾" in seen_prompts[0]
    assert "核心问题：如何为黑壳虾缸选择不吸幼虾的过滤系统" in seen_prompts[0]
    assert "为什么需要水妖精 / 水流与幼虾安全" in seen_prompts[0]


# ---------------------------------------------------------------------------
# dead stubs & fast/good tier shell removal
# ---------------------------------------------------------------------------


def test_c13_and_c17_dead_stubs_and_fast_good_tier_shell_removed():
    assert not hasattr(deep_tools, "READ_STUB")
    assert not hasattr(deep_tools, "WRITE_STUB")
    assert not hasattr(_NonPageRolePicks, "chosen_tier")
    assert not hasattr(deep_llm_mod, "Tier")
    assert not hasattr(deep_llm_mod, "DEFAULT_PURPOSE_TIERS")

    ref = ModelRef(provider="deepseek", model="deepseek-chat")
    cfg = GatewayConfig(generator=ref, verifier=ref, allow_single_provider=True)
    deep = DeepLLM(
        config=cfg,
        providers={"deepseek": object()},
        log=MemoryCallLog(),
        prices=load_prices(),
        meter=NullMeter(),
        model_tiers={"deepseek/deepseek-chat": cfg},
        writers={"deepseek/deepseek-chat": cfg},
    )
    assert deep._routable_model_configs() == {"deepseek/deepseek-chat": cfg}
