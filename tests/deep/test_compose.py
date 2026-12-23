"""A new page's text is one plain call before the loop; the loop outlines it and works around it."""

from copy import deepcopy

import pytest

from evowiki.deep.compose import Piece, pieces
from evowiki.deep.writer import PageWriter
from evowiki.wikiapp.kwrite import page_spec
from evowiki.wikiapp.refine_apply import refine_input
from evowiki.wikiapp.refine_spec import WikiSpecSource
from evowiki.wikiapp.repo import MemoryRepo
from tests.deep.fakes import DeepScript, FakeChecker, finish, interactive, library, section, turn
from tests.wikiapp.script import Script
from tests.wikiapp.test_goal import NOW, Ids
from tests.wikiapp.test_organize import OUTLINE, page1

TEXT = """**z-score** 一句话就能说清。

---

### 先看一个例子

小明考了 85 分。

```python
# 这不是标题
```

---

### **回到公式**

#### 两个量

$z = 1.5$"""


def test_the_text_is_cut_at_its_top_headings():
    assert pieces(TEXT) == (
        Piece("", "**z-score** 一句话就能说清。"),
        Piece("先看一个例子", "小明考了 85 分。\n\n```python\n# 这不是标题\n```"),
        Piece("回到公式", "#### 两个量\n\n$z = 1.5$"))
    assert [p.heading for p in pieces("## C#\n一\n## F# 入门 ##\n二")] == ["C#", "F# 入门"]
    assert pieces("只有一段。") == (Piece("", "只有一段。"),)
    assert pieces("  \n") == ()


@pytest.fixture
def new_page():
    env = MemoryRepo(["u1"]), Script(), Ids()
    pid = page1(env)
    snap = env[0].load("u1")
    spec = page_spec(snap.state, snap.k, pid, user_id="u1")
    return refine_input(snap, pid, NOW, WikiSpecSource(env[0]), mode="page", outline_spec=spec)


def test_a_new_page_is_written_once_and_the_loop_adds_the_rest(new_page):
    outline = deepcopy(OUTLINE)
    two = {**outline, "sections": outline["sections"][1:]}        # one text section short
    ds = DeepScript().push("deep.compose", {"text": TEXT, "tool_calls": []})
    ds.plan(outline=two).plan(outline=outline).write(
        turn(section("s1", body=""), section("s2", 2, body="另写一遍"), section("s3", 3, body="")),
        turn(interactive(sid="s2")), turn(finish()))
    out = PageWriter(llm=ds.llm(), checker=FakeChecker(), library=library()).write(new_page).outcome

    first = ds.requests[0]
    asked = first.messages[0].text
    assert first.purpose == "deep.compose" and not first.tools and "⟦" not in first.system
    assert new_page.teaching.exemplars[0].text.strip() in asked and new_page.known in asked
    # no product rules, no layers of K: only what to teach, who he is, how he likes it told
    assert "不讲：" not in asked and not any(i.text in asked for i in new_page.teaching.items)
    assert any("body 没有放进去" in m.text for r in ds.requests for m in r.messages if m.role == "tool")
    refused = [m.text for m in ds.requests[2].messages if m.role == "tool" and m.is_error]
    assert len(refused) == 1 and "一一对应" in refused[0]
    # the bodies are the text's, whatever the loop sent; its headings too; what was placed is seated
    want = pieces(TEXT)
    assert [s.heading for s in out.draft.sections][1:] == ["先看一个例子", "回到公式"]
    assert [s.body for s in out.draft.sections] == [
        want[0].body, f"{want[1].body}\n\n{{{{interactive:pair-demo}}}}", want[2].body]
    assert ds.pending() == {} and "正文已经写好，一共 3 段" in ds.requests[1].messages[0].text


def test_materials_too_long_to_be_given_whole_are_read_section_by_section(new_page):
    """The one call has no tools: with only a summary it would write what the material does not say."""
    from dataclasses import replace

    from evowiki.deep.agent import composes
    from evowiki.sources.excerpts import SourceExcerpt
    whole = SourceExcerpt(source_id="s", source_title="书", section_id="1", label="§1", title="向量", page_from=1,
                          page_to=2, role="teaches", text="对应分量相加", summary="讲加法")
    assert composes(replace(new_page, sources=(whole,), sources_readable=True))
    assert not composes(replace(new_page, sources=(whole, replace(whole, text=None)), sources_readable=True))


def test_a_later_call_can_correct_a_section_and_keeps_it(new_page):
    ds = DeepScript().push("deep.compose", {"text": TEXT, "tool_calls": []})
    ds.plan(outline=deepcopy(OUTLINE)).write(
        turn(section("s1", body=""), section("s2", 2, body=""), section("s3", 3, body="")),
        turn(section("s2", 4, body="小明考了 90 分。")), turn(section("s2", 5, body="")), turn(finish()))
    out = PageWriter(llm=ds.llm(), checker=FakeChecker(), library=library()).write(new_page).outcome
    assert out.draft.sections[1].body == "小明考了 90 分。"


def test_every_question_call_asks_by_the_same_rules_and_nothing_on_top():
    from evowiki.deep.skill import ref
    from evowiki.goals.itemflaws import ITEM_RULES_ZH
    from evowiki.llm.writing_style import default_style
    assert ITEM_RULES_ZH in ref("assessment") and "像老师当面考他那样问" in ITEM_RULES_ZH
    assert default_style("deep.write") == default_style("review.followup_check") == ""
