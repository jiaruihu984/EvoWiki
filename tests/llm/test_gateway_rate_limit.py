"""Gateway retries before visible output. Each send is audited and one success is recorded."""

import time
from datetime import UTC, datetime, timedelta
from email.utils import format_datetime
from types import SimpleNamespace

import pytest
from pydantic import BaseModel

from evowiki.llm.chat import ChatMessage, ChatRequest, ChatResponse, ChatTurn
from evowiki.llm.deadline import RequestCancelled, cancel_scope, cancellable_sleep
from evowiki.llm.gateway import RATE_LIMIT_RETRIES, RATE_LIMIT_WAIT_MAX_S, Gateway
from evowiki.llm.log import AttemptLog, CallLog
from evowiki.llm.models import GatewayConfig, LLMRequest, ModelRef, ProviderResponse
from evowiki.llm.providers.base import ProviderBusyError, ProviderTransientError, _sdk_call
from evowiki.llm.providers.deepseek import DeepSeekProvider
from tests.llm.test_providers_transient import _http_error, _Recorder

REF = ModelRef(provider="p", model="m")
CFG = GatewayConfig(generator=REF, verifier=REF, allow_single_provider=True)
CHAT = ChatRequest(purpose="assistant.turn", prompt_version="v", subject="s", system="SYS",
                   messages=(ChatMessage(role="user", text="问"),))
ASK = LLMRequest(purpose="goals.path", prompt_version="v", subject="s", system="SYS", prompt="问")


class Out(BaseModel):
    a: int


def limited(retry_after=None) -> ProviderBusyError:
    e = ProviderBusyError("请切换模型重试: HTTP 429", provider="p")
    e.rate_limited, e.retry_after = True, retry_after
    return e


class Fake:
    streams = True

    def __init__(self, *script):
        self.script, self.sends = list(script), 0

    def _next(self, stream=None):
        self.sends += 1
        item = self.script.pop(0)
        if isinstance(item, tuple):          # text shown, then this failure
            stream.text(item[0])
            item = item[1]
        if isinstance(item, Exception):
            raise item
        return item

    def chat(self, model, request, stream=None):
        return ChatResponse(turn=self._next(stream), model_version="v", cost=0.001)

    def complete(self, model, request, json_schema):
        return ProviderResponse(raw_output=self._next(), model_version="v", cost=0.001)


def gateway(tmp_path, fake, *, record_max_attempts=1):
    waits, calls, attempts = [], CallLog(tmp_path / "c.jsonl"), AttemptLog(tmp_path / "a.jsonl")
    g = Gateway(CFG, calls, mode="record", providers={"p": fake}, attempts=attempts,
                record_max_attempts=record_max_attempts, sleep=waits.append)
    return g, waits, calls, attempts


def test_a_429_then_success_is_one_turn_and_one_call(tmp_path):
    fake = Fake(limited(), limited(), ChatTurn(text="答"))
    g, waits, calls, attempts = gateway(tmp_path, fake)
    turn, call = g.converse("generator", CHAT)
    assert turn.text == "答" and fake.sends == 3
    assert [c.id for c in calls.calls()] == [call.id]
    assert len(waits) == 2 and 0.75 <= waits[0] <= 1 and 1.5 <= waits[1] <= 2
    assert [a.status for a in attempts.attempts()] == ["provider_error", "provider_error", "accepted"]


def test_the_structured_call_takes_the_same_path(tmp_path):
    fake = Fake(limited(), '{"a": 1}')
    g, waits, calls, _ = gateway(tmp_path, fake)
    assert g.call("generator", ASK, Out)[0].a == 1
    assert fake.sends == 2 and len(waits) == 1 and len(calls.calls()) == 1


def test_transient_failure_then_success_is_one_result_and_two_audited_sends(tmp_path):
    fake = Fake(ProviderTransientError("HTTP 529", model_version="v", cost=0.01), ChatTurn(text="答"))
    g, waits, calls, attempts = gateway(tmp_path, fake)
    turn, call = g.converse("generator", CHAT)
    assert turn.text == "答" and [c.id for c in calls.calls()] == [call.id]
    assert fake.sends == 2 and len(waits) == 1 and 0.75 <= waits[0] <= 1
    failed, accepted = attempts.attempts()
    assert (failed.status, failed.model_version, failed.cost) == ("provider_error", "v", 0.01)
    assert accepted.status == "accepted" and failed.input_hash == accepted.input_hash == call.input_hash


def test_record_mode_stops_after_three_transient_failures(tmp_path):
    fake = Fake(*(ProviderTransientError("down") for _ in range(3)), '{"a": 1}')
    g, waits, calls, attempts = gateway(tmp_path, fake, record_max_attempts=3)
    with pytest.raises(ProviderTransientError):
        g.call("generator", ASK, Out)
    assert fake.sends == 3 and calls.calls() == []
    assert [a.status for a in attempts.attempts()] == ["provider_error"] * 3
    assert len(waits) == 2 and 0.75 <= waits[0] <= 1 and 1.5 <= waits[1] <= 2


