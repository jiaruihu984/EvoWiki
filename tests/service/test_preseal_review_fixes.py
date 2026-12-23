"""Regression tests for defects caught during the independent pre-seal code review."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

from evowiki.contracts.h1_rules import RuleItem
from evowiki.contracts.harness_pack import HarnessPack
from evowiki.deep.llm import DeepLLM
from evowiki.harness.diff import KeyOp, PackDiff
from evowiki.harness.leak import CaseWords, added_only, leaks
from evowiki.harness.replay_assistant import TracedTurn, replay_account
from evowiki.llm.chat import ChatMessage, ChatRequest
from evowiki.llm.gateway import Gateway
from evowiki.llm.models import GatewayConfig, ModelRef
from evowiki.llm.prices import load_prices
from evowiki.llm.usage import Account, NullMeter
from evowiki.llm.usage_control import UsageControl
from evowiki.memory.autodream import AutoDreamState, run_autodream
from evowiki.memory.files_store import InMemoryMemoryFileStore
from evowiki.wikiapp.refine_service import pinned_writer
from tests.runtime.llm_helpers import MemoryCallLog

T0 = datetime(2026, 12, 21, 12, 0, tzinfo=UTC)


def test_review_defect_01_pinned_writer_works_without_removed_fallback_field():
    ref = ModelRef(provider="deepseek", model="deepseek-v4-pro")
    cfg = GatewayConfig(generator=ref, verifier=ref, allow_single_provider=True)
    llm = DeepLLM(
        config=cfg,
        providers={"deepseek": object()},
        log=MemoryCallLog(),
        prices=load_prices(),
        meter=NullMeter(),
    )
    pinned = pinned_writer(llm, "u1", ref)
    assert pinned.config == cfg


def test_review_defect_03_h1_leak_check_ignores_rule_evidence_ids_and_user_rules():
    user_rule = RuleItem(
        rule_id="u_r1",
        scope="H1.assistant.guidance",
        text="总是先讲直觉再写公式",
        source="user",
        evidence_ids=("sig_abc12345",),
    ).model_dump(mode="json")
    rsi_rule = RuleItem(
        rule_id="rsi_r1",
        scope="H1.assistant.guidance",
        text="每个抽象定义后补一个具体数值例子",
        source="rsi",
        evidence_ids=("sig_99887766", "pg_11223344"),
    ).model_dump(mode="json")
    before = {"H1.assistant.guidance": [user_rule]}
    diff = PackDiff(ops=(KeyOp("H1.assistant.guidance", [user_rule, rsi_rule]),))
    # evidence_ids inside RuleItem metadata must NOT trigger false-positive _RECORD_ID leaks
    assert leaks(diff, before, {}, CaseWords()) == ()
    added = added_only(diff, before, {})
    assert len(added.ops) == 1
    assert "具体数值例子" in str(added.ops[0].value)
    assert "总是先讲直觉" not in str(added.ops[0].value)
    assert "sig_99887766" not in str(added.ops[0].value)


def test_review_defect_05_h1_selective_rollback_preserves_later_user_rule():
    from evowiki.harness.change_source import _pack_refusal

    u1 = RuleItem(rule_id="u1", scope="H1.assistant", text="用户规则一", source="user").model_dump(mode="json")
    r1 = RuleItem(rule_id="r1", scope="H1.assistant", text="系统规则一", source="rsi").model_dump(mode="json")
    u2 = RuleItem(rule_id="u2", scope="H1.assistant", text="用户后来加的规则", source="user").model_dump(mode="json")
    diff = PackDiff(ops=(KeyOp("H1.assistant", [u1, r1]),))
    pack = HarnessPack(2, {"H1.assistant": [u1, r1, u2]})
    # User adding u2 after RSI change r1 must NOT block selective rollback of r1
    assert _pack_refusal(pack, diff) is None


def test_review_defect_08_replay_account_allows_assistant_model_different_from_rsi():
    asst_ref = ModelRef(provider="deepseek", model="deepseek-v4-pro")
    rsi_ref = ModelRef(provider="anthropic", model="claude-sonnet-5-5")
    asst_cfg = GatewayConfig(generator=asst_ref, verifier=asst_ref, allow_single_provider=True)
    rsi_cfg = GatewayConfig(generator=rsi_ref, verifier=rsi_ref, allow_single_provider=True)
    usage = UsageControl(
        NullMeter(),
        load_prices(),
        area_defaults={"assistant": asst_cfg, "rsi": rsi_cfg},
    )
    gw = Gateway(
        asst_cfg,
        MemoryCallLog(),
        mode="record",
        providers={"deepseek": object(), "anthropic": object()},
        usage=usage,
    )
    traced = TracedTurn(
        run_id="run1",
        user_id="u1",
        pack_version=1,
        request=ChatRequest(
            purpose="assistant.turn",
            prompt_version="v1",
            subject="s1",
            system="sys",
            messages=(ChatMessage(role="user", text="hi"),),
        ),
        tool_lists=(),
        cassette=(),
        models=(asst_ref,),
        page_id=None,
        recorded_at=T0,
        sources=frozenset(),
    )
    acct = replay_account(gw, traced)
    assert acct == Account(user_id="u1", group="rsi")


def test_review_defect_09_autodream_rechecks_gate_after_claim_and_releases_lock():
    store = InMemoryMemoryFileStore()

    class _RaceStore(InMemoryMemoryFileStore):
        def __init__(self) -> None:
            super().__init__()
            self._claimed = False
            self.finished_statuses: list[str] = []

        def get_autodream_state(self, user_id: str) -> AutoDreamState:
            if not self._claimed:
                # Before claim: looks overdue & eligible
                return AutoDreamState(user_id=user_id, watermark_seq=0, watermark_at=None, last_run_at=None)
            # After claim: simulate another worker just finished right before our claim
            return AutoDreamState(
                user_id=user_id,
                watermark_seq=10,
                watermark_at=T0,
                last_run_at=T0 - timedelta(minutes=5),
            )

        def try_claim_autodream(self, user_id: str, run_id: str, *, now: datetime, stale_after_s: int = 900) -> bool:
            self._claimed = True
            return True

        def finish_autodream(self, user_id: str, run_id: str, *, status: str, now: datetime, **kw) -> None:
            self.finished_statuses.append(status)

    from evowiki.conversation.session import MemorySessionStore, SessionInfo

    race_store = _RaceStore()
    sess_store = MemorySessionStore()
    for i in range(6):
        sid = f"s{i}"
        sess_store.create(SessionInfo(session_id=sid, user_id="u1", page_id=None, note_concept_id=None,
                                      created_at=T0 - timedelta(hours=2)))
        sess_store.append(sid, f"e_{i}_1", "user", {"message_id": f"m{i}", "text": "hello"}, T0 - timedelta(hours=2))
        sess_store.append(sid, f"e_{i}_2", "assistant", {"message_id": f"m{i}", "text": "world"}, T0 - timedelta(hours=1))
    fake_mem = SimpleNamespace(
        hidden=lambda uid: SimpleNamespace(paused=False, unbounded=False, sessions=frozenset(), messages=frozenset()),
        forgotten_words=lambda uid: (),
    )
    outcome = run_autodream(
        user_id="u1",
        files_store=race_store,
        sessions=sess_store,
        memory_store=fake_mem,  # type: ignore[arg-type]
        gateway=SimpleNamespace(),  # type: ignore[arg-type]
        clock=lambda: T0,
    )
    assert outcome.status == "skipped_gate"
    assert race_store.finished_statuses == ["skipped"]
    assert store is not race_store
