from pydantic import BaseModel, ConfigDict, Field

from evowiki.agent.tool_helpers import clip, fail, run_guarded, spec
from evowiki.agent.tools import ToolResult


class _Args(BaseModel):
    model_config = ConfigDict(extra="forbid")
    q: str = Field(min_length=1, max_length=10)


def test_clip_keeps_short_text_and_marks_cut():
    assert clip("abc", 10) == "abc"
    out = clip("x" * 500, 100)
    assert len(out) <= 100 and out.startswith("x") and "截断" in out and "500" in out


def test_fail_carries_error():
    r = fail("页面不存在")
    assert r.error == "页面不存在" and "页面不存在" in r.content


def test_run_guarded_validates_and_never_raises():
    ok = run_guarded(_Args, {"q": "hi"}, lambda a: ToolResult(content=a.q))
    assert ok.content == "hi" and ok.error is None
    bad = run_guarded(_Args, {"q": ""}, lambda a: ToolResult(content="never"))
    assert bad.error is not None and "参数" in bad.content
    extra = run_guarded(_Args, {"q": "a", "z": 1}, lambda a: ToolResult(content="never"))
    assert extra.error is not None

    def boom(a):
        raise RuntimeError("db down")
    crashed = run_guarded(_Args, {"q": "a"}, boom)
    assert crashed.error is not None and "RuntimeError" in crashed.error


def test_run_guarded_clips_oversized_content():
    r = run_guarded(_Args, {"q": "a"}, lambda a: ToolResult(content="y" * 11500))
    assert len(r.content) <= 11000 and "截断" in r.content


def test_spec_takes_schema_from_model():
    s = spec("read_x", "读 x。", _Args, "read")
    assert s.parameters["properties"]["q"]["maxLength"] == 10
    assert s.parameters.get("additionalProperties") is False


def test_run_guarded_lets_the_runs_own_stops_through():
    import pytest

    from evowiki.agent.errors import Cancelled
    from evowiki.llm.usage import Account, BudgetExceededError

    over = BudgetExceededError(Account(user_id="u", group="page"), "page", 1.0)
    for exc in (Cancelled("cancelled"), over):
        def stop(a, exc=exc):
            raise exc
        with pytest.raises(type(exc)):
            run_guarded(_Args, {"q": "hi"}, stop)


class _Outline(BaseModel):
    sections: list[str]


class _Plan(BaseModel):
    outline: _Outline


def test_an_object_written_as_text_with_a_bracket_too_many_is_read():
    """Live: the writer sent its outline so 62 times, each refused with 「要写成对象」."""
    got = run_guarded(_Plan, {"outline": '{"sections": ["甲", "乙"]}}'}, lambda a: ToolResult(content="、".join(a.outline.sections)))
    assert got.error is None and got.content == "甲、乙"


def test_broken_json_text_says_where_it_breaks():
    bad = run_guarded(_Plan, {"outline": '{"sections": ["甲" "乙"]}'}, lambda a: ToolResult(content="never"))
    assert bad.error is not None and "outline" in bad.error and '["甲"' in bad.error and "写坏" in bad.error
    more = run_guarded(_Plan, {"outline": '{"sections": ["甲"]} 还有一句'}, lambda a: ToolResult(content="never"))
    assert more.error is not None


def test_his_words_given_to_a_tool_that_does_not_check_them_are_no_error():
    assert run_guarded(_Args, {"q": "hi", "asked": "帮我改"}, lambda a: ToolResult(content=a.q)).content == "hi"

    class _Quote(BaseModel):
        model_config = ConfigDict(extra="forbid")
        quote: str

    assert run_guarded(_Quote, {"asked": "取消吧"}, lambda a: ToolResult(content=a.quote)).content == "取消吧"


def test_an_argument_under_another_tools_name_for_it_is_read():
    class _Page(BaseModel):
        model_config = ConfigDict(extra="forbid")
        page_id: str
        goal: str = ""

    got = run_guarded(_Page, {"page": "甲", "goal_id": "乙"}, lambda a: ToolResult(content=a.page_id + a.goal))
    assert got.content == "甲乙"
    assert run_guarded(_Page, {"page": "甲", "page_id": "丙"}, lambda a: ToolResult(content="never")).error is not None