def test_phase_timeout_retries_only_while_backoff_fits_the_total_deadline(tmp_path, monkeypatch):
    client = _Recorder(_http_error("openai", "timeout"))
    provider = DeepSeekProvider(client=client, env={}, timeout_for=lambda _: 2.5)
    g, waits, _, attempts = gateway(tmp_path, provider)
    monkeypatch.setattr("evowiki.llm.gateway.time",
                        SimpleNamespace(monotonic=lambda: sum(waits), perf_counter=time.perf_counter))
    monkeypatch.setattr("evowiki.llm.gateway.random.random", lambda: 0.0)
    with pytest.raises(ProviderTransientError):
        g.converse("generator", CHAT)
    assert waits == [1.0]  # 1.5 s remain, too short for the second backoff
    assert [call["timeout"] for call in client.calls] == [2.5, 1.5]
    assert [a.status for a in attempts.attempts()] == ["provider_error"] * 2


def test_retry_after_is_honoured(tmp_path):
    fake = Fake(limited(7.0), ChatTurn(text="答"))
    g, waits, _, _ = gateway(tmp_path, fake)
    g.converse("generator", CHAT)
    assert waits == [7.0]


def test_a_retry_after_too_long_to_sit_through_fails_at_once(tmp_path):
    fake = Fake(limited(RATE_LIMIT_WAIT_MAX_S + 1), ChatTurn(text="答"))
    g, waits, calls, _ = gateway(tmp_path, fake)
    with pytest.raises(ProviderBusyError):
        g.converse("generator", CHAT)
    assert fake.sends == 1 and waits == [] and calls.calls() == []


def test_a_lasting_429_fails_after_the_limit(tmp_path):
    fake = Fake(*[limited() for _ in range(RATE_LIMIT_RETRIES + 5)])
    g, waits, calls, attempts = gateway(tmp_path, fake)
    with pytest.raises(ProviderBusyError):
        g.converse("generator", CHAT)
    assert fake.sends == RATE_LIMIT_RETRIES + 1 and len(waits) == RATE_LIMIT_RETRIES
    assert calls.calls() == [] and len(attempts.attempts()) == RATE_LIMIT_RETRIES + 1


def test_nothing_is_resent_after_text_was_shown(tmp_path):
    fake = Fake(("先说", limited()), ChatTurn(text="答"))
    g, waits, _, _ = gateway(tmp_path, fake)
    with pytest.raises(ProviderBusyError):
        g.converse("generator", CHAT, stream=SimpleNamespace(text=lambda _chunk: None))
    assert fake.sends == 1 and waits == []


def test_a_queued_request_is_busy_but_not_retried(tmp_path):
    """It has already waited out its whole timeout (providers: NoProgress)."""
    fake = Fake(ProviderBusyError("queued", provider="p"), ChatTurn(text="答"))
    g, waits, _, _ = gateway(tmp_path, fake)
    with pytest.raises(ProviderBusyError):
        g.converse("generator", CHAT)
    assert fake.sends == 1 and waits == []


def test_a_stopped_run_ends_the_wait():
    with cancel_scope(lambda: True), pytest.raises(RequestCancelled):
        cancellable_sleep(30)


def sdk_rate_limit(header):
    class TooMany(Exception):
        status_code = 429
        response = SimpleNamespace(headers={"retry-after": header})

    def send(**_):
        raise TooMany("x")
    with pytest.raises(ProviderBusyError) as e:
        _sdk_call("p", SimpleNamespace(purpose="t", subject="s"), send)
    return e.value


def test_the_provider_reads_retry_after():
    error = sdk_rate_limit("4")
    assert error.rate_limited and error.retry_after == 4.0


@pytest.mark.parametrize("delay", [-5, 7, 30, 31])
def test_http_date_retry_after_controls_the_gateway_wait(tmp_path, monkeypatch, delay):
    now = datetime(2026, 11, 27, tzinfo=UTC)
    monkeypatch.setattr("evowiki.llm.providers.base.time.time", now.timestamp)
    date = format_datetime(now + timedelta(seconds=delay), usegmt=True)
    fake = Fake(sdk_rate_limit(date), ChatTurn(text="答"))
    g, waits, _, _ = gateway(tmp_path, fake)
    if delay > RATE_LIMIT_WAIT_MAX_S:
        with pytest.raises(ProviderBusyError):
            g.converse("generator", CHAT)
        assert waits == [] and fake.sends == 1
    else:
        turn, _ = g.converse("generator", CHAT)
        assert waits == [max(0, delay)] and fake.sends == 2 and turn.text == "答"
