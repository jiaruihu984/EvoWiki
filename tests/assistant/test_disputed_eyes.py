"""Regression tests for disputed audit items B4/B5, B8, and A-eyes (docs/audit/31c0d19/README.md).

- B4/B5: Unify frozen turn model ref (`provider` + `model`), capability (`sees`), and window/budget
  calculation across `attachments.py`, `attachments_wire.py`, and `runner.py`, including DBOS
  replay determinism when the user switches models mid-replay.
- B8: Verify actual outbound wire payloads across Anthropic, DeepSeek, OpenAI, Gemini, Kimi, GLM,
  and custom OpenAI-compatible adapters when `ChatRequest.messages` contains adjacent `user`
  messages (from `context.py` handoff / carry-over / recall or truncated retries).
- A-eyes: Verify that production wiring (`eyes=None`) fails closed with `needs_vision` and zero
  external calls, while the inert legacy `eyes` path remains replay-safe and uses its own frozen
  route window when explicitly injected.
"""

from __future__ import annotations

from dataclasses import replace
from types import SimpleNamespace
from typing import Any

import pytest

import evowiki.llm.catalog as llm_catalog
from evowiki.agent import durable
from evowiki.assistant import attachments as att
from evowiki.assistant.attachments import NEEDS_VISION
from evowiki.assistant.carryover import CarryOver
from evowiki.assistant.contracts import MessageIn
from evowiki.assistant.durable import durable_turn_deps
from evowiki.assistant.loop import attachments_wire as aw
from evowiki.assistant.loop import context as loop_ctx
from evowiki.assistant.loop import runner as loop_runner
from evowiki.assistant.loop.context import TurnDeps
from evowiki.assistant.loop.runner import run_turn
from evowiki.behavior.apply import AssistantContext
from evowiki.conversation.session import MemorySessionStore, SessionState, Turn
from evowiki.llm.chat import ChatMessage, ChatRequest, ChatTurn, ImagePart, TextPart
from evowiki.llm.gateway import Gateway
from evowiki.llm.log import CallLog
from evowiki.llm.models import GatewayConfig, ModelRef
from evowiki.llm.providers.anthropic import AnthropicProvider
from evowiki.llm.providers.deepseek import DeepSeekProvider
from evowiki.llm.providers.openai_compatible import OpenAICompatibleProvider
from evowiki.llm.scripted import ScriptedChatProvider
from tests.assistant.attach_fakes import doc, image, png, reader
from tests.assistant.fakes import INFO, T0, Ids, tools
from tests.assistant.test_loop_attachments import NoPageText

PNG = png()


def _make_gateway(tmp_path, ref: ModelRef, script: list[ChatTurn], name: str = "calls.jsonl"):
    outs = iter(script)
    prov = ScriptedChatProvider(ref.provider, lambda _m, _r: next(outs))
    gw = Gateway(
        GatewayConfig(generator=ref, verifier=ref, allow_single_provider=True),
        CallLog(tmp_path / name),
        mode="record",
        providers={ref.provider: prov},
    )
    return gw, prov


# ---------------------------------------------------------------------------
# B4 / B5: Frozen turn model ref, per-model context window & replay durability
# ---------------------------------------------------------------------------


def test_b4_b5_budget_and_limit_honor_per_model_context_window(monkeypatch):
    """Inject distinct per-model windows and verify window/budget/limit all honor `model`."""
    windows = {
        ("gemini", "gemini-2.5-flash"): 1_000_000,
        ("openai", "gpt-5.4"): 400_000,
        ("openai", "gpt-5.2"): 128_000,
        ("deepseek", "deepseek-v4-pro"): 128_000,
    }
    monkeypatch.delenv("EVOWIKI_CONTEXT_WINDOW", raising=False)
    monkeypatch.setenv("EVOWIKI_FULL_TEXT_TOKENS", "500000")
    monkeypatch.setattr(
        llm_catalog,
        "context_window",
        lambda p, m=None, *, default=128_000: windows.get((p, m), default),
    )

    assert att.window("gemini", "gemini-2.5-flash") == 1_000_000
    assert att.window("openai", "gpt-5.4") == 400_000
    assert att.window("openai", "gpt-5.2") == 128_000

    # Per-model budget and limit use the model-specific window rather than the 128k provider default
    assert att.budget("gemini", 10_000, model="gemini-2.5-flash") == 490_000
    assert att.limit("gemini", 10_000, model="gemini-2.5-flash") == 790_000
    assert att.budget("openai", 10_000, model="gpt-5.4") == 190_000
    assert att.limit("openai", 10_000, model="gpt-5.4") == 310_000
    assert att.budget("openai", 10_000, model="gpt-5.2") == 54_000
    assert att.limit("openai", 10_000, model="gpt-5.2") == 92_400

    # Backwards-compatible 2-arg calls (model=None) still resolve to provider default
    assert att.budget("openai", 10_000) == 54_000
    assert att.limit("openai", 10_000) == 92_400


