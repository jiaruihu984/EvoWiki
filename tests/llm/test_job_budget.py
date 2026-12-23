"""「每页最多花」: one job budget meters every gateway of the job, each request's max_tokens is
what is left, a request that cannot fit is refused before it is sent, and a reply cut at a cap the
budget lowered is a budget stop. No limit: nothing changes."""
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from pydantic import BaseModel

from evowiki.deep.llm import DeepLLM
from evowiki.llm.budget import JobBudget, JobMeter, PageBudgetExceeded, max_output
from evowiki.llm.chat import ChatMessage, ChatRequest, ChatResponse, ChatTurn
from evowiki.llm.gateway import Gateway, ProviderOutputError
from evowiki.llm.log import CallLog
from evowiki.llm.models import GatewayConfig, LLMRequest, ModelRef, ProviderResponse
from evowiki.llm.prices import Price, PriceTable
from evowiki.llm.usage import Account, NullMeter
from evowiki.llm.usage_control import UsageControl
from evowiki.runtime.llm_calls import CountingGateway

REF = ModelRef(provider="fake", model="m")
CFG = GatewayConfig(generator=REF, verifier=REF, allow_single_provider=True)
PRICES = PriceTable({"fake:m": Price(1.0, 10.0)})       # $1 / $10 per million in / out
ACC = Account(user_id="u1", group="page")
T0 = datetime(2026, 10, 28, tzinfo=UTC)
DEFAULT = 16000                                         # the provider's own max_tokens
IN, OUT = 10, 1000      # tokens a reply reports: input below any estimate, output up to the cap


class Answer(BaseModel):
    value: int


def _req(n: int) -> LLMRequest:
    return LLMRequest(purpose="unit", prompt_version="v1", subject=f"s{n}", system="sys",
                      prompt=f"p{n}")


PLANNED = SimpleNamespace(writable_ids=lambda: ["a", "b", "c"])


def _chat(subject: str = "s", text: str = "hi") -> ChatRequest:
    return ChatRequest(purpose="deep.write", prompt_version="v1", subject=subject, system="S",
                       messages=(ChatMessage(role="user", text=text),))


class CapProvider:
    """Records the max_tokens each attempt sends; a reply uses IN input tokens and up to OUT
    output tokens (never more than the cap). `truncate`: replies cut at max_tokens (status
    truncated) this many times first."""

    def __init__(self, truncate: int = 0):
        self.sent: list[int] = []
        self.truncate = truncate

    def _out(self) -> int:
        limit = max_output(DEFAULT)
        self.sent.append(limit)
        if self.truncate:
            self.truncate -= 1
            raise ProviderOutputError("cut", status="truncated", input_tokens=IN,
                                      output_tokens=min(OUT, limit))
        return min(OUT, limit)

    def complete(self, model, request, json_schema):
        out = self._out()
        return ProviderResponse(raw_output='{"value": 1}', model_version=model,
                                input_tokens=IN, output_tokens=out)

    def chat(self, model, request):
        out = self._out()
        return ChatResponse(turn=ChatTurn(text="ok", input_tokens=IN, output_tokens=out),
                            model_version=model, input_tokens=IN, output_tokens=out)


def _gw(tmp_path, provider, meter, *, attempts=1, name="c.jsonl", prices=PRICES):
    return Gateway(CFG, CallLog(tmp_path / name), mode="record", providers={"fake": provider},
                   record_max_attempts=attempts, clock=lambda: T0,
                   usage=UsageControl(meter, prices))


def test_max_tokens_shrinks_as_the_budget_runs_down_then_stops_before_the_call(tmp_path):
    p = CapProvider()
    meter = JobMeter(NullMeter(), 0.05)
    gw = _gw(tmp_path, p, meter)
    n = 0
    with pytest.raises(PageBudgetExceeded):
        while n < 20:
            gw.call("generator", _req(n), Answer, account=ACC)
            n += 1
    assert n >= 4 and len(p.sent) == n                   # the refused call was never sent
    assert all(t < DEFAULT for t in p.sent)
    assert p.sent == sorted(p.sent, reverse=True) and len(set(p.sent)) == n
    assert meter.spent <= 0.05                           # never past the limit


def test_a_request_whose_input_alone_does_not_fit_is_not_sent(tmp_path):
    p = CapProvider()
    gw = _gw(tmp_path, p, JobMeter(NullMeter(), 0.05),
             prices=PriceTable({"fake:m": Price(100_000.0, 10.0)}))
    with pytest.raises(PageBudgetExceeded):
        gw.call("generator", _req(1), Answer, account=ACC)
    assert p.sent == []


