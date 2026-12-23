from evowiki.agent.loop import ToolFinished, ToolStarted
from evowiki.agent.tools import Source, ToolResult
from evowiki.assistant.loop.attachments_wire import _translate
from evowiki.conversation.status_line import NO_NAMES, StatusNames
from evowiki.conversation.tool_rows import HIDDEN_ROWS, done_row

NAMES = StatusNames(pages={"p1": "均值和方差"}, current_page="p2", sections={"s2": 2})


def test_a_fact_row_says_what_happened_to_it():
    """remember_about_me's quiet row: written, waiting for his yes (a card), or not kept."""
    from evowiki.agent.tools import ActionCard
    card = ActionCard(action_id="a1", kind="profile_fact", title="记下了：护士", status="executed")
    assert done_row("remember_about_me", {}, ToolResult(content="ok", action=card),
                    NO_NAMES).label == "已记入档案「我」"
    waiting = card.model_copy(update={"status": "proposed", "confirm": True})
    assert done_row("remember_about_me", {}, ToolResult(content="ok", action=waiting),
                    NO_NAMES).label == "待确认是否记入档案"
    assert done_row("remember_about_me", {}, ToolResult(content="只对这一次有效"),
                    NO_NAMES).label == "仅本次生效，未记入档案"


def res(*sources: Source, error: str | None = None) -> ToolResult:
    return ToolResult(content="x", sources=sources, error=error)


def test_a_wiki_search_says_what_it_searched_and_how_many_pages_titles_only():
    r = res(Source(title="基因配对 › 配对有什么用：复制", page_id="pg"),
            Source(title="均值和方差 › 对比：方差到底改变了什么", page_id="p1"),
            Source(title="基因配对 › 另一节", page_id="pg"),
            Source(title="方差 · one_line", segment_id="seg1"),         # content-library hits: never shown
            Source(title="概率论 · example", segment_id="seg2"))
    row = done_row("search_wiki", {"query": "协方差"}, r, NAMES)
    assert row.label == "已搜索 Wiki：协方差 · 2 页"
    assert row.items == ("基因配对", "均值和方差")            # page titles, no 「› 节」, no aspect names
    assert (row.group, row.group_label, row.refs) == ("search_wiki", "已搜索 Wiki {n} 次", ())
    assert done_row("search_wiki", {"query": "x"}, res(), NAMES).label == "已搜索 Wiki：x · 无结果"


def test_a_page_read_is_cited_by_its_own_title():
    r = res(Source(title="z 分数 › 怎么算", page_id="p2"))
    row = done_row("read_page", {"section_id": "s2"}, r, StatusNames(pages={"p2": "z 分数"}, current_page="p2",
                                                                     sections={"s2": 2}))
    assert row.label == "已读取《z 分数》第 2 节"
    assert (row.group_label, row.items) == ("已读取 {k} 页", ("z 分数",))
    assert row.refs == (Source(title="z 分数", page_id="p2"),)
    # not named in the context: the source's own title, without the section
    assert done_row("read_page", {"page_id": "p9"}, res(Source(title="协方差 › 定义", page_id="p9")),
                    NO_NAMES).label == "已读取《协方差》"


def test_web_rows_list_the_hits_and_cite_only_a_page_opened():
    hits = res(Source(title="协方差 - 维基百科", url="https://w/a"), Source(title="知乎", url="https://z/b"))
    row = done_row("web_search", {"query": "协方差 直观"}, hits, NO_NAMES)
    assert row.label == "已联网搜索：协方差 直观 · 2 条" and row.items == ("协方差 - 维基百科", "知乎")
    assert row.refs == ()
    page = done_row("fetch_url", {"url": "https://w/a"}, res(Source(title="协方差 - 维基百科", url="https://w/a")), NO_NAMES)
    assert page.label == "已读取网页：w" and page.refs == (Source(title="协方差 - 维基百科", url="https://w/a"),)


def test_other_reads_say_what_was_done_and_a_failure_says_so():
    assert done_row("read_k", {}, res(), NO_NAMES).label == "已查看掌握情况"
    assert done_row("read_path", {}, res(), NO_NAMES).label == "已查看学习路径"
    assert done_row("search_source", {"query": "特征值"}, res(), NO_NAMES).label == "已搜索资料：特征值"
    # a read that failed is said plainly, not as an alarm (the model goes on: 「读了页面，没成功」 read as broken)
    assert done_row("read_k", {}, res(error="boom"), NO_NAMES).label == "未能查看掌握情况"
    assert done_row("read_page", {}, res(error="没有当前页"), NO_NAMES).label == "未能读取页面"
    assert done_row("my_forged_tool", {}, res(), NO_NAMES).label == "已处理"
    assert done_row("search_wiki", "not a dict", res(), NO_NAMES).label  # never raises


def test_the_open_review_row_reads_as_chinese():
    assert done_row("open_review", {}, ToolResult(content="ok"), NO_NAMES).label == "已打开复习"
    assert done_row("open_review", {}, ToolResult(content="x", error="x"),
                    NO_NAMES).label == "当前暂无到期复习卡"


def test_a_precise_read_says_so_when_done():
    r = ToolResult(content="x")
    row = done_row("read_source", {"source_id": "s", "page_from": 7, "precise": True}, r, NO_NAMES)
    assert row.label == "已精确读取资料第 7 页"


def test_call_tool_is_hidden_when_unresolved_and_unwraps_in_done_row():
    assert "call_tool" in HIDDEN_ROWS
    # Raw unresolved call_tool (e.g. pre-parse / resolution failure) is hidden from live UI rows
    started: dict[str, dict] = {}
    assert _translate(ToolStarted("c1", "call_tool", "read", {"name": "read_page"}), started, NAMES) == []
    assert _translate(
        ToolFinished("c1", "call_tool", "read", ToolResult(content="bad json", error="arguments are not JSON")),
        started,
        NAMES,
    ) == []

    # Direct done_row calls on call_tool unwrap to the target tool (success & error attribution)
    r_ok = res(Source(title="均值和方差 › 定义", page_id="p1"))
    row_zh = done_row("call_tool", {"name": "read_page", "arguments": {"page_id": "p1"}}, r_ok, NAMES)
    assert row_zh.label == "已读取《均值和方差》"
    assert row_zh.group == "read_page" and row_zh.refs == (Source(title="均值和方差", page_id="p1"),)

    en_names = StatusNames(language="en", pages={"p1": "Mean and Variance"})
    row_en = done_row("call_tool", {"name": "read_page", "arguments": '{"page_id": "p1"}'}, r_ok, en_names)
    assert row_en.label == "Read Mean and Variance"
    assert row_en.group == "read_page" and row_en.refs == (Source(title="Mean and Variance", page_id="p1"),)

    # Pre-parse failure with known target tool attributes cleanly without exposing raw internal error
    err = ToolResult(content="arguments 不是合法的 JSON 对象", error="arguments are not JSON")
    assert done_row("call_tool", {"name": "read_page", "arguments": "{bad"}, err, NO_NAMES).label == "未能读取页面"
    assert done_row("call_tool", {"name": "read_page", "arguments": "{bad"}, err, en_names).label == (
        "Could not complete this operation"
    )
    assert done_row(
        "call_tool", {"name": "open_review", "arguments": {"this_page": True}}, err, en_names
    ).label == "Not enough review cards on this page"
    # Unknown / missing target falls back cleanly in both languages
    assert done_row("call_tool", {}, err, NO_NAMES).label == "未能完成"
    assert done_row("call_tool", {}, err, en_names).label == "Could not complete this operation"