def test_b4_b5_turn_uses_same_frozen_model_window_for_attachments_and_loop_cap(
    tmp_path, monkeypatch,
):
    """Attachment planning and `AgentSpec.max_context_tokens` share ONE frozen `(provider, model)`
    window, so distinct models under the same provider get their own budgets and runner never
    reads a different live model after `_attach`."""
    windows = {
        ("openai", "gpt-5.4"): 400_000,
        ("openai", "gpt-5.2"): 128_000,
        ("openai", "gpt-tiny"): 10_000,
    }
    monkeypatch.delenv("EVOWIKI_CONTEXT_WINDOW", raising=False)
    monkeypatch.setenv("EVOWIKI_FULL_TEXT_TOKENS", "300000")
    monkeypatch.setattr(
        llm_catalog,
        "context_window",
        lambda p, m=None, *, default=128_000: windows.get((p, m), default),
    )

    big_doc = doc("big", ["字" * 80_000])
    captured_caps: list[int | None] = []
    real_run_loop = loop_runner.run_loop

    def spy_run_loop(spec, *args, **kwargs):
        captured_caps.append(spec.max_context_tokens)
        return real_run_loop(spec, *args, **kwargs)

    monkeypatch.setattr(loop_runner, "run_loop", spy_run_loop)

    # 1) gpt-5.4 (400k window -> attachment budget 200k > 80k -> full doc, loop cap 340k).
    # Also simulate a mid-turn model switch to `gpt-tiny` after the first `route_ref` call:
    # `_window_cap()` must reuse the frozen route from `_attach`, NOT re-read `gpt-tiny`.
    gw_big, prov_big = _make_gateway(
        tmp_path, ModelRef(provider="openai", model="gpt-5.4"), [ChatTurn(text="收到")], "big.jsonl",
    )
    route_calls = 0

    def switching_route_ref(role, account=None, purpose=None):
        nonlocal route_calls
        route_calls += 1
        if route_calls == 1:
            return ModelRef(provider="openai", model="gpt-5.4")
        return ModelRef(provider="openai", model="gpt-tiny")

    monkeypatch.setattr(gw_big, "route_ref", switching_route_ref)
    store_big = MemorySessionStore()
    store_big.create(INFO)
    deps_big = TurnDeps(
        gateway=gw_big,
        tools=tools(),
        store=store_big,
        data=NoPageText(),
        new_id=Ids(),
        clock=lambda: T0,
        attachments=reader((big_doc, None)),
        sees_images=lambda _acct: True,
    )
    ev_big = list(run_turn(deps_big, INFO, MessageIn(text="读一下", attachments=("big",))))
    assert ev_big[-1].type == "done"
    assert "整份已给出" in prov_big.chat_calls[0].messages[-1].text
    assert captured_caps[-1] == int(400_000 * 0.85)
    assert route_calls == 1, "runner._window_cap must reuse the frozen route without re-reading live route_ref"

    # 2) gpt-5.2 (128k window -> attachment budget 64k < 80k -> toc, loop cap 108_800).
    gw_small, prov_small = _make_gateway(
        tmp_path, ModelRef(provider="openai", model="gpt-5.2"), [ChatTurn(text="收到")], "small.jsonl",
    )
    store_small = MemorySessionStore()
    store_small.create(INFO)
    deps_small = TurnDeps(
        gateway=gw_small,
        tools=tools(),
        store=store_small,
        data=NoPageText(),
        new_id=Ids(),
        clock=lambda: T0,
        attachments=reader((big_doc, None)),
        sees_images=lambda _acct: True,
    )
    ev_small = list(run_turn(deps_small, INFO, MessageIn(text="读一下", attachments=("big",))))
    assert ev_small[-1].type == "done"
    assert "只给了目录" in prov_small.chat_calls[0].messages[-1].text
    assert captured_caps[-1] == int(128_000 * 0.85)