def test_a_reply_cut_at_the_budget_cap_is_a_budget_stop_not_a_retry(tmp_path):
    p = CapProvider(truncate=1)
    meter = JobMeter(NullMeter(), 0.005)                 # cap ~500 tokens, below 16000
    gw = _gw(tmp_path, p, meter, attempts=3)
    with pytest.raises(PageBudgetExceeded) as info:
        gw.call("generator", _req(1), Answer, account=ACC)
    assert isinstance(info.value.__cause__, ProviderOutputError)
    assert len(p.sent) == 1 and 0 < meter.spent <= 0.005    # paid, recorded, not retried


def test_a_reply_cut_at_the_providers_own_cap_is_still_retried(tmp_path):
    p = CapProvider(truncate=1)
    gw = _gw(tmp_path, p, JobMeter(NullMeter(), 100.0), attempts=3)   # cap above 16000
    parsed, _ = gw.call("generator", _req(1), Answer, account=ACC)
    assert parsed.value == 1 and p.sent == [DEFAULT, DEFAULT]


def test_no_limit_changes_nothing(tmp_path):
    p = CapProvider()
    meter = JobMeter(NullMeter(), None)
    gw = _gw(tmp_path, p, meter)
    for n in range(5):
        gw.call("generator", _req(n), Answer, account=ACC)
    gw.converse("generator", _chat(), account=ACC)
    assert p.sent == [DEFAULT] * 6
    assert meter.spent == pytest.approx(6 * (IN * 1.0 + OUT * 10.0) / 1e6)   # still summed


def test_planning_and_writing_share_one_page_budget(tmp_path):
    """The page job's planning gateway (`CountingGateway.budgeted`) and its writer
    (`DeepLLM.gateways(budget=...)`) meter one budget: planning spend lowers the writer's cap, and
    the writer is refused before a call that no longer fits."""
    plan_p, write_p = CapProvider(), CapProvider()
    budget = JobBudget(0.02)
    planning = CountingGateway(_gw(tmp_path, plan_p, NullMeter(), name="plan.jsonl"), "u1")
    llm = DeepLLM(config=CFG, providers={"fake": write_p}, log=CallLog(tmp_path / "w.jsonl"),
                  prices=PRICES, meter=NullMeter(), clock=lambda: T0)
    (writer, *_), meter = llm.gateways(None, "u1", budget=budget)
    with planning.budgeted(budget):
        planning.call("generator", _req(1), Answer)
    planning.call("generator", _req(2), Answer)          # outside the job: not its spend
    planned = budget.spent
    assert planning.calls == 2
    assert planned == pytest.approx((IN + OUT * 10.0) / 1e6) and meter.spent == planned
    writer.converse("generator", _chat("w1"), account=ACC)
    assert write_p.sent[0] < plan_p.sent[0]               # less left for the writer's request
    assert planned < budget.spent <= 0.02
    with pytest.raises(PageBudgetExceeded):
        writer.converse("generator", _chat("w2"), account=ACC)
    assert len(write_p.sent) == 1


def test_a_job_limit_on_an_unmetered_gateway_fails_closed(tmp_path):
    gw = Gateway(CFG, CallLog(tmp_path / "c.jsonl"), mode="record", providers={})
    assert gw.with_budget(JobBudget(None)) is gw
    with pytest.raises(ValueError, match="metered"):
        gw.with_budget(JobBudget(0.1))


