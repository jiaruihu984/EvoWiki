"""Offline regressions for T-10."""
import json
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from datetime import UTC, datetime
from threading import Barrier
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock

import psycopg
import pytest

from evowiki.actions import ledger
from evowiki.agent.compact import tool_pairs_intact
from evowiki.agent.durable import decode_exc, encode_exc
from evowiki.agent.effects import apply_once, payload_hash
from evowiki.agent.read_page import paragraph_spans
from evowiki.agent.skills import ReadRefTool, load_skill
from evowiki.agent.spec import LoopLimits
from evowiki.agent.text_visuals import has_character_diagram
from evowiki.assistant import compact as cp
from evowiki.conversation.summary import CompactReply
from evowiki.llm.chat import ChatMessage, ImagePart
from evowiki.llm.providers.base import ProviderBadRequestError
from evowiki.llm.usage import Account, BudgetExceededError
from evowiki.obs import exporter, spans
from evowiki.runtime.llm_calls import CountingGateway
from tests.agent.test_loop import CTX, Script, fake_call, make_spec, reply, run, tc, truncated
from tests.agent.test_skills import _skill
from tests.assistant.test_compact import GOOD, SMALL, state
from tests.assistant.test_loop import INFO, MessageIn, _entries, call, run_turn, setup

NOW = datetime(2026, 1, 1, tzinfo=UTC)


def test_truncated_and_tool_caps():
    spec, states = make_spec(limits=LoopLimits(1, "stop", True, max_truncated=1,
                                               truncated_text="继续"))
    run(spec, Script(truncated(), reply(text="ok")))
    assert [m.text for m in states[-1].messages] == ["hi", "继续"]
    spec, _ = make_spec(limits=LoopLimits(1, "stop", True))
    assert run(spec, Script(reply(tc("echo"))))[1].stop == "tool_cap"


def test_repeated_error_finishes_batch():
    spec, _ = make_spec(stop_on_repeated_error=(("boom", 2),))
    _, result = run(spec, Script(reply(tc("boom"), tc("boom", 2), tc("echo"))))
    assert result.stop == "repeated_error" and tool_pairs_intact(result.messages)
    assert result.messages[-1].is_error and result.tool_calls == 2


def test_signed_write_and_image_parts_stay_intact_within_epoch():
    """within an epoch, signed echoes and tool image parts are never stubbed in place."""
    call_obj = tc("echo", text="original")
    image = ImagePart(media_type="image/png", sha256="a" * 64, data_b64="YQ==")
    msgs = [ChatMessage(role="user", text="hi"),
            ChatMessage(role="assistant", tool_calls=(call_obj,),
                        echo={"tool_extra_content": [{"thought_signature": "signed"}]}),
            ChatMessage(role="tool", tool_call_id=call_obj.id, text="long", parts=(image,))]
    spec, states = make_spec()
    run(spec, Script(reply(text="ok")), messages=msgs)
    assert states[0].messages == tuple(msgs)


def test_compaction_retries_and_counts_stopped(monkeypatch):
    st = state(3)
    stopped = st.turns[0].model_copy(update={"stopped": True})
    assert cp.history_tokens(st.model_copy(update={"turns": (stopped,)})) > 0
    gateway = Mock(metered=False, route_ref=Mock(return_value=None))
    gateway.call.side_effect = [ProviderBadRequestError("maximum context length", status_code=400),
                                (CompactReply.model_validate_json(GOOD), fake_call())]
    drop = Mock(wraps=cp.overflow_drop)
    monkeypatch.setattr(cp, "overflow_drop", drop)
    payload, _ = cp.compact(st, gateway, None, cut=3)
    assert drop.called and payload["omitted"] == 1
    assert st.turns[0].user_text not in gateway.call.call_args.args[1].prompt


def test_skills(tmp_path):
    root = _skill(tmp_path)
    with pytest.raises(ValueError):
        load_skill("../../etc/passwd", root)
    skill = load_skill("./demo", root)
    with pytest.raises(ValueError):
        skill.ref_path("../../etc/passwd")
    tool = ReadRefTool([skill, skill])
    aliases = ["sub/one", "demo/sub/one", "sub/one.md", "./demo/sub/one.md"]
    assert tool.run({"names": aliases}, CTX).content.count("一类") == 1
    assert "一类" not in tool.run({"names": aliases}, CTX).content


def test_parallel_budgets():
    class Gateway:
        metered = False

        def __init__(self, budget):
            self.budget = budget

        def with_budget(self, budget):
            return Gateway(budget)

        def call(self, *_):
            return self.budget, SimpleNamespace(cost=1)

    inner = Gateway(0)
    parent = CountingGateway(inner)
    barrier = Barrier(2)

    def worker(i):
        with parent.budgeted(i) as child:
            with child.budgeted(i+1) as nested:
                barrier.wait(timeout=5)
                assert parent.inner is inner and nested.call(None, None, None)[0] == i+1
            assert child.call(None, None, None)[0] == i

    with ThreadPoolExecutor(2) as pool:
        list(pool.map(worker, [1, 3]))
    assert parent.calls == parent.cost == 4


def test_exception_chain():
    account = Account(user_id="u", group="assistant")
    exc = BudgetExceededError(account, "day", 2)
    cause = ProviderBadRequestError("thinking signature", status_code=400)
    cause.__cause__ = exc
    exc.__cause__ = cause
    restored = decode_exc(json.loads(json.dumps(encode_exc(exc))))
    assert isinstance(restored, BudgetExceededError) and restored.account == account
    assert restored.period == "day" and restored.limit_usd == 2
    assert isinstance(restored.__cause__, ProviderBadRequestError) and restored.__cause__.status_code == 400
    assert decode_exc(encode_exc(FileNotFoundError(2, "missing", "foo"))).filename == "foo"