def test_b4_b5_durable_replay_keeps_frozen_model_route_and_window_across_model_switch(
    tmp_path, monkeypatch,
):
    """During a durable replay after the user switches models (e.g. openai/gpt-5.4 400k vision ->
    deepseek/deepseek-v4-pro 128k text-only), recorded `assistant.route` and `assistant.sees_images`
    steps keep attachment planning, image routing, and `max_context_tokens` 100% deterministic."""
    import hashlib

    monkeypatch.delenv("EVOWIKI_CONTEXT_WINDOW", raising=False)
    monkeypatch.setenv("EVOWIKI_FULL_TEXT_TOKENS", "300000")
    windows = {
        ("openai", "gpt-5.4"): 400_000,
        ("deepseek", "deepseek-v4-pro"): 128_000,
    }
    monkeypatch.setattr(
        llm_catalog,
        "context_window",
        lambda p, m=None, *, default=128_000: windows.get((p, m), default),
    )

    big_doc = doc("big", ["字" * 80_000])
    pic = replace(image("pic"), source=replace(image("pic").source, sha256=hashlib.sha256(PNG).hexdigest()))
    live_state = {
        "ref": ModelRef(provider="openai", model="gpt-5.4"),
        "sees": True,
    }

    # Record-then-replay harness over `durable.step_ran` (mimics DBOS step journal replay).
    journal: list[tuple[str, Any]] = []
    mode = {"replaying": False, "cursor": 0}
    real_step_ran = durable.step_ran

    def replay_step_ran(name: str, fn):
        if not mode["replaying"]:
            val, ran = real_step_ran(name, fn)
            journal.append((name, val))
            return val, ran
        idx = mode["cursor"]
        mode["cursor"] += 1
        rec_name, rec_val = journal[idx]
        assert rec_name == name, f"step mismatch at {idx}: recorded {rec_name!r}, replayed {name!r}"
        return rec_val, False

    monkeypatch.setattr(durable, "step_ran", replay_step_ran)

    captured_caps: list[int | None] = []
    captured_reqs: list[ChatRequest] = []
    real_run_loop = loop_runner.run_loop

    def spy_run_loop(spec, converse, *args, **kwargs):
        captured_caps.append(spec.max_context_tokens)

        def wrapped_converse(req):
            captured_reqs.append(req)
            return converse(req)

        return real_run_loop(spec, wrapped_converse, *args, **kwargs)

    monkeypatch.setattr(loop_runner, "run_loop", spy_run_loop)

    def run_once(subdir: str):
        d = tmp_path / subdir
        d.mkdir()
        gw, _ = _make_gateway(d, ModelRef(provider="openai", model="gpt-5.4"), [ChatTurn(text="答")])
        monkeypatch.setattr(gw, "route_ref", lambda role, acct=None, purpose=None: live_state["ref"])
        store = MemorySessionStore()
        store.create(INFO)
        deps = TurnDeps(
            gateway=gw,
            tools=tools(),
            store=store,
            data=NoPageText(),
            new_id=Ids(),
            clock=lambda: T0,
            attachments=reader((big_doc, None), (pic, PNG)),
            sees_images=lambda _acct: live_state["sees"],
        )
        with durable.virtual_workflow("turn:s1:m1"):
            return list(run_turn(durable_turn_deps(deps), INFO, MessageIn(text="看看", attachments=("big", "pic"))))

    # Run 1 (record) on openai/gpt-5.4 (400k, vision=True)
    ev1 = run_once("run1")
    assert ev1[-1].type == "done"
    route_step = next(val for name, val in journal if name == "assistant.route")
    assert route_step == {"provider": "openai", "model": "gpt-5.4", "window": 400_000}
    assert captured_caps[0] == int(400_000 * 0.85)
    assert "整份已给出" in captured_reqs[0].messages[-1].text
    assert [p.kind for p in captured_reqs[0].messages[-1].parts] == ["doc", "image"]

    # User switches to deepseek/deepseek-v4-pro (128k, vision=False) before replay
    live_state["ref"] = ModelRef(provider="deepseek", model="deepseek-v4-pro")
    live_state["sees"] = False
    mode["replaying"] = True
    mode["cursor"] = 0

    ev2 = run_once("run2")
    assert ev2[-1].type == "done"
    assert captured_caps[1] == captured_caps[0] == int(400_000 * 0.85)
    assert captured_reqs[1].messages == captured_reqs[0].messages
    assert [p.kind for p in captured_reqs[1].messages[-1].parts] == ["doc", "image"]
    assert "整份已给出" in captured_reqs[1].messages[-1].text


