"""Wave 2 C15 verification:
(a) S2 `enter_region` expanding a Block in a large wiki does NOT dump all wiki concepts into
    the prompt and runs bounded `run_planner_agent` + post-plan `resolve_new_nodes`.
(b) `plan_path` (`_path_for`) runs via bounded `run_planner_agent` with in-loop `check_path` repair.
(c) `reading_unit` (`plan_goal_blocks(..., use="understand")`) runs via bounded `run_planner_agent`
    with in-loop unit validation + `resolve_new_nodes`.
(d) `page_fit` (`_reused_page`) lazily calls `backfill_page_summary` once for legacy un-carded pages,
    persists the structured 5-field `PageCard`, and consumes it during Listwise coarse screening."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from evowiki.goals.contracts import OutlineSection, PageOutline, SectionRole, SectionText
from evowiki.goals.fold import Page
from evowiki.goals.page_fit import (
    BACKFILL_PURPOSE,
    COARSE_PURPOSE,
    PageCardBackfillOut,
    PageFitCoarseOut,
    _FitOut,
)
from evowiki.goals.regions import GoalMap, MapNode
from evowiki.llm.chat import ChatTurn
from evowiki.llm.gateway import Gateway, GatewayConfig
from evowiki.llm.models import LLMRequest, ModelRef
from evowiki.llm.scripted import ScriptedChatProvider
from evowiki.runtime.llm_calls import CountingGateway
from evowiki.wikiapp.events import (
    GoalMapSaved,
    PageRecord,
    PageSaved,
    WikiEvent,
)
from evowiki.wikiapp.goal.common import _Work
from evowiki.wikiapp.goal.planning import _reused_page
from evowiki.wikiapp.page_version import is_summary_card_valid
from evowiki.wikiapp.repo import Commit, MemoryRepo
from tests.runtime.llm_helpers import MemoryCallLog

TS = datetime(2026, 12, 22, 10, 0, tzinfo=UTC)
TS_ISO = TS.isoformat()


class _IdGen:
    def __init__(self) -> None:
        self._n = 0

    def __call__(self, prefix: str) -> str:
        self._n += 1
        return f"{prefix}-{self._n}"


class _KeywordEmbedder:
    id = "fake-c15"
    model_version = "1"
    dim = 3

    def _vec(self, text: str) -> list[float]:
        low = text.casefold()
        return [
            1.0 if any(k in low for k in ("卷积", "神经网络", "深度学习", "反向传播", "激活函数")) else 0.0,
            1.0 if any(k in low for k in ("数据库", "索引", "sql")) else 0.0,
            0.1,
        ]

    def embed_documents(self, texts):
        return [self._vec(t) for t in texts]

    def embed_query(self, text):
        return self._vec(text)


def _chat_gateway(chat_fn: Any, complete_fn: Any = None) -> CountingGateway:
    prov = ScriptedChatProvider("deepseek", chat=chat_fn, complete=complete_fn)
    ref = ModelRef(provider="deepseek", model="deepseek-chat")
    gw = Gateway(
        GatewayConfig(generator=ref, verifier=ref, allow_single_provider=True),
        MemoryCallLog(),
        mode="record",
        clock=lambda: TS,
        providers={"deepseek": prov},
        record_max_attempts=1,
    )
    return CountingGateway(gw, "u1")


def test_c15_page_fit_lazily_backfills_missing_page_card_once_and_persists():
    """When `_reused_page` screens >= 2 candidates and encounters legacy pages without a valid
    `summary_card`, it lazily calls `backfill_page_summary` once per legacy page, persists the
    5-field `PageCard` to `repo`, feeds it into `coarse_screen_fit`, and makes ZERO backfill calls
    on subsequent screenings."""
    repo = MemoryRepo(["u1"])

    def _legacy_page(pid: str, title: str, goal: str, body: str) -> PageRecord:
        o = PageOutline(
            page_id=pid, goal=goal, concepts=("c11",), targets=("c11",),
            sections=(OutlineSection(id="s1", heading="操作步骤", role=SectionRole.EXPLAIN),),
        )
        page = Page(
            outline=o, states={},
            texts={"s1": SectionText(section_id="s1", cache_key="k", body=body)},
            snapshot={},
        )
        return PageRecord(
            page_id=pid, title=title, goal=goal, concepts=("c11",), targets=("c11",),
            created_at=TS, page=page, summary_card=None,
        )

    pg1 = _legacy_page("pg1", "黑壳虾换水", "黑壳虾 · 换水", "黑壳虾对温差极其敏感，需滴流缓慢补水")
    pg2 = _legacy_page("pg2", "通用水族换水原理", "观赏鱼 · 换水", "换水旨在稀释硝酸盐并保持温度与pH稳定")
    m_o1 = GoalMap(map_id="m-o1", goal="黑壳虾", title="黑壳虾", created_at=TS_ISO,
                   nodes=(MapNode(id="c11", kind="concept", name="换水", page_id="pg1"),))
    m_o2 = GoalMap(map_id="m-o2", goal="观赏鱼", title="观赏鱼", created_at=TS_ISO,
                   nodes=(MapNode(id="c11", kind="concept", name="换水", page_id="pg2"),))
    m_fish = GoalMap(
        map_id="m-fish", goal="孔雀鱼", title="孔雀鱼", created_at=TS_ISO,
        nodes=(MapNode(id="c11", kind="concept", name="换水", scope="孔雀鱼缸日常换水"),),
    )
    repo.commit(
        repo.load("u1"),
        Commit(wiki=[
            WikiEvent(event_id="p1", ts=TS, body=PageSaved(record=pg1, action="created")),
            WikiEvent(event_id="p2", ts=TS, body=PageSaved(record=pg2, action="created")),
            WikiEvent(event_id="m1", ts=TS, body=GoalMapSaved(record=m_o1, action="planned")),
            WikiEvent(event_id="m2", ts=TS, body=GoalMapSaved(record=m_o2, action="planned")),
            WikiEvent(event_id="m3", ts=TS, body=GoalMapSaved(record=m_fish, action="planned")),
        ]),
    )
    assert not is_summary_card_valid(repo.load("u1").state.pages["pg1"])
    assert not is_summary_card_valid(repo.load("u1").state.pages["pg2"])

    purposes: list[str] = []
    coarse_prompts: list[str] = []

    def handle_complete(_model: str, req: LLMRequest) -> str:
        purposes.append(req.purpose)
        if req.purpose == BACKFILL_PURPOSE:
            if "黑壳虾" in req.prompt:
                return PageCardBackfillOut(
                    written_for="黑壳虾",
                    generality="object_bound",
                    bound_object="黑壳虾",
                    core_question="如何给黑壳虾滴流换水防脱壳失败",
                    headings=["操作步骤"],
                ).model_dump_json()
            return PageCardBackfillOut(
                written_for="观赏鱼",
                generality="general",
                bound_object="",
                core_question="水族箱换水的通用原理与步骤",
                headings=["操作步骤"],
            ).model_dump_json()
        if req.purpose == COARSE_PURPOSE:
            coarse_prompts.append(req.prompt)
            return PageFitCoarseOut(best_page_id="pg2", confidence="high", reason="pg2 是通用原理").model_dump_json()
        return _FitOut.model_validate({
            "same_answer": True,
            "definition": {"fits": True}, "scope": {"fits": True},
            "examples": {"fits": True}, "steps": {"fits": True},
            "own_object": {"fits": True}, "remaining": "all",
            "why": "通用换水原理适用",
        }).model_dump_json()

    cgw = _chat_gateway(lambda m, r: ChatTurn(text="unused"), handle_complete)
    snap = repo.load("u1")
    w = _Work(snap, cgw, "u1", now=TS, new_id=_IdGen())
    chosen = _reused_page(w, snap.state.maps["m-fish"], snap.state.maps["m-fish"].node("c11"), repo=repo)
    assert chosen == "pg2"
    # Committing w must succeed without WikiConflict even after lazy backfill committed!
    w.commit(repo)

    # Both legacy pages were lazily backfilled ONCE and persisted with valid summary cards!
    assert purposes.count(BACKFILL_PURPOSE) == 2
    assert len(coarse_prompts) == 1
    assert "绑定对象：黑壳虾" in coarse_prompts[0]
    assert "通用原理" in coarse_prompts[0]
    persisted = repo.load("u1").state
    assert is_summary_card_valid(persisted.pages["pg1"])
    assert is_summary_card_valid(persisted.pages["pg2"])
    assert persisted.pages["pg1"].summary_card.source == "backfill"

    # A second screening on a brand-new goal map MUST NOT call backfill again!
    m_betta = GoalMap(
        map_id="m-betta", goal="斗鱼", title="斗鱼", created_at=TS_ISO,
        nodes=(MapNode(id="c11", kind="concept", name="换水", scope="斗鱼换水"),),
    )
    repo.commit(repo.load("u1"), Commit(wiki=[
        WikiEvent(event_id="m4", ts=TS, body=GoalMapSaved(record=m_betta, action="planned")),
    ]))
    snap2 = repo.load("u1")
    w2 = _Work(snap2, cgw, "u1", now=TS, new_id=_IdGen())
    chosen2 = _reused_page(w2, snap2.state.maps["m-betta"], snap2.state.maps["m-betta"].node("c11"), repo=repo)
    assert chosen2 == "pg2"
    assert purposes.count(BACKFILL_PURPOSE) == 2  # Zero new backfill calls!
