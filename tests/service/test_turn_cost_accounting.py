"""assistant turn Done.cost_usd matches ledger across empty-reply retries,
cancellation after reported usage, cache replays, unknown usage, and concurrent turns."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC, timedelta
from threading import Barrier

import pytest

from evowiki.llm.chat import ChatResponse, ChatTurn
from evowiki.llm.deadline import RequestCancelled
from evowiki.store.usage import PgUsageMeter, spend_by_group
from tests.assistant import test_loop as loop
from tests.llm import test_gateway_chat as chat
from tests.runtime.helpers import make_user


def test_empty_reply_retry_turn_done_matches_ledger(tmp_path, pool):
    """Empty reply ($0.006) followed by successful retry ($0.001) -> Done shows $0.007."""
    make_user(pool, "u1")
    meter = PgUsageMeter(pool, clock=lambda: loop.T0, tz=UTC)
    # chat.PRICES: scripted:m is $1/1M in, $2/1M out -> 4000*1 + 1000*2 = $0.006; 500*1 + 250*2 = $0.001
    script = iter([
        ChatTurn(text="", input_tokens=4000, output_tokens=1000),
        ChatTurn(text="answer", input_tokens=500, output_tokens=250),
    ])

    def reply(m, r):
        return next(script)

    gateway, _ = chat.gw(tmp_path, reply, meter=meter, max_attempts=1)
    deps = replace(loop.setup(tmp_path, [])[0], gateway=gateway)
    events = list(loop.run_turn(deps, loop.INFO, loop.MessageIn(text="question")))
    done = events[-1]
    with pool.connection() as conn:
        paid = spend_by_group(conn, "u1", loop.T0 - timedelta(seconds=1))["assistant"]
    assert done.type == "done"
    assert paid.calls == 2
    assert paid.cost_usd == pytest.approx(0.007)
    assert done.cost_usd == pytest.approx(0.007)


def test_cancelled_turn_after_reported_usage_done_matches_ledger(tmp_path, pool):
    """Stop after $0.006 already reported -> Done shows $0.006 (matching ledger)."""
    make_user(pool, "u1")
    meter = PgUsageMeter(pool, clock=lambda: loop.T0, tz=UTC)

    def reply(m, r):
        raise RequestCancelled("stopped", input_tokens=4000, output_tokens=1000)

    gateway, _ = chat.gw(tmp_path, reply, meter=meter, max_attempts=1)
    deps = replace(loop.setup(tmp_path, [])[0], gateway=gateway)
    events = list(loop.run_turn(deps, loop.INFO, loop.MessageIn(text="question")))
    done = events[-1]
    with pool.connection() as conn:
        paid = spend_by_group(conn, "u1", loop.T0 - timedelta(seconds=1))["assistant"]
    assert done.type == "done" and done.stopped is True
    assert paid.calls == 1
    assert paid.cost_usd == pytest.approx(0.006)
    assert done.cost_usd == pytest.approx(0.006)


def test_replayed_call_never_double_counts_ledger_or_turn_cost(tmp_path, pool):
    """A cached replay does not double-bill the ledger and reports $0 for the cached turn."""
    make_user(pool, "u1")
    meter = PgUsageMeter(pool, clock=lambda: loop.T0, tz=UTC)
    calls = 0

    def reply(m, r):
        nonlocal calls
        calls += 1
        return ChatTurn(text="cached answer", input_tokens=500, output_tokens=250)

    gateway, _ = chat.gw(tmp_path, reply, meter=meter, max_attempts=1)
    # Two sessions with identical initial message hit the same user-scoped call-log hash.
    deps1 = replace(loop.setup(tmp_path / "d1", [])[0], gateway=gateway)
    deps2 = replace(loop.setup(tmp_path / "d2", [])[0], gateway=gateway)
    ev1 = list(loop.run_turn(deps1, loop.INFO, loop.MessageIn(text="same question"), message_id="m_same"))
    ev2 = list(loop.run_turn(deps2, loop.INFO, loop.MessageIn(text="same question"), message_id="m_same"))
    with pool.connection() as conn:
        paid = spend_by_group(conn, "u1", loop.T0 - timedelta(seconds=1))["assistant"]
    assert calls == 1
    assert paid.calls == 1 and paid.replayed_calls == 1
    assert paid.cost_usd == pytest.approx(0.001)
    assert ev1[-1].cost_usd == pytest.approx(0.001)
    assert ev2[-1].cost_usd == pytest.approx(0.0)


def test_concurrent_turns_sharing_same_time_window_do_not_cross_contaminate(tmp_path, pool):
    """Two concurrent turns for the same user at the exact same timestamp must each aggregate
    only their own attempts, never mixing by bare time window."""
    make_user(pool, "u1")
    meter = PgUsageMeter(pool, clock=lambda: loop.T0, tz=UTC)
    barrier = Barrier(2, timeout=5.0)
    turn1_steps = iter([
        ChatTurn(text="", input_tokens=4000, output_tokens=1000),      # $0.006
        ChatTurn(text="reply-1", input_tokens=500, output_tokens=250),  # $0.001
    ])

    def reply(m, r):
        text = r.messages[-1].text
        if "question-1" in text:
            step = next(turn1_steps)
            if step.text == "":
                barrier.wait()
            return step
        barrier.wait()
        return ChatTurn(text="reply-2", input_tokens=1000, output_tokens=500)  # $0.002

    gateway, _ = chat.gw(tmp_path, reply, meter=meter, max_attempts=1)
    deps1 = replace(loop.setup(tmp_path / "s1", [])[0], gateway=gateway)
    deps2 = replace(loop.setup(tmp_path / "s2", [])[0], gateway=gateway)

    with ThreadPoolExecutor(max_workers=2) as ex:
        f1 = ex.submit(lambda: list(loop.run_turn(deps1, loop.INFO, loop.MessageIn(text="question-1"), message_id="m1")))
        f2 = ex.submit(lambda: list(loop.run_turn(deps2, loop.INFO, loop.MessageIn(text="question-2"), message_id="m2")))
        ev1 = f1.result(timeout=10.0)
        ev2 = f2.result(timeout=10.0)

    with pool.connection() as conn:
        paid = spend_by_group(conn, "u1", loop.T0 - timedelta(seconds=1))["assistant"]
    assert paid.calls == 3
    assert paid.cost_usd == pytest.approx(0.009)
    assert ev1[-1].cost_usd == pytest.approx(0.007)
    assert ev2[-1].cost_usd == pytest.approx(0.002)


def test_interleaved_single_thread_turns_do_not_cross_contaminate(tmp_path, pool):
    """Interleaving two turn generators on the same thread keeps each turn's cost isolated."""
    make_user(pool, "u1")
    meter = PgUsageMeter(pool, clock=lambda: loop.T0, tz=UTC)

    def reply(m, r):
        if "alpha" in r.messages[-1].text:
            return ChatTurn(text="reply-alpha", input_tokens=2000, output_tokens=500)  # $0.003
        return ChatTurn(text="reply-beta", input_tokens=500, output_tokens=250)        # $0.001

    gateway, _ = chat.gw(tmp_path, reply, meter=meter, max_attempts=1)
    deps1 = replace(loop.setup(tmp_path / "i1", [])[0], gateway=gateway)
    deps2 = replace(loop.setup(tmp_path / "i2", [])[0], gateway=gateway)
    g1 = loop.run_turn(deps1, loop.INFO, loop.MessageIn(text="alpha"), message_id="ma")
    g2 = loop.run_turn(deps2, loop.INFO, loop.MessageIn(text="beta"), message_id="mb")
    ev1, ev2 = [], []
    done1 = done2 = False
    while not (done1 and done2):
        if not done1:
            try:
                ev1.append(next(g1))
            except StopIteration:
                done1 = True
        if not done2:
            try:
                ev2.append(next(g2))
            except StopIteration:
                done2 = True
    assert ev1[-1].type == "done" and ev1[-1].cost_usd == pytest.approx(0.003)
    assert ev2[-1].type == "done" and ev2[-1].cost_usd == pytest.approx(0.001)


def test_unknown_usage_turn_reports_none_never_zero(tmp_path, pool):
    """When provider returns unknown usage (None tokens/cost), Done.cost_usd is None (unknown)."""
    from evowiki.llm.gateway import Gateway
    from evowiki.llm.log import CallLog
    from evowiki.llm.usage_control import UsageControl

    make_user(pool, "u1")
    meter = PgUsageMeter(pool, clock=lambda: loop.T0, tz=UTC)

    class UnknownProvider:
        def chat(self, model, request):
            return ChatResponse(turn=ChatTurn(text="answer"), model_version=model,
                                input_tokens=None, output_tokens=None, cost=None)

    gateway = Gateway(chat.CFG, CallLog(tmp_path / "c.jsonl"), mode="record",
                      providers={"scripted": UnknownProvider()}, clock=lambda: loop.T0,
                      usage=UsageControl(meter=meter, prices=chat.PRICES))
    deps = replace(loop.setup(tmp_path, [])[0], gateway=gateway)
    events = list(loop.run_turn(deps, loop.INFO, loop.MessageIn(text="question")))
    assert events[-1].type == "done"
    assert events[-1].cost_usd is None
