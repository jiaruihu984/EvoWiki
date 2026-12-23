"""The chat's stop (assistant.loop module doc): the turn ends itself, what was out stays, the next
message goes out at once; the answer is in the session's history and in no memory."""

import time

import pytest

from evowiki.agent.tools import ToolResult
from evowiki.assistant import turn_runs
from evowiki.assistant.compact import STOPPED_NOTE, _answered
from evowiki.assistant.contracts import Done, ErrorEv, MessageIn, TextDelta
from evowiki.assistant.loop.context import TurnDeps
from evowiki.assistant.loop.runner import run_turn
from evowiki.assistant.service import AssistantService
from evowiki.assistant.turn_runs import DbosTurnRuns, InlineTurnRuns
from evowiki.conversation.session import MemorySessionStore, fold
from evowiki.llm.chat import ChatTurn
from evowiki.llm.deadline import RequestCancelled, cancel_requested
from evowiki.llm.gateway import Gateway
from evowiki.llm.log import CallLog
from evowiki.llm.scripted import ScriptedChatProvider
from tests.assistant.fakes import INFO, T0, Data, Ids, tools
from tests.assistant.test_loop import CFG, call, setup, types

LONG = "这是一段很长的回答，" * 20


class Applier:
    def apply(self, user_id, draft):
        return ("s9",)


def run_stopping_at(deps, event_type):
    """The turn with a stop request as the first `event_type` goes out."""
    out = []
    for ev in run_turn(deps, INFO, MessageIn(text="问")):
        out.append(ev)
        if ev.type == event_type:
            deps.store.request_stop(INFO.session_id, msg_id(deps), T0)
    return out


def msg_id(deps):
    return next(e.payload["message_id"] for e in reversed(deps.store.entries(INFO.session_id))
                if e.type == "user")


def answers(deps):
    return [e.payload for e in deps.store.entries(INFO.session_id) if e.type == "assistant"]


def test_no_tool_starts_after_the_stop_and_the_one_that_ran_stays(tmp_path):
    two_reads = ChatTurn(tool_calls=(call("read_k", 1), call("read_k", 2)))
    deps, prov, _ = setup(tmp_path, [two_reads])
    out = run_stopping_at(deps, "tool_end")
    assert len(prov.chat_calls) == 1                     # no model call after it
    tool_entries = [e for e in deps.store.entries("s1") if e.type == "tool"]
    assert [e.payload["call_id"] for e in tool_entries] == ["c1"]
    assert out[-1].type == "done" and out[-1].stopped and out[-1].tool_calls == 1
    assert "error" not in types(out)
    assert answers(deps)[0]["stopped"] is True and answers(deps)[0]["text"] == ""


def test_no_model_call_after_a_tool_that_finished_before_the_stop(tmp_path):
    deps, prov, _ = setup(tmp_path, [ChatTurn(tool_calls=(call("read_k", 1),))])
    out = run_stopping_at(deps, "tool_end")
    assert len(prov.chat_calls) == 1
    assert out[-1].stopped


def test_stop_after_tool_start_skips_the_tool_body(tmp_path, monkeypatch):
    deps, prov, ts = setup(tmp_path, [ChatTurn(tool_calls=(call("read_k", 1),))])
    invoked = []
    def run(args, ctx):
        invoked.append(args)
        return ToolResult(content="read")

    monkeypatch.setattr(ts[0], "run", run)

    out = run_stopping_at(deps, "tool_start")

    assert "tool_start" in types(out)
    assert invoked == []
    assert len(prov.chat_calls) == 1
    assert isinstance(out[-1], Done) and out[-1].stopped and out[-1].tool_calls == 0