def test_b4_b5_pre_fix_string_route_step_replays_cleanly(tmp_path, monkeypatch):
    """A durable step recorded before B4/B5 stored bare `provider: str` under `assistant.route`."""
    monkeypatch.delenv("EVOWIKI_CONTEXT_WINDOW", raising=False)
    gw, _ = _make_gateway(tmp_path, ModelRef(provider="deepseek", model="deepseek-v4-pro"), [])
    monkeypatch.setattr(durable, "step", lambda name, fn: "anthropic" if name == "assistant.route" else fn())

    frozen = aw._freeze_route(gw, None)
    assert frozen == aw._FrozenRoute(provider="anthropic", model=None, window_tokens=200_000)


# ---------------------------------------------------------------------------
# B8: Outbound wire payloads for adjacent `user` messages across ALL providers
# ---------------------------------------------------------------------------


class _CaptureAnthropicClient:
    def __init__(self):
        self.kwargs: dict[str, Any] | None = None
        self.beta = SimpleNamespace(messages=SimpleNamespace(create=self._create))

    def _create(self, **kw):
        self.kwargs = kw
        return SimpleNamespace(
            model=kw["model"],
            stop_reason="end_turn",
            content=[SimpleNamespace(type="text", text="ok")],
            usage=SimpleNamespace(input_tokens=10, output_tokens=5),
        )


class _CaptureOpenAIClient:
    def __init__(self):
        self.kwargs: dict[str, Any] | None = None
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create))

    def _create(self, **kw):
        self.kwargs = kw
        return SimpleNamespace(
            model=kw["model"],
            choices=[
                SimpleNamespace(
                    finish_reason="stop",
                    message=SimpleNamespace(content="ok", tool_calls=None, refusal=None),
                )
            ],
            usage=SimpleNamespace(prompt_tokens=10, completion_tokens=5),
        )


def _send_and_capture(provider_name: str, model: str, req: ChatRequest) -> list[dict[str, Any]]:
    if provider_name == "anthropic":
        client = _CaptureAnthropicClient()
        AnthropicProvider(client=client).chat(model, req)
        assert client.kwargs is not None
        return client.kwargs["messages"]
    if provider_name == "deepseek":
        client = _CaptureOpenAIClient()
        DeepSeekProvider(client=client, env={}, thinking=False, chat_thinking=False).chat(model, req)
        assert client.kwargs is not None
        return client.kwargs["messages"]
    client = _CaptureOpenAIClient()
    OpenAICompatibleProvider(name=provider_name, client=client).chat(model, req)
    assert client.kwargs is not None
    return client.kwargs["messages"]


def _has_adjacent_users(wire_messages: list[dict[str, Any]]) -> bool:
    return any(
        wire_messages[i]["role"] == "user" and wire_messages[i + 1]["role"] == "user"
        for i in range(len(wire_messages) - 1)
    )


def _flatten_content(content: Any) -> str:
    if isinstance(content, str):
        return content
    return "\n".join(b.get("text", "") for b in content if isinstance(b, dict) and b.get("type") == "text")


