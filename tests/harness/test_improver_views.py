"""What the improver can see of a run: the work it started, the page writer's settings, what was cut, materials, code."""

import json
from dataclasses import replace
from datetime import timedelta
from types import SimpleNamespace

import pytest

from evowiki.agent.tools import ToolResult
from evowiki.harness.code_read import SourceView
from evowiki.harness.improver import MAX_CODE_READS, ImproverRun, _opening, _ToolError
from evowiki.harness.replay_assistant import trace_source_closure
from evowiki.harness.snapshot import SnapshotBoundary
from evowiki.store.trace import PgTraceSink
from tests.harness.test_improver import CASES, NOW, Improver, deps
from tests.runtime.helpers import make_user

TURN = "assistant:s1:m1"
PICTURE = "section-visual:assistant:turn:s1:m1:tool-3:write:1:w1"
PATCHES = SimpleNamespace(enabled=lambda conn, uid: True)


def recorded(pool, run_id, *, agent="deep.write", subject="p1", at=NOW, result=None, input=None, error=None):
    sink = PgTraceSink(pool, lambda: at)
    sink.start(run_id, user_id="u1", agent=agent, subject=subject, pack_version=0, input=input or {})
    sink.tool(run_id, 1, "c1", "write_section", {"section_id": "s1"}, result or ToolResult(content="写好了"))
    sink.finish(run_id, stop="finished", error=error)


@pytest.fixture
def run(pool):
    make_user(pool, "u1")
    turn = replace(CASES.problem[0], case_id=f"turn:{TURN}", run_id=TURN, kind="assistant")
    recorded(pool, TURN, agent="assistant.turn", subject="s1", input={"message_id": "m1"})
    return lambda **kw: ImproverRun("u1", replace(CASES, problem=(turn,), anchors=()), replace(deps(pool, Improver()), **kw))


def test_a_turn_lists_the_work_it_started_and_only_that(pool, run):
    recorded(pool, PICTURE)
    recorded(pool, f"{TURN}:hook:0", agent="hook.before_answer")
    recorded(pool, "section-visual:assistant:turn:s1:m10:tool-3:write:1:w1")      # another turn's, the same page and time
    text = run().read_trace({"run_id": TURN})
    assert f"trace:{PICTURE}" in text and f"trace:{TURN}:hook:0" in text and "m10" not in text


def test_what_a_held_out_turn_started_is_as_closed_as_the_turn(pool, run):
    recorded(pool, PICTURE)
    with pool.connection() as conn:
        assert "turn:s1/m1" in trace_source_closure(conn, "u1", PICTURE)
        now = conn.execute("select clock_timestamp() as at").fetchone()["at"]
    held = run(snapshot=SnapshotBoundary(now + timedelta(days=1), frozenset({"turn:s1/m1"})))
    for run_id in (TURN, PICTURE):
        with pytest.raises(_ToolError):
            held.read_trace({"run_id": run_id})


def test_the_improver_cannot_open_its_own_or_the_code_writers_runs(pool, run):
    for agent in ("improver", "forge"):
        recorded(pool, f"x:{agent}", agent=agent)
        with pytest.raises(_ToolError):
            run().read_trace({"run_id": f"x:{agent}"})


def test_an_error_is_whole_and_a_cut_says_how_long_it_was(pool, run):
    long = "失败：" + "很长的原因" * 200 + "最后一句"
    recorded(pool, "job:write:1:w1", result=ToolResult(content=long, error="bad"), input={"instruction": "改" * 2000})
    recorded(pool, "job:write:1:w2", result=ToolResult(content="好" * 900))
    text = run().read_trace({"run_id": "job:write:1:w1"})
    assert "最后一句" in text and "共 2" in text and "job:write:1:w2" in text
    assert "改" * 1999 in run().read_trace({"run_id": "job:write:1:w1", "seq": 0})
    assert "（共 900 字）" in run().read_trace({"run_id": "job:write:1:w2"})


def test_a_run_whose_texts_expired_is_said_to_be_so(pool, run):
    recorded(pool, "job:write:1:w1")
    with pool.connection() as conn:
        conn.execute("update agent_step set payload = jsonb_build_object('name', 'write_section', 'expired', true) "
                     "where run_id = 'job:write:1:w1'")
    assert "已按保留期限清理" in run().read_trace({"run_id": "job:write:1:w1"})