def test_export_breaks_on_failure_and_closes(monkeypatch):
    for invalid in (0, -1):
        with pytest.raises(ValueError):
            exporter.ExportConfig("local", every=invalid)
    client, sender = Mock(), Mock()
    client.delete_trace.side_effect = exporter.PhoenixError("offline")
    ex = exporter.Exporter(MagicMock(), exporter.ExportConfig("local"), spans=sender,
                           deleter=client, clock=lambda: NOW)
    for name in ("expired", "exported_runs_of", "paused_users"):
        monkeypatch.setattr(exporter.store, name, Mock(return_value=[]))
    monkeypatch.setattr(exporter.store, "sessions_left", Mock(return_value=set()))
    rows = [{"trace_id": str(i), "session_key": None} for i in range(2000)]
    monkeypatch.setattr(exporter.store, "gone", Mock(return_value=rows))
    assert ex.tick().failed == 1
    ex.tick()
    client.delete_trace.assert_called_once()
    ex.close()
    sender.shutdown.assert_called_once()
    client.close.assert_called_once()


def test_private_spans():
    for prefix in ("sk-ant-", "AIza", "tvly-", "sk-", "postgresql://db:pass@"):
        secret = prefix + "x"*32
        assert spans.reason(secret) == "other"
        row = {"agent": "assistant", "user_id": secret, "started_at": NOW, "run_id": "r",
               "error": "SecretNote", "input": {"title": "SecretNote"}}
        root = spans.run_spans(row, [], [], resource=spans.resource("test"), link_base="local")[0]
        assert secret not in str(root.attributes) and "SecretNote" not in str(root.attributes)


def test_savepoint_race():
    for invalid in (float("nan"), float("inf")):
        with pytest.raises(ValueError):
            payload_hash({"v": invalid})
    conn = MagicMock()
    conn.info.transaction_status = psycopg.pq.TransactionStatus.IDLE
    with pytest.raises(RuntimeError, match="transaction"):
        apply_once(conn, "key", {}, dict)
    conn.info.transaction_status = psycopg.pq.TransactionStatus.INTRANS
    cursor = conn.cursor.return_value.__enter__.return_value
    cursor.execute.return_value.fetchone.side_effect = [
        None, {"payload_hash": payload_hash({}), "result": {"saved": True}}]
    conn.execute.side_effect = psycopg.errors.UniqueViolation()
    assert apply_once(conn, "key", {}, dict) == {"saved": True}
    conn.transaction.return_value.__exit__.assert_called_once()


def test_approval_single_transaction(monkeypatch):
    pool, conn = MagicMock(), MagicMock()
    row = SimpleNamespace(kind="test", status="approved", content_hash="h", result={},
                          idempotency_key="key")
    result = {"wiki_event_ids": ["e"], "undo": {"before": "old"}}

    def execute(uid, action, effect):
        effect(conn)
        return result

    service = ledger.ActionLedger(pool, lambda: NOW, Mock(), {"test": SimpleNamespace(execute=execute)})
    monkeypatch.setattr(service, "_owned", lambda *_: row)
    monkeypatch.setattr(service, "_get", lambda *_: row)
    monkeypatch.setattr(service, "_decided", Mock())
    monkeypatch.setattr(ledger.pinned, "wiki_transaction", lambda _: nullcontext(conn))
    monkeypatch.setattr(ledger, "apply_once", lambda c, key, payload, fn: fn())
    monkeypatch.setattr(ledger.store, "lock_action", lambda *_: row)
    status, undo = Mock(), Mock()
    monkeypatch.setattr(ledger.store, "set_action_status", status)
    monkeypatch.setattr(ledger.store, "set_action_undo", undo)
    service.approve("u", "a")
    status.assert_called_once_with(conn, "a", status="executed", result=result,
                                   wiki_event_ids=["e"], at=NOW)
    undo.assert_called_once_with(conn, "a", result["undo"])


def test_nested_fences():
    block = "````python\n```\n~~~\n\n┌┐\n```\n````"
    assert not has_character_diagram(block)
    assert paragraph_spans(block) == [(0, len(block))]


def test_maintain_uncompressible_single_turn():
    st = state(1, size=2500)
    gateway = Mock(metered=False, route_ref=Mock(return_value=None))
    gateway.call.side_effect = ProviderBadRequestError("prompt too long", status_code=400)
    entries = []
    after, calls = cp.maintain(st, gateway, None, policy=SMALL, language="zh",
                               append=entries.append, refold=lambda: st.model_copy(update={"first_kept": 1}))
    assert not calls and entries[0]["omitted"] == 1 and not cp.history_tokens(after)


def test_answer_overflow_and_intermediate_history(tmp_path, monkeypatch):
    deps, _, _ = setup(tmp_path, [reply(text="旧答"), reply(call("read_k", 1), text="步骤一"),
                                  reply(call("read_k", 2), text="步骤二"), reply(text="新答")])
    assert list(run_turn(deps, INFO, MessageIn(text="旧问")))[-1].type == "done"
    real = deps.gateway.converse
    seen = []

    def converse(role, req, **kw):
        seen.append(req.messages)
        if len(seen) == 1:
            raise ProviderBadRequestError("context_length_exceeded", status_code=400)
        return real(role, req, **kw)

    monkeypatch.setattr(deps.gateway, "converse", converse)
    assert list(run_turn(deps, INFO, MessageIn(text="新问")))[-1].type == "done"
    assert len(seen[0]) == len(seen[1]) + 2
    assert all("旧答" not in [m.text for m in batch] for batch in seen[1:])
    entry = [data for kind, data in _entries(deps) if kind == "assistant"][-1]
    assert [item["text"] for item in entry["intermediate"]] == ["步骤一", "步骤二"]
