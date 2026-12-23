"""Offline protocol and recovery regressions for T-09."""

import threading
from datetime import timedelta
from types import SimpleNamespace as NS

import pytest

from evowiki.deep.visual import _parse
from evowiki.llm.chat import ChatMessage, ChatTurn, ImagePart, ToolCall
from evowiki.llm.gateway import BackgroundDeferred, TrafficGate
from evowiki.llm.offpeak import off_peak_through
from evowiki.llm.providers.anthropic import AnthropicProvider
from evowiki.llm.providers.base import (
    ProviderBadRequestError,
    ProviderBusyError,
    ProviderRejectedError,
    ProviderTransientError,
    _sdk_call,
    failure_kind,
    request_timeout,
)
from evowiki.llm.providers.deepseek import DeepSeekProvider
from evowiki.llm.providers.openai_compatible import OpenAICompatibleProvider, compatible_messages
from evowiki.llm.providers.openai_family import _DeepSeekStream, deepseek_messages
from evowiki.llm.usage_control import UsageControl
from evowiki.runtime.deadline import DeadlineExceeded, call_with_deadline
from tests.llm.test_gateway_rate_limit import CHAT, Fake, gateway
from tests.llm.test_offpeak import TABLE, SpyMeter, bj
from tests.llm.test_providers_transient import _Recorder


def test_images_after_parallel_tools():
    pic = ImagePart(media_type="image/png", sha256="a" * 64, data_b64="YQ==")
    calls = tuple(ToolCall(id=i, name="pic", args={}) for i in ("a", "b"))
    req = CHAT.model_copy(
        update={
            "messages": (
                ChatMessage(role="assistant", tool_calls=calls),
                ChatMessage(role="tool", tool_call_id="a", text="candidate", parts=(pic,)),
                ChatMessage(role="tool", tool_call_id="b", text="other"),
                ChatMessage(role="user", text="choose", parts=(pic,)),
            )
        }
    )
    wire = compatible_messages(req, reasoning=False)
    assert [m["role"] for m in wire] == ["system", "assistant", "tool", "tool", "user"]
    assert wire[2]["content"] == "candidate"
    blocks = wire[-1]["content"]
    assert "Tool a" in blocks[0]["text"]
    assert blocks[1]["image_url"]["url"] == "data:image/png;base64,YQ=="
    assert blocks[-1]["text"] == "choose"


def test_refused_turn_gets_new_id(tmp_path):
    g, *_ = gateway(tmp_path, Fake(ChatTurn(text="bad"), ChatTurn(text="ok")))
    _, old = g.converse("generator", CHAT)
    g.refuse(old)
    turn, new = g.converse("generator", CHAT)
    assert new.id.startswith(old.id + "_e") and turn.text == "ok"
    assert g.converse("generator", CHAT)[0] == turn


def test_empty_arguments_and_missing_fields():
    calls = [NS(function=NS(name="ping", arguments=value)) for value in ("", None)]
    msg = NS(content=None, tool_calls=calls)
    chunk = NS(model="m", choices=[NS(message=msg, delta=msg, finish_reason="tool_calls")])
    client = _Recorder()
    client.chat.completions.create = lambda **kw: chunk
    turn = OpenAICompatibleProvider(client=client).chat("m", CHAT).turn
    assert [(c.id, c.args) for c in turn.tool_calls] == [("call_0", {}), ("call_1", {})]
    acc = _DeepSeekStream()
    acc.add(chunk, None)
    assert acc.tool_calls() == [("call_0", "ping", "{}"), ("call_1", "ping", "{}")]


@pytest.mark.parametrize(
    "vendor,model",
    [
        ("openai", "o3"),
        ("openai", "gpt-5.2-pro"),
        ("openai", "gpt-4o"),
        ("kimi", "kimi-k3"),
        ("kimi", "kimi-k2.5"),
        ("gemini", "gemini-3"),
    ],
)
def test_parameters(vendor, model):
    req = CHAT.model_copy(update={"params": {"temperature": 0, "reasoning_effort": "none"}})
    kw = OpenAICompatibleProvider(vendor, client=_Recorder())._kwargs(model, req)
    assert kw.get("reasoning_effort") != "none"
    if model == "gpt-4o":
        assert kw["max_completion_tokens"] == 16384 and kw["temperature"] == 0
    else:
        assert "temperature" not in kw