def test_a_round_about_answers_can_reach_the_page_writers_settings(run):
    r = run()
    r = run(base_pack=replace(r.deps.base_pack, values={"H3.deep.find_image": False}), sources={"H3.deep.find_image": "improver"})
    assert "- H3.deep.find_image｜现在：false｜默认：true｜来源 improver" in r.read_pack({})
    assert "- H3.deep.draw_visual" in r.read_pack({"dim": "H3"})
    assert "（没有说明）" not in r.read_pack({"dim": "H2", "tool": "find_image"})
    assert "H2.deep.find_image.query" in r.read_pack({"dim": "H2", "tool": "find_image"})
    assert "能改的是助手的设置" not in _opening("u1", r.cases, r.deps)


def test_a_deleted_material_is_gone_from_the_trace_too(pool, run):
    messages = [{"role": "user", "text": "他问：讲讲", "parts": [
        {"kind": "doc", "source_id": s, "title": f"资料{s}", "text": f"开头{s}…"} for s in ("kept", "gone")]}]
    step = {"purpose": "x", "messages": messages, "turn": {"text": "好"}}
    with pool.connection() as conn:
        for s in ("kept", "gone"):
            conn.execute("insert into source (source_id, user_id, kind, title, sha256, bytes, status, created_at, updated_at, deleted_at) "
                         "values (%s, 'u1', 'md', %s, %s, 1, 'ready', %s, %s, %s)", (s, s, s, NOW, NOW, NOW if s == "gone" else None))
    from evowiki.harness import improver as mod
    real = mod.store_trace.steps
    mod.store_trace.steps = lambda conn, rid: [{"seq": 1, "kind": "model", "call_id": None, "ts": NOW, **step}]
    try:
        for args in ({"run_id": TURN}, {"run_id": TURN, "seq": 1}):
            text = run().read_trace(args)
            assert "开头kept" in text and "开头gone" not in text and "资料gone" not in text and "已经删掉" in text
    finally:
        mod.store_trace.steps = real


def test_code_can_be_read_only_where_a_patch_may_change_it(run):
    view = SourceView()
    assert "src/evowiki/wikiapp/page_version.py" in view.files
    assert not [f for f in view.files if f.split("/")[2] in ("harness", "forge", "teach", "store", "service", "llm", "contracts")]
    r = run(patch=PATCHES, code=replace(view, instead={"src/evowiki/wikiapp/page_version.py": "def old():\n    pass\n"}))
    assert {"search_code", "read_code"} <= {t.spec.name for t in r.tools}
    assert "page_version.py:1: def old():" in r.search_code({"words": "DEF OLD"})
    for path in ("src/evowiki/harness/judge_prompt.py", "../.env", "src/evowiki/wikiapp/../harness/judge_prompt.py"):
        with pytest.raises(_ToolError):
            r.read_code({"path": path})
    for _ in range(MAX_CODE_READS - r.code_reads):
        r.read_code({"path": "src/evowiki/wikiapp/page_version.py"})
    with pytest.raises(_ToolError):
        r.search_code({"words": "def"})
    assert "search_code" not in {t.spec.name for t in run().tools}


def test_saves_after_the_snapshot_are_left_out_and_a_removed_section_is_named(pool, run):
    from evowiki.harness.turn_history import _changed, page_saves
    old = {"page": {"texts": {"a": {"body": "1", "cue": "x"}, "b": {"body": "2"}}, "lecture": None}}
    new = {"page": {"texts": {"a": {"body": "1", "cue": "y"}, "c": {"body": "3"}}, "lecture": {"t": 1}}, "title": "新"}
    body, other = _changed(old, new)
    assert body == ["b（删除）", "c（新增）"] and other == ["page.lecture", "title", "texts.a.cue"]
    with pool.connection() as conn:
        for i, rec in enumerate((old, new, old)):
            conn.execute("insert into wiki_event (event_id, user_id, seq, type, occurred_at, payload) values (%s, 'u1', %s, 'page_saved', %s, %s)",
                         (f"e{i}", i + 1, NOW, json.dumps({"action": f"a{i}", "record": {**rec, "page_id": "p1"}})))
        at = conn.execute("select max(ingested_at) as at from wiki_event").fetchone()["at"]
        assert len(page_saves(conn, "u1", "p1", NOW, at)) == 2
        assert page_saves(conn, "u1", "p1", NOW, at - timedelta(days=1)) == []


def test_every_assistant_tool_the_improver_may_reword_shows_its_text():
    from evowiki.contracts.harness_keys import h2_key, key_of
    from evowiki.contracts.tool_names import TOOLS
    from evowiki.harness.improver import assistant_tool_texts
    texts = assistant_tool_texts()
    assert not [t for t in TOOLS["assistant"] if key_of(h2_key("assistant", t)) and not texts.get(h2_key("assistant", t))]