def test_stop_during_a_tool_cancels_the_workflow_it_is_waiting_for(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from dbos import DBOS

    from evowiki.agent import durable

    deps, prov, ts = setup(tmp_path, [ChatTurn(tool_calls=(call("read_k"),))])
    stopped, cancelled = [], []

    class Handle:
        workflow_id = "child-of-this-turn"
        polls = 0

        def get_status(self):
            stopped.append(True)     # the learner stops while the tool waits
            self.polls += 1
            return SimpleNamespace(status="PENDING" if self.polls < 3 else "SUCCESS")

        def get_result(self):
            return "finished without being cancelled"

    monkeypatch.setattr(DBOS, "cancel_workflow", cancelled.append)
    monkeypatch.setattr(durable, "RESULT_POLL_S", 0)

    def wait(args, ctx):
        return ToolResult(content=durable.outside_dbos(lambda: durable.result_of(Handle())))

    monkeypatch.setattr(ts[0], "run", wait)
    out = list(run_turn(deps, INFO, MessageIn(text="问"), stop=lambda: bool(stopped)))
    assert cancelled == ["child-of-this-turn"]
    assert out[-1].type == "done" and out[-1].stopped
    assert len(prov.chat_calls) == 1
    assert not cancel_requested()   # this turn's cancellation does not escape its scope


def stream_until_stopped(tmp_path, then=()):
    """A model that streams three pieces, then waits to be cut (`RequestCancelled`, as the real
    providers do between two chunks); later calls answer from `then`."""
    later = iter(then)
    rounds = []

    def answer(m, r):
        rounds.append(r)
        return next(later) if len(rounds) > 1 else ChatTurn(text=LONG)

    def on_chunk(i):
        if len(rounds) == 1 and i == 3:
            end = time.monotonic() + 20
            while not cancel_requested():
                assert time.monotonic() < end, "the call in flight was never cut"
                time.sleep(0.01)
            raise RequestCancelled()

    prov = ScriptedChatProvider("scripted", answer, stream_chunk=5, on_chunk=on_chunk)
    gw = Gateway(CFG, CallLog(tmp_path / "c.jsonl"), mode="record", providers={"scripted": prov})
    store = MemorySessionStore()
    store.create(INFO)
    return TurnDeps(gateway=gw, tools=tools(), store=store, data=Data(), new_id=Ids(),
                    clock=lambda: T0), prov


@pytest.fixture
def dbos_env(db_url, tmp_path):
    from evowiki.agent import dbos_app

    deps, prov = stream_until_stopped(tmp_path, [ChatTurn(text="好，换个说法。")])
    svc = AssistantService(deps, Applier(), DbosTurnRuns(db_url))
    turn_runs.install(svc)
    dbos_app.launch(db_url, app_version="t")
    yield svc, prov
    dbos_app.shutdown()
    turn_runs.uninstall()


def test_dbos_stop_cuts_the_call_in_flight_keeps_the_text_and_frees_the_session(dbos_env):
    from dbos import DBOS

    svc, prov = dbos_env
    it = svc.send("u1", "s1", MessageIn(text="写长一点"))
    seen = []
    for ev in it:                                   # the follower that sent it stays on
        seen.append(ev)
        if isinstance(ev, TextDelta) and len(seen) == 1:
            assert ev.text != LONG
            svc.stop("u1", "s1")
    assert isinstance(seen[-1], Done) and seen[-1].stopped
    assert not any(isinstance(e, ErrorEv) for e in seen)

    entries = svc.turn_deps.store.entries("s1")
    assert [e.type for e in entries] == ["user", "assistant"]            # no turn_error
    logged = entries[-1].payload
    assert logged["stopped"] is True and logged["text"] and LONG.startswith(logged["text"])
    wid = next(iter(DBOS.list_workflows(workflow_id_prefix="turn:s1:", load_input=False,
                                        load_output=False))).workflow_id
    assert DBOS.get_workflow_status(wid).status == "SUCCESS"   # ended, so never recovered

    # the next message goes out at once and sees the cut answer with the note, as it stands
    assert list(svc.send("u1", "s1", MessageIn(text="短一点")))[-1].type == "done"
    history = [m.text for m in prov.chat_calls[-1].messages]
    assert logged["text"] + STOPPED_NOTE in history
    with pytest.raises(LookupError):                # nothing is running any more
        svc.stop("u1", "s1")


def test_inline_turns_cannot_be_stopped(tmp_path):
    deps, _, _ = setup(tmp_path, [])
    with pytest.raises(LookupError):
        AssistantService(deps, Applier(), InlineTurnRuns(deps)).stop("u1", "s1")


def test_a_stopped_answer_with_no_text_is_a_history_message_of_its_note_alone(tmp_path):
    deps, prov, _ = setup(tmp_path, [ChatTurn(tool_calls=(call("read_k", 1),)),
                                     ChatTurn(text="好。")])
    run_stopping_at(deps, "tool_end")
    assert fold(INFO, deps.store.entries("s1")).messages[-1].stopped
    list(run_turn(deps, INFO, MessageIn(text="再问")))
    assert STOPPED_NOTE.strip() in [m.text for m in prov.chat_calls[-1].messages]


def test_a_stopped_answer_goes_to_no_memory_and_no_summary(tmp_path):
    deps, _, _ = setup(tmp_path, [ChatTurn(tool_calls=(call("read_k", 1),))])
    run_stopping_at(deps, "tool_end")
    entries = deps.store.entries("s1")
    assert _answered(fold(INFO, entries).turns) == []


def test_t06_65_stop_during_source_wait_exits_on_next_poll_and_next_message_works(
    pool, tmp_path, monkeypatch
):
    """reconstruct the 3600-poll await_layout loop with virtual sleep through real run_turn
    + durable.outside_dbos. Triggering cancel after poll 1 MUST exit on the very next poll check,
    return stopped status, launch zero subsequent tools or LLM calls, preserve cancel visibility
    across thread and async boundaries, and allow the user's next message to succeed."""
    import asyncio
    from types import SimpleNamespace

    from evowiki.llm.deadline import cancel_requested
    from evowiki.service.wiring import page_wiring
    from evowiki.service.wiring.page_wiring import assistant_await_materials
    from evowiki.sources import store
    from evowiki.sources import uses as source_uses
    from evowiki.sources.models import SourceRow
    from tests.runtime.helpers import make_user

    make_user(pool, "u1")
    with pool.connection() as conn:
        store.insert_source(
            conn,
            SourceRow(
                source_id="src_wait", user_id="u1", kind="pdf", title="长论文",
                sha256="src_wait", bytes=10, pages=50, status="reading", error=None,
                unreadable_pages=(), toc_mode=None,
                progress={"stage": "parse", "done": 1, "total": 50, "message": "正在解析"},
                origin=None, created_at=T0, updated_at=T0, deleted_at=None,
            ),
            b"%PDF-1.4",
            "application/pdf",
        )

    # 1. Stop after first poll (virtual sleep — no real 3600s wait)
    two_tools = ChatTurn(tool_calls=(call("read_k", 1), call("read_k", 2)))
    deps, prov, ts = setup(tmp_path, [two_tools, ChatTurn(text="下一条正常回复")])
    stopped = [False]
    sleeps: list[float] = []
    second_tool_calls: list[dict] = []
    boundary_seen: dict[str, bool] = {}

    def virtual_sleep(seconds: float) -> None:
        sleeps.append(seconds)
        if len(sleeps) == 1:
            stopped[0] = True
            # Verify cancel signal is visible across both thread (outside_dbos) and async boundaries
            boundary_seen["in_outside_dbos_thread"] = cancel_requested()
            async def check_async() -> bool:
                return await asyncio.to_thread(cancel_requested)
            boundary_seen["across_async_boundary"] = asyncio.run(check_async())

    orig_await_layout = source_uses.await_layout
    monkeypatch.setattr(
        page_wiring,
        "await_layout",
        lambda *a, **kw: orig_await_layout(*a, sleep=virtual_sleep, **kw),
    )

    fake_svc = SimpleNamespace(pool=pool, sources=SimpleNamespace())
    call_idx = [0]

    def tool_run(args, ctx):
        call_idx[0] += 1
        if call_idx[0] == 1:
            assistant_await_materials(fake_svc, None, "u1", ["src_wait"], False, ctx.progress)
            return ToolResult(content="waited")
        second_tool_calls.append(args)
        return ToolResult(content="should never run")

    monkeypatch.setattr(ts[0], "run", tool_run)

    out = list(run_turn(deps, INFO, MessageIn(text="帮我规划这份资料"), stop=lambda: stopped[0]))
    assert len(sleeps) == 1, f"expected exit on next poll after 1 sleep, got {len(sleeps)} sleeps"
    assert boundary_seen == {"in_outside_dbos_thread": True, "across_async_boundary": True}
    assert isinstance(out[-1], Done) and out[-1].stopped is True
    assert second_tool_calls == []
    assert len(prov.chat_calls) == 1
    assert not cancel_requested()

    # Next message in the same session sends and completes normally
    next_out = list(run_turn(deps, INFO, MessageIn(text="换个简单问题")))
    assert isinstance(next_out[-1], Done) and next_out[-1].stopped is False
    assert len(prov.chat_calls) == 2

    # 2. Control A: completes slightly later normally (after 2 virtual polls)
    sleeps.clear()
    def finish_after_two(seconds: float) -> None:
        sleeps.append(seconds)
        if len(sleeps) == 2:
            with pool.connection() as conn:
                store.set_status(conn, "u1", "src_wait", status="ready")
                store.set_progress(conn, "u1", "src_wait", {"end": "done", "mode": "full"})

    orig_await_layout(pool, fake_svc.sources, "u1", ["src_wait"], parse=False,
                      sleep=finish_after_two)
    assert len(sleeps) == 2

    # 3. Control B: real timeout when never cancelled and source stays reading
    with pool.connection() as conn:
        store.set_status(conn, "u1", "src_wait", status="reading")
        store.set_progress(conn, "u1", "src_wait", {"stage": "parse", "done": 1, "total": 50, "message": "正在解析"})
    timeout_sleeps: list[float] = []
    with pytest.raises(source_uses.MaterialsNotReady):
        orig_await_layout(pool, fake_svc.sources, "u1", ["src_wait"], parse=False,
                          sleep=timeout_sleeps.append, timeout_s=3.0)
    assert len(timeout_sleeps) == 3