ALL_PROVIDERS = [
    ("anthropic", "claude-sonnet-5-5"),
    ("deepseek", "deepseek-v4-pro"),
    ("openai", "gpt-5.4"),
    ("gemini", "gemini-2.5-flash"),
    ("kimi", "kimi-k3.1-pro"),
    ("glm", "glm-5.3"),
    ("openai_compatible", "custom-model"),
]


@pytest.mark.parametrize("with_answered_history", [False, True])
@pytest.mark.parametrize("provider_name,model", ALL_PROVIDERS)
def test_b8_context_adjacent_memory_and_user_messages_wire_payloads(
    tmp_path, provider_name, model, with_answered_history,
):
    """Build real `context.py` history with compaction handoff + carry-over + recall + current user
    message (creating consecutive `role='user'` entries in `ChatRequest.messages`) and inspect the
    actual outbound wire payload sent by EVERY provider adapter."""
    gw, _ = _make_gateway(tmp_path, ModelRef(provider="deepseek", model="deepseek-v4-pro"), [])
    store = MemorySessionStore()
    store.create(INFO)
    deps = TurnDeps(
        gateway=gw, tools=tools(), store=store, data=NoPageText(), new_id=Ids(), clock=lambda: T0,
    )
    turns = (
        (Turn(message_id="m1", user_text="上一轮问题", selection=None, answer="上一轮回答"),)
        if with_answered_history
        else ()
    )
    state = SessionState(
        info=INFO,
        messages=(),
        decisions={},
        turns=turns,
        summary="更早对话的压缩交接内容",
        first_kept=0,
    )
    carry = CarryOver(
        page_summary="之前会话的结论",
        forgot=True,
    )
    sizes = AssistantContext(
        context_budget=4000, selection_max=2000, paragraph_max=2000, top_k_pages=5,
    )
    system, history, asked, _ = loop_ctx._context(
        deps, INFO, MessageIn(text="本轮问题"), state, carry, sizes, deps.compaction,
    )
    recall_msg = ChatMessage(role="user", text="跨会话召回的记忆片段", origin="memory")
    current_msg = ChatMessage(role="user", text=asked.text(), parts=asked.quote)
    full_msgs = (*history, recall_msg, current_msg)

    # Confirm context.py + runner.py genuinely produces adjacent role='user' in ChatRequest.messages
    assert any(
        full_msgs[i].role == "user" and full_msgs[i + 1].role == "user"
        for i in range(len(full_msgs) - 1)
    )

    req = ChatRequest(
        purpose="assistant.turn",
        prompt_version="v1",
        subject="s1",
        system=system,
        messages=full_msgs,
        tools=(),
    )
    before_dump = req.model_dump()
    wire = _send_and_capture(provider_name, model, req)

    # 1) No adapter mutates ChatRequest.messages
    assert req.model_dump() == before_dump
    # 2) ZERO adjacent `role == "user"` messages on the wire for ANY provider
    assert not _has_adjacent_users(wire), (provider_name, [m["role"] for m in wire])

    # 3) Expected role alternation and preservation of all memory + user text in order
    expected_roles = (
        ["user", "assistant", "user"] if with_answered_history else ["user"]
    )
    non_system_roles = [m["role"] for m in wire if m["role"] != "system"]
    assert non_system_roles == expected_roles

    joined = "\n".join(_flatten_content(m["content"]) for m in wire if m["role"] == "user")
    assert "更早对话的压缩交接内容" in joined
    assert "之前会话的结论" in joined
    assert "跨会话召回的记忆片段" in joined
    assert "本轮问题" in joined