def test_parallel_sections_respect_single_page_budget_without_double_spend(tmp_path):
    """three independent sections sharing a $0.05 page cap cannot all receive the
    full remaining ~4957-token allowance and spend $0.12."""
    import threading
    from types import SimpleNamespace

    from evowiki.deep.agent import _parallel_sections
    from evowiki.llm.chat import ToolDef

    class ContendingProvider(CapProvider):
        def __init__(self):
            super().__init__()
            self._cond = threading.Condition()
            self._active = 0
            self.max_active = 0
            self.caps_before_call: list[tuple[int, float]] = []

        def _out(self) -> int:
            with self._cond:
                self._active += 1
                self.max_active = max(self.max_active, self._active)
                self._cond.notify_all()
                # Wait briefly so genuinely parallel callers overlap without deadlocking serialized callers.
                if self.max_active < 2:
                    self._cond.wait(timeout=0.05)
            try:
                limit = max_output(DEFAULT)
                self.sent.append(limit)
                return min(4000, limit)
            finally:
                with self._cond:
                    self._active -= 1

    p = ContendingProvider()
    llm = DeepLLM(config=CFG, providers={"fake": p}, log=CallLog(tmp_path / "calls.jsonl"),
                  prices=PRICES, meter=NullMeter(), clock=lambda: T0)
    gw, meter = llm.gateway(0.05)
    spec = ToolDef(name="write_section", description="example",
                   parameters={"type": "object", "properties": {}})
    req = _chat().model_copy(update={"tools": (spec,)})
    calls = []
    with pytest.raises(PageBudgetExceeded):
        _parallel_sections(PLANNED, gw, ACC, req, [SimpleNamespace(spec=spec)], None,
                           {"a", "b", "c"}, calls, None)
    # First call takes <=4000 out (~$0.04001), second gets shrunk cap (~990 tokens, <=$0.00999),
    # third is refused before calling the provider; total spend stays <= $0.05.
    assert meter.spent <= 0.05
    assert len(p.sent) <= 2
    assert p.sent == sorted(p.sent, reverse=True)
    if len(p.sent) == 2:
        assert p.sent[1] < p.sent[0]


def test_direct_concurrent_calls_on_shared_capped_budget_never_double_spend_or_hold_lock(tmp_path):
    """Direct concurrent threads sharing one capped JobBudget cannot double-spend, and the
    budget's state lock is never held across provider I/O."""
    import threading
    from concurrent.futures import ThreadPoolExecutor

    started = threading.Event()
    release = threading.Event()

    class BlockingFirstProvider(CapProvider):
        def __init__(self):
            super().__init__()
            self._lock = threading.Lock()
            self._n = 0

        def _out(self) -> int:
            with self._lock:
                self._n += 1
                idx = self._n
            if idx == 1:
                started.set()
                assert release.wait(timeout=5.0)
            limit = max_output(DEFAULT)
            self.sent.append(limit)
            return min(4000, limit)

    p = BlockingFirstProvider()
    budget = JobBudget(0.05)
    meter = JobMeter(NullMeter(), budget=budget)
    gw = _gw(tmp_path, p, meter)

    def run_one(i: int):
        try:
            gw.converse("generator", _chat(f"s{i}", f"text-{i}"), account=ACC)
            return "ok"
        except PageBudgetExceeded:
            return "exceeded"

    with ThreadPoolExecutor(max_workers=3) as pool:
        futs = [pool.submit(run_one, i) for i in range(3)]
        assert started.wait(timeout=5.0)
        # While call 1 is blocked in provider I/O, reading budget.remaining() and budget.spent
        # must return immediately (budget._lock is NOT held across network wait).
        assert budget.remaining() == pytest.approx(0.05)
        assert budget.spent == 0.0
        release.set()
        outcomes = [f.result(timeout=5.0) for f in futs]

    assert meter.spent <= 0.05
    assert "exceeded" in outcomes
    assert len(p.sent) <= 2


def test_uncapped_sections_and_cross_page_capped_jobs_stay_parallel(tmp_path):
    """Uncapped parallel sections and independent capped pages must still execute concurrently."""
    import threading
    from concurrent.futures import ThreadPoolExecutor
    from types import SimpleNamespace

    from evowiki.deep.agent import _parallel_sections
    from evowiki.llm.chat import ToolDef

    barrier_uncapped = threading.Barrier(3, timeout=3.0)

    class BarrierProvider(CapProvider):
        def __init__(self, barrier):
            super().__init__()
            self._barrier = barrier

        def _out(self) -> int:
            self._barrier.wait()
            return super()._out()

    # 1) Uncapped same-page sections run in parallel (all 3 reach barrier simultaneously).
    p_uncapped = BarrierProvider(barrier_uncapped)
    llm = DeepLLM(config=CFG, providers={"fake": p_uncapped}, log=CallLog(tmp_path / "u.jsonl"),
                  prices=PRICES, meter=NullMeter(), clock=lambda: T0)
    gw_uncapped, _ = llm.gateway(None)
    spec = ToolDef(name="write_section", description="example",
                   parameters={"type": "object", "properties": {}})
    req = _chat().model_copy(update={"tools": (spec,)})
    calls = []
    _parallel_sections(PLANNED, gw_uncapped, ACC, req, [SimpleNamespace(spec=spec)], None,
                       {"a", "b", "c"}, calls, None)
    assert len(calls) == 3

    # 2) Two different pages with their own capped JobBudgets run in parallel.
    barrier_pages = threading.Barrier(2, timeout=3.0)
    p1 = BarrierProvider(barrier_pages)
    p2 = BarrierProvider(barrier_pages)
    gw1 = _gw(tmp_path, p1, JobMeter(NullMeter(), 0.05), name="p1.jsonl")
    gw2 = _gw(tmp_path, p2, JobMeter(NullMeter(), 0.05), name="p2.jsonl")
    with ThreadPoolExecutor(max_workers=2) as pool:
        f1 = pool.submit(gw1.converse, "generator", _chat("p1", "one"), account=ACC)
        f2 = pool.submit(gw2.converse, "generator", _chat("p2", "two"), account=ACC)
        f1.result(timeout=5.0)
        f2.result(timeout=5.0)
    assert len(p1.sent) == 1 and len(p2.sent) == 1


