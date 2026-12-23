"""A structured `call` whose reply is cut at max_tokens or empty is retried only under the
explicit `record_max_attempts` budget with the exact same request, model, and reasoning params
— never with a hidden thinking-off retry. Fakes only: no paid call."""

from types import SimpleNamespace as NS

import pytest
from pydantic import BaseModel

from evowiki.llm.gateway import Gateway
from evowiki.llm.log import AttemptLog, CallLog
from evowiki.llm.models import THINKING_PARAM, GatewayConfig, LLMRequest, ModelRef
from evowiki.llm.providers.base import ProviderEmptyOutputError
from evowiki.llm.providers.deepseek import DeepSeekProvider

REF = ModelRef(provider="gen", model="g-1")
CFG = GatewayConfig(generator=REF, verifier=REF, allow_single_provider=True)


class Answer(BaseModel):
    value: int


def _req(**params) -> LLMRequest:
    return LLMRequest(purpose="unit", prompt_version="unit.v1", subject="x", system="sys",
                      prompt="p", params=params)


class Script:
    """`complete` plays `steps` (an exception is raised, a str returned) and keeps each request."""

    def __init__(self, *steps):
        self.steps, self.requests = list(steps), []

    def complete(self, model, request, json_schema):
        from evowiki.llm.models import ProviderResponse
        self.requests.append(request)
        step = self.steps.pop(0)
        if isinstance(step, BaseException):
            raise step
        return ProviderResponse(raw_output=step)


def _cut(status="truncated"):
    return ProviderEmptyOutputError("cut", raw_output='{"va', status=status)


def _gw(tmp_path, prov, attempts=1):
    return Gateway(CFG, CallLog(tmp_path / "c.jsonl"), mode="record", providers={"gen": prov},
                   attempts=AttemptLog(tmp_path / "a.jsonl"), record_max_attempts=attempts)


@pytest.mark.parametrize("status", ["truncated", "empty_output"])
def test_a_starved_reply_does_not_retry_beyond_max_attempts_or_turn_off_thinking(tmp_path, status):
    # runtime gateways: record_max_attempts=1 fails cleanly on attempt 1 with zero hidden retry
    prov1 = Script(_cut(status), '{"value": 7}')
    g1 = _gw(tmp_path / "one", prov1, attempts=1)
    with pytest.raises(ProviderEmptyOutputError):
        g1.call("generator", _req(), Answer)
    assert len(prov1.requests) == 1
    assert [r.params.get(THINKING_PARAM) for r in prov1.requests] == [None]
    assert [a.status for a in g1._attempts.attempts()] == [status]

    # record_max_attempts=2 retries the exact same request without mutating THINKING_PARAM
    prov2 = Script(_cut(status), '{"value": 7}')
    g2 = _gw(tmp_path / "two", prov2, attempts=2)
    out, call = g2.call("generator", _req(), Answer)
    assert out == Answer(value=7)
    assert [r.params.get(THINKING_PARAM) for r in prov2.requests] == [None, None]
    assert prov2.requests[0] == prov2.requests[1]
    assert call.params == {}
    assert [a.status for a in g2._attempts.attempts()] == [status, "accepted"]
    # the answer is served for the original request from now on
    again, _ = g2.call("generator", _req(), Answer)
    assert again == out and len(prov2.requests) == 2


def test_a_second_starved_reply_fails_closed(tmp_path):
    prov = Script(_cut(), _cut(), '{"value": 7}')
    g = _gw(tmp_path, prov, attempts=2)
    with pytest.raises(ProviderEmptyOutputError):
        g.call("generator", _req(), Answer)
    assert len(prov.requests) == 2 and g._log.calls() == []
    assert [r.params.get(THINKING_PARAM) for r in prov.requests] == [None, None]


def test_a_request_already_without_thinking_respects_record_max_attempts(tmp_path):
    prov1 = Script(_cut(), '{"value": 7}')
    g1 = _gw(tmp_path / "one", prov1, attempts=1)
    with pytest.raises(ProviderEmptyOutputError):
        g1.call("generator", _req(**{THINKING_PARAM: False}), Answer)
    assert len(prov1.requests) == 1

    prov2 = Script(_cut(), '{"value": 7}')
    g2 = _gw(tmp_path / "two", prov2, attempts=2)
    out, call = g2.call("generator", _req(**{THINKING_PARAM: False}), Answer)
    assert out == Answer(value=7) and len(prov2.requests) == 2
    assert [r.params.get(THINKING_PARAM) for r in prov2.requests] == [False, False]
    assert call.params == {THINKING_PARAM: False}


def test_parse_errors_and_starved_share_record_max_attempts_without_lowering(tmp_path):
    prov = Script("not json", _cut(), "still not json")
    g = _gw(tmp_path, prov, attempts=2)
    with pytest.raises(ProviderEmptyOutputError):
        g.call("generator", _req(), Answer)
    assert [r.params.get(THINKING_PARAM) for r in prov.requests] == [None, None]


class _DeepSeekClient:
    """First reply cut at max_tokens, the second answers; keeps every request's kwargs."""

    def __init__(self):
        self.kwargs = []
        self.chat = NS(completions=NS(create=self._create))

    def _create(self, **kw):
        self.kwargs.append(kw)
        cut = len(self.kwargs) == 1
        return NS(model="deepseek-v4-pro", usage=NS(prompt_tokens=1, completion_tokens=1),
                  choices=[NS(message=NS(content='{"va' if cut else '{"value": 1}',
                                         tool_calls=None),
                              finish_reason="length" if cut else "stop")])


def test_deepseek_keeps_original_thinking_config_on_retry(tmp_path):
    client = _DeepSeekClient()
    prov = DeepSeekProvider(client=client, env={}, max_tokens=100)
    ref = ModelRef(provider="deepseek", model="deepseek-v4-pro")
    g = Gateway(GatewayConfig(generator=ref, verifier=ref, allow_single_provider=True),
                CallLog(tmp_path / "c.jsonl"), mode="record", providers={"deepseek": prov},
                record_max_attempts=2)
    out, _ = g.call("generator", _req(), Answer)
    assert out == Answer(value=1)
    first, second = client.kwargs
    assert "extra_body" not in first
    assert first == second