@pytest.mark.parametrize("effort", ["none", "high"])
def test_deepseek_effort_and_footer(effort):
    client = _Recorder()
    req = CHAT.model_copy(
        update={
            "params": {"reasoning_effort": effort},
            "messages": (*CHAT.messages, ChatMessage(role="user", text="footer", transient=True)),
        }
    )
    DeepSeekProvider(client=client, env={}).chat("m", req)
    body = client.calls[0]["extra_body"]
    assert body["thinking"]["type"] == ("disabled" if effort == "none" else "enabled")
    assert body.get("reasoning_effort") == (None if effort == "none" else effort)
    assert compatible_messages(req, reasoning=False) == deepseek_messages(req)
    assert deepseek_messages(req)[1]["content"] == CHAT.messages[0].text + "\n\nfooter"


def test_cache_marker():
    client = _Recorder()
    req = CHAT.model_copy(
        update={
            "messages": (
                ChatMessage(role="user", origin="memory", text="recall", stable_prefix=2),
                ChatMessage(role="user", text="stable tail", stable_prefix=6),
            )
        }
    )
    AnthropicProvider(client=client).chat("m", req)
    blocks = client.calls[0]["messages"][0]["content"]
    assert blocks[0]["text"] == "stable" and "recall" in blocks[1]["text"]
    assert [b["text"] for b in blocks if b.get("cache_control", {}).get("ttl") == "1h"] == [
        "stable"
    ]


def test_clock_rollback():
    start = bj(2026, 10, 19, 8)
    end = start - timedelta(milliseconds=1)
    assert off_peak_through(start, end)
    assert (
        UsageControl(SpyMeter(), TABLE)
        .usage_of("deepseek", "ds", None, 1, 2, started_at=start, ended_at=end)
        .cost_usd
        is not None
    )


def failure(code, reason, delay="invalid"):
    def send():
        exc = RuntimeError(reason)
        exc.status_code = code
        exc.response = NS(headers={"retry-after": delay})
        raise exc

    _sdk_call("p", CHAT, send)


@pytest.mark.parametrize(
    "reason",
    [
        "INSUFFICIENT_QUOTA",
        "GenerateRequestsPerDay",
        "quota_exceeded",
        "billing_hard_limit_reached",
    ],
)
def test_quota(reason):
    with pytest.raises(ProviderRejectedError) as err:
        failure(429, reason)
    assert failure_kind(err.value) == "quota_exhausted"
    assert not err.value.retry_transient and not err.value.rate_limited


@pytest.mark.parametrize("code", [503, 529])
def test_overload(code):
    with pytest.raises(ProviderBusyError) as err:
        failure(code, "busy")
    assert failure_kind(err.value) == "provider_overloaded"


@pytest.mark.parametrize("code", [400, 404, 422])
def test_rejected_request(code):
    with pytest.raises(ProviderBadRequestError, match="gone") as err:
        failure(code, "gone sk-1234567890123456789")
    assert "sk-" not in str(err.value)


def test_proxy():
    for response in ("<!DOCTYPE html>", NS(headers={"Content-Type": "text/html"})):
        with pytest.raises(ProviderTransientError):
            _sdk_call("p", CHAT, lambda response=response: response)
    with pytest.raises(ProviderTransientError):
        failure(408, "timeout")