def test_constrained_budget_unknown_usage_is_explicitly_unknown_never_zero(tmp_path):
    """Unknown usage (unpriced model or omitted token counts) must be explicitly marked unknown,
    never silently treated as $0 free."""
    class UnknownUsageProvider:
        def chat(self, model, request):
            return ChatResponse(turn=ChatTurn(text="ok"), model_version=model,
                                input_tokens=None, output_tokens=None, cost=None)

    meter = JobMeter(NullMeter(), 0.05)
    gw = _gw(tmp_path, UnknownUsageProvider(), meter)
    _, call = gw.converse("generator", _chat("u", "hi"), account=ACC)
    assert call.cost is None
    assert meter.has_unknown_cost is True
    assert meter.total_cost_usd is None


def test_constrained_budget_error_retry_cancel_and_cache_replay(tmp_path):
    """Under a constrained JobBudget: unpaid provider errors do not charge and release the slot;
    retries bill all attempts and shrink the retry's cap; cancelled calls bill reported usage and
    cancel waiters promptly; cached replays cost $0 without re-charging."""
    import threading
    from concurrent.futures import ThreadPoolExecutor

    from evowiki.llm.deadline import RequestCancelled, cancel_scope

    # 1. Unpaid provider error releases slot and does not consume budget
    class FlakyProvider(CapProvider):
        def __init__(self):
            super().__init__()
            self.calls = 0

        def complete(self, model, request, json_schema):
            self.calls += 1
            if self.calls == 1:
                raise RuntimeError("network reset")
            return super().complete(model, request, json_schema)

    flaky = FlakyProvider()
    meter = JobMeter(NullMeter(), 0.05)
    gw = _gw(tmp_path, flaky, meter, name="flaky.jsonl")
    with pytest.raises(RuntimeError, match="network reset"):
        gw.call("generator", _req(1), Answer, account=ACC)
    assert meter.spent == 0.0
    parsed, _ = gw.call("generator", _req(1), Answer, account=ACC)
    assert parsed.value == 1 and 0 < meter.spent <= 0.05
    spent_after_first = meter.spent

    # 2. Cache replay hits log at $0 and does not charge budget again
    parsed2, cached_call = gw.call("generator", _req(1), Answer, account=ACC)
    assert parsed2.value == 1
    assert cached_call.cost == 0.0
    assert meter.spent == pytest.approx(spent_after_first)
    assert flaky.calls == 2

    # 3. Paid retry (parse_error) shrinks second attempt's cap and bills both attempts
    class BadThenGoodProvider(CapProvider):
        def __init__(self):
            super().__init__()
            self.n = 0

        def complete(self, model, request, json_schema):
            self.n += 1
            out = self._out()
            raw = "not-json" if self.n == 1 else '{"value": 7}'
            return ProviderResponse(raw_output=raw, model_version=model, input_tokens=IN, output_tokens=out)

    retry_p = BadThenGoodProvider()
    retry_meter = JobMeter(NullMeter(), 0.05)
    retry_gw = _gw(tmp_path, retry_p, retry_meter, attempts=2, name="retry.jsonl")
    ans, retry_call = retry_gw.call("generator", _req(2), Answer, account=ACC)
    assert ans.value == 7
    assert len(retry_p.sent) == 2 and retry_p.sent[1] < retry_p.sent[0]
    expected_one = (IN * 1.0 + OUT * 10.0) / 1e6
    expected_two = 2 * expected_one
    assert retry_meter.spent == pytest.approx(expected_two)
    assert retry_call.cost == pytest.approx(expected_one)

    # 4. Cancellation: in-flight call bills reported usage; queued waiter cancels promptly without hitting provider
    in_provider = threading.Event()
    release_first = threading.Event()
    waiter_cancel = threading.Event()

    class CancelAwareProvider(CapProvider):
        def __init__(self):
            super().__init__()
            self.seen_subjects: list[str] = []

        def chat(self, model, request):
            self.seen_subjects.append(request.subject)
            if request.subject == "first":
                in_provider.set()
                assert release_first.wait(timeout=5.0)
                raise RequestCancelled("stopped", input_tokens=100, output_tokens=500)
            return super().chat(model, request)

    cp = CancelAwareProvider()
    c_meter = JobMeter(NullMeter(), 0.05)
    c_gw = _gw(tmp_path, cp, c_meter, name="cancel.jsonl")

    def run_waiter():
        with cancel_scope(waiter_cancel.is_set):
            c_gw.converse("generator", _chat("waiter", "w"), account=ACC)

    with ThreadPoolExecutor(max_workers=2) as pool:
        f_first = pool.submit(c_gw.converse, "generator", _chat("first", "f"), account=ACC)
        assert in_provider.wait(timeout=5.0)
        f_waiter = pool.submit(run_waiter)
        waiter_cancel.set()
        with pytest.raises(RequestCancelled):
            f_waiter.result(timeout=5.0)
        release_first.set()
        with pytest.raises(RequestCancelled):
            f_first.result(timeout=5.0)

    assert cp.seen_subjects == ["first"]
    assert c_meter.spent == pytest.approx((100 * 1.0 + 500 * 10.0) / 1e6)