@pytest.mark.parametrize("provider_name,model", [
    ("anthropic", "claude-sonnet-5-5"),
    ("openai", "gpt-5.4"),
    ("gemini", "gemini-2.5-flash"),
])
def test_b8_multimodal_adjacent_memory_plus_image_user_wire_payloads(provider_name, model):
    """Multiple consecutive `origin='memory'` messages followed by a multimodal `user` message
    carrying an `ImagePart` serialize into ONE `role='user'` message on Anthropic, OpenAI & Gemini."""
    img = ImagePart(media_type="image/png", sha256="a" * 64, data_b64="aGVsbG8=", name="fig.png")
    req = ChatRequest(
        purpose="assistant.turn",
        prompt_version="v1",
        subject="s1",
        system="sys",
        messages=(
            ChatMessage(role="user", text="压缩交接", origin="memory"),
            ChatMessage(role="user", text="跨会话召回", origin="memory"),
            ChatMessage(role="user", text="看这张图", parts=(TextPart(text="附注"), img)),
        ),
        tools=(),
    )
    wire = _send_and_capture(provider_name, model, req)
    assert not _has_adjacent_users(wire)
    user_msgs = [m for m in wire if m["role"] == "user"]
    assert len(user_msgs) == 1
    blocks = user_msgs[0]["content"]
    assert isinstance(blocks, list)
    text = _flatten_content(blocks)
    assert text.index("压缩交接") < text.index("跨会话召回") < text.index("看这张图")
    expected_img_type = "image" if provider_name == "anthropic" else "image_url"
    assert any(b.get("type") == expected_img_type for b in blocks)


@pytest.mark.parametrize("provider_name,model", ALL_PROVIDERS)
def test_b8_non_memory_adjacent_user_messages_provider_contract(provider_name, model):
    """Non-memory adjacent `user` messages (e.g. `agent/loop.py` truncated retry):
    - DeepSeek and all OpenAI-compatible adapters (OpenAI, Gemini, Kimi, GLM, custom) merge them
      via `merge_users` into a single `role='user'` wire message.
    - Anthropic intentionally preserves separate `role='user'` messages (supported by Anthropic
      Messages API and required for `cache_marked_messages(transient_tail=True)`)."""
    req = ChatRequest(
        purpose="assistant.turn",
        prompt_version="v1",
        subject="s1",
        system="sys",
        messages=(
            ChatMessage(role="user", text="first prompt"),
            ChatMessage(role="user", text="shorter please"),
        ),
        tools=(),
    )
    wire = _send_and_capture(provider_name, model, req)
    non_sys = [m for m in wire if m["role"] != "system"]
    if provider_name == "anthropic":
        assert [m["role"] for m in non_sys] == ["user", "user"]
        assert "first prompt" in _flatten_content(non_sys[0]["content"])
        assert "shorter please" in _flatten_content(non_sys[1]["content"])
    else:
        assert [m["role"] for m in non_sys] == ["user"]
        assert non_sys[0]["content"] == "first prompt\n\nshorter please"


# ---------------------------------------------------------------------------
# Legacy `eyes` chain removed; vision role / needs_vision fails closed
# ---------------------------------------------------------------------------


def test_a_eyes_production_none_fails_closed_with_zero_calls(tmp_path):
    """With no vision transcriber configured, a figure image on a text-only
    model fails closed with `needs_vision` and zero provider calls."""
    gw, prov = _make_gateway(
        tmp_path, ModelRef(provider="deepseek", model="deepseek-v4-pro"), [ChatTurn(text="never")],
    )
    store = MemorySessionStore()
    store.create(INFO)
    deps = TurnDeps(
        gateway=gw,
        tools=tools(),
        store=store,
        data=NoPageText(),
        new_id=Ids(),
        clock=lambda: T0,
        attachments=reader((image("fig", figure=True), PNG)),
        sees_images=lambda _acct: False,
        vision_transcriber=None,
    )
    events = list(run_turn(deps, INFO, MessageIn(text="这张图是什么", attachments=("fig",))))
    assert prov.chat_calls == []
    assert events[-1].type == "error"
    assert events[-1].code == "needs_vision"
    assert events[-1].retryable is False
    assert events[-1].detail == NEEDS_VISION


def test_c17_eyes_dead_chain_is_removed_from_turn_deps_prompts_and_wiring():
    """`TurnDeps.eyes`, `EYES_HISTORY_TURNS`, and `build_assistant(..., eyes=...)` are removed."""
    import inspect

    from evowiki.assistant.loop import prompts as loop_prompts
    from evowiki.service.wiring.assistant_wiring import build_assistant

    assert "eyes" not in TurnDeps.__dataclass_fields__
    assert not hasattr(loop_prompts, "EYES_HISTORY_TURNS")
    assert "eyes" not in inspect.signature(build_assistant).parameters