def test_backoff_and_gate(tmp_path):
    errors = []
    for delay in ("NaN", "inf", "-1", "bad"):
        with pytest.raises(ProviderBusyError) as err:
            failure(429, "busy", delay)
        assert err.value.retry_after is None
        errors.append(err.value)
    g, waits, *_ = gateway(tmp_path, Fake(*errors, ChatTurn(text="ok"), ChatTurn(text="later")))
    now = [0]
    g._traffic = TrafficGate(clock=lambda: now[0])
    bg = CHAT.model_copy(update={"purpose": "sources.glossary"})
    with g._traffic.foreground_active(), pytest.raises(BackgroundDeferred):
        g.converse("generator", bg)
    events = []
    g.converse(
        "generator",
        CHAT.model_copy(update={"purpose": "deep.write"}),
        stream=NS(on_status=events.append, text=lambda s: None),
    )
    assert waits == [2, 5, 15, 30]
    assert events[0] == {"type": "retrying", "attempt": 2}
    with pytest.raises(BackgroundDeferred):
        g.converse("generator", bg)
    now[0] += 5
    assert g.converse("generator", bg)[0].text == "later"


def test_correction(tmp_path):
    client = _Recorder()

    def create(**kw):
        client.calls.append(kw)
        first = len(client.calls) == 1
        return NS(
            model="m",
            choices=[
                NS(
                    message=None if first else NS(content="ok"),
                    finish_reason="MALFORMED_FUNCTION_CALL" if first else "stop",
                )
            ],
        )

    client.chat.completions.create = create
    g, *_ = gateway(tmp_path, OpenAICompatibleProvider(client=client))
    assert g.converse("generator", CHAT)[0].text == "ok"
    assert "JSON" in client.calls[1]["messages"][-1]["content"]
    assert "malformed_function_call" in (tmp_path / "a.jsonl").read_text(encoding="utf8")


def test_visual():
    reply = _parse(
        '<review>不要 <keep/></review><search>preface ```json ["x"] ``` ok</search>'
        '<component>here ```json\n{"id":"x","text":"```js } ] ```"}\n``` end</component>',
        None,
    )
    assert reply.search == ("x",) and reply.component["id"] == "x" and not reply.keep
    assert _parse("<code><keep/></code><keep />", None).keep


def test_slow_status_and_overload(tmp_path, monkeypatch):
    def timer(seconds, callback, args):
        assert seconds == 20
        return NS(start=lambda: callback(*args), cancel=lambda: None)

    monkeypatch.setattr("evowiki.llm.gateway.threading.Timer", timer)
    with pytest.raises(ProviderBusyError) as err:
        failure(503, "busy")
    events = []
    g, waits, *_ = gateway(tmp_path, Fake(err.value, ChatTurn(text="ok")))
    g.converse("generator", CHAT, stream=NS(on_status=events.append, text=lambda s: None))
    assert len(waits) == 1
    assert events == [{"type": "slow_warning", "attempt": 1}, {"type": "retrying", "attempt": 2}]


def test_timeout_defaults(monkeypatch):
    assert request_timeout(env={}) == 60 and request_timeout(True, {}) == 20
    monkeypatch.setenv("EVOWIKI_LLM_TIMEOUT_SEC", "9")
    monkeypatch.setenv("EVOWIKI_LLM_STREAM_IDLE_SEC", "3")
    client = _Recorder()
    OpenAICompatibleProvider(client=client).chat("m", CHAT)
    assert client.calls[0]["timeout"] == 9 and request_timeout(True) == 3


def test_a_call_that_is_not_streamed_gets_its_purposes_own_time(monkeypatch):
    """A page's sections took over 60 s on a slow provider and the whole page was thrown away."""
    from evowiki.runtime.llm import runtime_timeout
    monkeypatch.delenv("EVOWIKI_LLM_TIMEOUT_SEC", raising=False)
    client = _Recorder()
    provider = OpenAICompatibleProvider(client=client, timeout_for=lambda _p: runtime_timeout("deep.write"))
    provider.chat("m", CHAT)
    monkeypatch.setenv("EVOWIKI_LLM_TIMEOUT_SEC", "9")
    provider.chat("m", CHAT)
    assert [c["timeout"] for c in client.calls] == [300, 9]


def test_deadline_does_not_starve():
    release = threading.Event()
    try:
        for _ in range(10):
            with pytest.raises(DeadlineExceeded):
                call_with_deadline(release.wait, 0.001)
        assert call_with_deadline(lambda: 42, 0.5) == 42
    finally:
        release.set()