def test_visual_draw_many_serializes_when_budget_constrained_and_parallelizes_when_uncapped(tmp_path):
    """deep/visual.py draw_many respects constrained JobBudget without double-spending,
    and preserves full parallelism when uncapped."""
    import threading
    from types import SimpleNamespace

    from evowiki.deep.contracts import BlockLook, RenderCheck
    from evowiki.deep.visual import Brief, Drawn, VisualStep

    dummy_check = RenderCheck(interactive_id="b0", ok=True)
    dummy_drawn = Drawn(block=None, images=(), check=dummy_check, design="", review="", notes=())

    briefs = [
        Brief(block_id=f"b{i}", section_id=f"s{i}", heading=f"H{i}", body="body",
              invisible="inv", draw="d", touch="t")
        for i in range(3)
    ]

    # 1. Constrained budget -> sequential execution (max_active == 1)
    active = 0
    max_active = 0
    lock = threading.Lock()
    gw_capped = _gw(tmp_path, CapProvider(), JobMeter(NullMeter(), 0.05), name="v_cap.jsonl")
    step_capped = VisualStep(
        gw=gw_capped, account=ACC,
        checker=SimpleNamespace(check_block=lambda *a, **k: dummy_check, look_block=lambda *a, **k: BlockLook()),
        images=None, page_id="pg_1", title="T", goal="G", known="K",
    )

    def fake_draw_capped(b):
        nonlocal active, max_active
        with lock:
            active += 1
            max_active = max(max_active, active)
        try:
            threading.Event().wait(0.02)
            return dummy_drawn
        finally:
            with lock:
                active -= 1

    step_capped.draw = fake_draw_capped  # type: ignore[method-assign]
    out_capped = step_capped.draw_many(briefs, lambda b, d: None)
    assert set(out_capped) == {"s0", "s1", "s2"}
    assert max_active == 1

    # 2. Uncapped budget -> parallel execution (all 3 hit barrier simultaneously)
    barrier = threading.Barrier(3, timeout=3.0)
    gw_free = _gw(tmp_path, CapProvider(), JobMeter(NullMeter(), None), name="v_free.jsonl")
    step_free = VisualStep(
        gw=gw_free, account=ACC,
        checker=SimpleNamespace(check_block=lambda *a, **k: dummy_check, look_block=lambda *a, **k: BlockLook()),
        images=None, page_id="pg_1", title="T", goal="G", known="K",
    )

    def fake_draw_free(b):
        barrier.wait()
        return dummy_drawn

    step_free.draw = fake_draw_free  # type: ignore[method-assign]
    out_free = step_free.draw_many(briefs, lambda b, d: None)
    assert set(out_free) == {"s0", "s1", "s2"}
