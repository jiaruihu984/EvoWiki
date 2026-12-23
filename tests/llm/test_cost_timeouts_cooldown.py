"""G2.4 tests: unpriced cache-only calls, unified cap validation, hard-cap unpriced refusal,
layered stream timeouts (fake clock), and provider-scoped TrafficGate cooldown."""

import threading

import pytest

from evowiki.llm.budget import JobMeter, PageBudgetExceeded, output_cap
from evowiki.llm.deadline import (
    DeadlineExceeded,
    NoProgress,
    Progress,
    RequestCancelled,
    call_with_watchdog,
    cancel_scope,
)
from evowiki.llm.gateway import BackgroundDeferred, TrafficGate
from evowiki.llm.prices import PriceTable
from evowiki.llm.usage import Account, NullMeter, Usage
from evowiki.store.usage import MAX_LIMIT_USD, insert_usage, spend_by_group, update_settings
from tests.runtime.helpers import T0, make_user


def test_unpriced_cache_only_call_is_counted_in_unpriced_calls(pool):
    make_user(pool, "u1")
    acct = Account(user_id="u1", group="assistant")
    with pool.connection() as conn:
        # 0 input/output tokens, only cache_read_tokens > 0, cost_usd=None -> must count as unpriced!
        insert_usage(conn, acct, "assistant.turn",
                     Usage(provider="custom", model="unpriced", input_tokens=0, output_tokens=0,
                           cache_read_tokens=4096, cache_write_tokens=0, cost_usd=None),
                     replayed=False, ts=T0)
        insert_usage(conn, acct, "assistant.turn",
                     Usage(provider="custom", model="unpriced", input_tokens=0, output_tokens=0,
                           cache_read_tokens=0, cache_write_tokens=1024, cost_usd=None),
                     replayed=False, ts=T0)
        # Replayed cache-only row still does not count
        insert_usage(conn, acct, "assistant.turn",
                     Usage(provider="custom", model="unpriced", input_tokens=0, output_tokens=0,
                           cache_read_tokens=2048, cache_write_tokens=0, cost_usd=None),
                     replayed=True, ts=T0)
        got = spend_by_group(conn, "u1", T0)["assistant"]
    assert got.calls == 2
    assert got.replayed_calls == 1
    assert got.unpriced_calls == 2
    assert got.cache_read_tokens == 4096
    assert got.cache_write_tokens == 1024


def test_unified_limit_cap_enforced_in_store_usage(pool):
    make_user(pool, "u1")
    with pool.connection() as conn:
        with pytest.raises(ValueError, match="10000"):
            update_settings(conn, "u1", now=T0, daily_limit_usd=MAX_LIMIT_USD + 0.01)
        s = update_settings(conn, "u1", now=T0, daily_limit_usd=MAX_LIMIT_USD)
        assert s.daily_limit_usd == MAX_LIMIT_USD


def test_hard_page_cap_refuses_unpriced_model_fail_closed():
    acct = Account(user_id="u1", group="page")
    empty_prices = PriceTable({})
    # Capped budget + unpriced model -> fails closed with PageBudgetExceeded (never treated as free)
    capped_meter = JobMeter(NullMeter(), 0.50)
    with pytest.raises(PageBudgetExceeded):
        output_cap(capped_meter, acct, empty_prices, "custom", "unpriced-m", "hello")
    # Uncapped budget + unpriced model -> allowed (returns None)
    uncapped_meter = JobMeter(NullMeter(), None)
    assert output_cap(uncapped_meter, acct, empty_prices, "custom", "unpriced-m", "hello") is None


def test_layered_stream_watchdog_separates_first_byte_idle_total_and_cancel():
    now = [0.0]

    # 1. First-byte slower than idle_s (3s > 1s) succeeds when < first_byte_s (5s)
    prog = Progress(clock=lambda: now[0])
    started = threading.Event()
    finish = threading.Event()

    def slow_first_byte():
        started.set()
        finish.wait(timeout=2.0)
        return "ok"

    def driver():
        started.wait(timeout=2.0)
        now[0] = 3.0  # > idle_s (1.0), < first_byte_s (5.0)
        prog.beat()   # first byte arrives at t=3.0
        now[0] = 3.5  # continuous progress within idle_s and total_s (10.0)
        finish.set()

    t = threading.Thread(target=driver)
    t.start()
    try:
        assert call_with_watchdog(slow_first_byte, 1.0, finish.set, prog,
                                  poll=0.005, first_byte_s=5.0, total_s=10.0) == "ok"
    finally:
        t.join(timeout=2.0)

    # 2. First-byte exceeding first_byte_s raises NoProgress(started=False)
    now[0] = 0.0
    prog2 = Progress(clock=lambda: now[0])
    gate2 = threading.Event()
    aborted2 = threading.Event()

    def advance_fb():
        threading.Event().wait(0.01)
        now[0] = 5.1

    t2 = threading.Thread(target=advance_fb)
    t2.start()
    try:
        with pytest.raises(NoProgress) as exc2:
            call_with_watchdog(lambda: gate2.wait(2.0), 1.0,
                               lambda: (aborted2.set(), gate2.set()), prog2,
                               poll=0.005, first_byte_s=5.0, total_s=10.0)
        assert exc2.value.started is False and aborted2.is_set()
    finally:
        gate2.set()
        t2.join(timeout=2.0)

    # 3. Endless trickle hitting total_s raises DeadlineExceeded even though idle beats keep arriving
    now[0] = 0.0
    prog3 = Progress(clock=lambda: now[0])
    gate3 = threading.Event()

    def trickle():
        for step in (2.0, 4.0, 6.0, 8.0, 10.5):
            threading.Event().wait(0.006)
            now[0] = step
            prog3.beat()

    t3 = threading.Thread(target=trickle)
    t3.start()
    try:
        with pytest.raises(DeadlineExceeded):
            call_with_watchdog(lambda: gate3.wait(2.0), 3.0, gate3.set, prog3,
                               poll=0.005, first_byte_s=5.0, total_s=10.0)
    finally:
        gate3.set()
        t3.join(timeout=2.0)

    # 4. Cancellation aborts promptly with RequestCancelled
    now[0] = 0.0
    prog4 = Progress(clock=lambda: now[0])
    gate4 = threading.Event()
    cancelled = threading.Event()
    cancelled.set()
    with cancel_scope(cancelled.is_set), pytest.raises(RequestCancelled):
        call_with_watchdog(lambda: gate4.wait(2.0), 3.0, gate4.set, prog4,
                           poll=0.005, first_byte_s=5.0, total_s=10.0)


def test_traffic_gate_cooldown_is_scoped_per_provider():
    now = [10.0]
    gate = TrafficGate(cooldown=4.0, clock=lambda: now[0])
    gate.cool_down("anthropic")

    # Provider A ("anthropic") is deferred during cooldown
    with pytest.raises(BackgroundDeferred):
        gate.check("anthropic")
    # Provider B ("deepseek") is NOT blocked by Anthropic's 429 cooldown!
    gate.check("deepseek")

    # Once cooldown expires, Anthropic is clear again
    now[0] = 14.5
    gate.check("anthropic")
