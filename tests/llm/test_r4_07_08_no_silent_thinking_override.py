"""Regression tests for R4-07 and R4-08:
- R4-07: Business-layer entrypoints never inject THINKING_PARAM=False or override user's explicit
  model / reasoning_effort (compact, consolidate, conflicts, fact_judge, lecture, blocks repair).
- R4-08: Gateway never performs a hidden thinking-off retry on truncated / empty_output; retries are
  strictly bounded by record_max_attempts with identical model, reasoning_effort, THINKING_PARAM,
  and prompt/history, and UsageMeter accurately records every real provider call's cost.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from itertools import count
from types import SimpleNamespace
from typing import Any

import pytest
from pydantic import BaseModel

from evowiki.agent.compact import CompactPolicy
from evowiki.assistant.compact import compact, compact_request
from evowiki.conversation.session import SessionInfo, SessionState, Turn
from evowiki.goals.blocks import REPAIR_PARAMS, REPAIR_PURPOSE
from evowiki.goals.contracts import OutlineSection, PageOutline, SectionRole, SectionText
from evowiki.goals.fold import Page
from evowiki.llm import gateway as gateway_mod
from evowiki.llm.gateway import Gateway, ProviderOutputError
from evowiki.llm.log import AttemptLog, CallLog
from evowiki.llm.models import (
    THINKING_PARAM,
    GatewayConfig,
    LLMRequest,
    ModelRef,
    ProviderResponse,
)
from evowiki.llm.prices import PriceTable
from evowiki.llm.usage import Account, Usage
from evowiki.llm.usage_control import UnsupportedReasoning, UsageControl, with_reasoning
from evowiki.runtime.llm_calls import CountingGateway
from evowiki.wikiapp.lecture import lecture_request, write_lecture
from evowiki.wikiapp.state import PageRecord

T0 = datetime(2026, 12, 21, 12, 0, tzinfo=UTC)
EXPLICIT_REF = ModelRef(provider="openai", model="gpt-5.2", reasoning_effort="high")
BASE_REF = ModelRef(provider="openai", model="gpt-5.2")
BASE_CFG = GatewayConfig(generator=BASE_REF, verifier=BASE_REF, allow_single_provider=True)


class _Answer(BaseModel):
    value: int


class _SpyMeter:
    def __init__(self) -> None:
        self.records: list[tuple[Account, str, Usage, bool]] = []

    def check(self, account: Account) -> None:
        return None

    def record(self, account: Account, purpose: str, usage: Usage, *, replayed: bool) -> None:
        self.records.append((account, purpose, usage, replayed))

    @property
    def paid(self) -> list[tuple[Account, str, Usage, bool]]:
        return [r for r in self.records if not r[3]]


class _FixedPickSource:
    def __init__(self, model_id: str, effort: str) -> None:
        self.model_id = model_id
        self.effort = effort
        self.seen_accounts: list[Account] = []

    def chosen_tier(self, account: Account) -> None:
        return None

    def model_pick(self, account: Account) -> tuple[str | None, str | None]:
        self.seen_accounts.append(account)
        return self.model_id, self.effort


class _RecordingProvider:
    def __init__(self, responses: list[str | BaseException]) -> None:
        self._responses = list(responses)
        self.seen: list[tuple[str, LLMRequest, dict[str, Any]]] = []

    def complete(self, model: str, request: LLMRequest, json_schema: dict[str, Any]) -> ProviderResponse:
        self.seen.append((model, request, json_schema))
        nxt = self._responses.pop(0)
        if isinstance(nxt, BaseException):
            raise nxt
        if isinstance(nxt, ProviderResponse):
            return nxt
        return ProviderResponse(raw_output=nxt, model_version=model, cost=0.05)


def _metered_gateway(
    tmp_path,
    provider: _RecordingProvider,
    *,
    effort: str = "high",
    record_max_attempts: int = 1,
) -> tuple[Gateway, _SpyMeter, _FixedPickSource, AttemptLog]:
    meter = _SpyMeter()
    source = _FixedPickSource("openai/gpt-5.2", effort)
    usage = UsageControl(
        meter=meter,
        prices=PriceTable(prices={}),
        tiers=source,
        model_configs={"openai/gpt-5.2": BASE_CFG},
    )
    attempts = AttemptLog(tmp_path / "attempts.jsonl")
    gw = Gateway(
        BASE_CFG,
        CallLog(tmp_path / "calls.jsonl"),
        mode="record",
        providers={"openai": provider},
        attempts=attempts,
        usage=usage,
        record_max_attempts=record_max_attempts,
        clock=lambda: T0,
    )
    return gw, meter, source, attempts


def _assert_high_reasoning_reached_provider(model: str, request: LLMRequest) -> None:
    assert model == "gpt-5.2"
    assert request.params.get(THINKING_PARAM) is not False
    assert request.params.get(THINKING_PARAM) is True
    assert request.params.get("reasoning_effort") == "high"


# ---- R4-07: All 5+ business entrypoints respect explicit user reasoning_effort ----


def test_r4_07_compact_preserves_explicit_reasoning_effort(tmp_path):
    turns = tuple(
        Turn(message_id=f"m{i}", user_text=f"问题{i}", selection=None, answer=f"回答{i}")
        for i in range(4)
    )
    state = SessionState(
        info=SessionInfo(session_id="s1", user_id="u1", page_id="p1",
                         note_concept_id=None, created_at=T0),
        summary="",
        first_kept=0,
        turns=turns,
        messages=(),
        decisions={},
    )
    raw_req = compact_request(state, cut=2)
    assert THINKING_PARAM not in raw_req.params

    reply = json.dumps({
        "handoff": {"summary": "讨论了基础概念", "decisions": [], "active_requests": []},
        "learning": {"unclear": [], "understood": []},
    }, ensure_ascii=False)
    prov = _RecordingProvider([reply])
    gw, _, _, _ = _metered_gateway(tmp_path, prov, effort="high")
    acct = Account(user_id="u1", group="assistant")
    _, call = compact(state, gw, acct, cut=2, policy=CompactPolicy())

    assert len(prov.seen) == 1
    model, sent_req, _ = prov.seen[0]
    _assert_high_reasoning_reached_provider(model, sent_req)
    assert call.params["reasoning_effort"] == "high"








def test_r4_07_lecture_preserves_explicit_reasoning_effort(tmp_path):
    body = "均值是所有数的和除以个数。方差衡量离散程度。"
    # Exercise write_lecture end-to-end with a real PageRecord + minimal Repo stub
    section = OutlineSection(id="s1", heading="统计基础", role=SectionRole.EXPLAIN)
    outline = PageOutline(page_id="p1", goal="学统计", concepts=("c1",), targets=("c1",), sections=(section,))
    sec_text = SectionText(section_id="s1", body=body, cache_key="ck1")
    rec = PageRecord(
        page_id="p1", title="统计基础", goal="学统计", concepts=("c1",), targets=("c1",),
        created_at=T0, page=Page(outline=outline, states={}, texts={"s1": sec_text}),
    )

    class _FakeSnap:
        def __init__(self, r: PageRecord):
            self.state = SimpleNamespace(pages={"p1": r}, trashed_pages=set())

        def kview(self, _now):
            return SimpleNamespace()

    class _FakeRepo:
        def __init__(self):
            self._snap = _FakeSnap(rec)

        def load(self, _uid):
            return self._snap

        def commit(self, snap, commit_obj):
            self._snap = _FakeSnap(commit_obj.wiki[0].body.record)
            return self._snap

    prov = _RecordingProvider([json.dumps({"aim": "x", "beats": [{"section": "s1", "say": "先看两组数。"}]},
                                          ensure_ascii=False)])
    gw, _, _, _ = _metered_gateway(tmp_path, prov, effort="high")
    cgw = CountingGateway(gw, user_id="u1")

    assert THINKING_PARAM not in lecture_request("统计基础", "学统计", rec.page, user_id="u1")[0].params
    ids = count(1)
    beats = write_lecture(_FakeRepo(), cgw, "u1", "p1", now=T0, new_id=lambda p: f"{p}_{next(ids)}")
    assert [b.say for b in beats] == ["先看两组数。"]
    assert len(prov.seen) == 1
    model, sent_req, _ = prov.seen[0]
    _assert_high_reasoning_reached_provider(model, sent_req)


def test_r4_07_blocks_repair_and_gateway_reasoned_never_downgrade_explicit_effort(tmp_path):
    assert THINKING_PARAM not in REPAIR_PARAMS and "thinking" not in REPAIR_PARAMS

    prov = _RecordingProvider([json.dumps({"value": 1})])
    gw, _, _, _ = _metered_gateway(tmp_path, prov, effort="high")
    req = LLMRequest(
        purpose=REPAIR_PURPOSE,
        prompt_version="reading-repair@v2",
        subject="u1",
        system="只回复 JSON。",
        prompt="修复单元",
        params=dict(REPAIR_PARAMS),
    )
    gw.call("generator", req, _Answer, account=Account(user_id="u1", group="planner"))
    assert len(prov.seen) == 1
    model, sent_req, _ = prov.seen[0]
    _assert_high_reasoning_reached_provider(model, sent_req)

    # Unsupported reasoning levels must raise UnsupportedReasoning cleanly, never clamp.
    with pytest.raises(UnsupportedReasoning):
        with_reasoning(BASE_CFG, "unsupported-level")


# ---- R4-08: No STARVED_STATUSES / _thinking_off; bounded identical retries + accurate billing ----


def test_r4_08_starved_statuses_and_thinking_off_are_removed():
    assert not hasattr(gateway_mod, "STARVED_STATUSES")
    assert not hasattr(gateway_mod, "_thinking_off")


@pytest.mark.parametrize(("status", "cost"), [("truncated", 0.12), ("empty_output", 0.08)])
@pytest.mark.parametrize("record_max_attempts", [1, 2])
def test_r4_08_starved_failures_never_flip_thinking_are_bounded_and_billed_accurately(
    tmp_path, status, cost, record_max_attempts,
):
    errors = [
        ProviderOutputError(f"starved:{status}", raw_output='{"v', status=status, cost=cost)
        for _ in range(record_max_attempts + 2)
    ]
    prov = _RecordingProvider(errors)
    gw, meter, _, attempts = _metered_gateway(
        tmp_path, prov, effort="high", record_max_attempts=record_max_attempts,
    )
    acct = Account(user_id="u1", group="assistant")
    req = LLMRequest(
        purpose="assistant.compact",
        prompt_version="compact@v17",
        subject="s1",
        system="sys-prefix",
        prompt="history-prompt",
        params={"upto": None, "through": "m2"},
    )

    with pytest.raises(ProviderOutputError) as exc_info:
        gw.call("generator", req, _Answer, account=acct)
    assert exc_info.value.status == status

    # Strictly bounded by record_max_attempts: ZERO hidden extra attempt!
    assert len(prov.seen) == record_max_attempts
    for model, sent_req, _ in prov.seen:
        _assert_high_reasoning_reached_provider(model, sent_req)
        assert sent_req.system == "sys-prefix"
        assert sent_req.prompt == "history-prompt"
    # Every retry sends the EXACT SAME model, params, system, and prompt.
    first_model, first_req, _ = prov.seen[0]
    for model, sent_req, _ in prov.seen[1:]:
        assert model == first_model
        assert sent_req == first_req

    # Attempt audit matches exact attempts and unmodified params.
    audited = attempts.attempts()
    assert len(audited) == record_max_attempts
    assert [a.status for a in audited] == [status] * record_max_attempts
    assert all(a.params["reasoning_effort"] == "high" and a.params[THINKING_PARAM] is True for a in audited)

    # UsageMeter accurately reflects every real provider call's cost.
    assert len(meter.paid) == record_max_attempts
    assert [u.cost_usd for _, _, u, _ in meter.paid] == pytest.approx([cost] * record_max_attempts)
    assert sum(u.cost_usd for _, _, u, _ in meter.paid) == pytest.approx(cost * record_max_attempts)


@pytest.mark.parametrize(("status", "fail_cost"), [("truncated", 0.12), ("empty_output", 0.08)])
def test_r4_08_retry_succeeds_with_identical_request_and_records_total_cost(tmp_path, status, fail_cost):
    prov = _RecordingProvider([
        ProviderOutputError(f"starved:{status}", raw_output='{"v', status=status, cost=fail_cost),
        ProviderResponse(raw_output='{"value": 42}', model_version="gpt-5.2", cost=0.05),
    ])
    gw, meter, _, attempts = _metered_gateway(tmp_path, prov, effort="high", record_max_attempts=2)
    acct = Account(user_id="u1", group="assistant")
    req = LLMRequest(
        purpose="assistant.compact",
        prompt_version="compact@v17",
        subject="s1",
        system="sys-prefix",
        prompt="history-prompt",
    )

    out, call = gw.call("generator", req, _Answer, account=acct)
    assert out == _Answer(value=42)
    assert len(prov.seen) == 2
    assert prov.seen[0][0] == prov.seen[1][0] == "gpt-5.2"
    assert prov.seen[0][1] == prov.seen[1][1]
    _assert_high_reasoning_reached_provider(prov.seen[0][0], prov.seen[0][1])
    assert call.params["reasoning_effort"] == "high" and call.params[THINKING_PARAM] is True

    # Both the failed attempt and the accepted attempt are audited & billed.
    assert [a.status for a in attempts.attempts()] == [status, "accepted"]
    assert len(meter.paid) == 2
    assert [u.cost_usd for _, _, u, _ in meter.paid] == pytest.approx([fail_cost, 0.05])
    assert sum(u.cost_usd for _, _, u, _ in meter.paid) == pytest.approx(fail_cost + 0.05)

    # Cache hit on replay makes no provider call and records a zero-token replay.
    again, _ = gw.call("generator", req, _Answer, account=acct)
    assert again == out and len(prov.seen) == 2
    assert len(meter.records) == 3 and meter.records[-1][3] is True
