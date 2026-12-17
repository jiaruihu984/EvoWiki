from evowiki.assistant.tools.search_wiki import SearchWikiTool, score_text, snippet


def test_terms_scoring_and_snippet():
    assert score_text("z-score 标准差", "标准差是 z-score 的分母") >= 2
    assert score_text("傅里叶", "完全无关") == 0
    s = snippet("标准差", "前面很长" * 100 + "标准差在这里" + "后面" * 100, limit=60)
    assert "标准差" in s and len(s) <= 60


def test_finds_user_pages(store, ctx):
    r = SearchWikiTool(store).run({"query": "怎么算 z-score"}, ctx)
    assert r.error is None
    assert "[W1]" in r.content and "z-score 怎么算" in r.content
    assert r.sources[0].page_id == "p1"


def test_only_this_users_pages(store, ctx):
    r = SearchWikiTool(store).run({"query": "z-score"}, ctx)   # p9 (u2) also has a z-score section
    assert r.sources and all(s.page_id != "p9" for s in r.sources)


def test_title_only_match_surfaces_page(ctx):
    from evowiki.goals.page_reader import InMemoryPageStore
    from tests.assistant.tools.conftest import make_page
    pages = InMemoryPageStore({"u1": [make_page("p5", "复习傅里叶变换")]})
    r = SearchWikiTool(pages).run({"query": "傅里叶"}, ctx)
    assert r.error is None and "[W1] 《复习傅里叶变换》（page_id=p5）" in r.content
    assert "z-score 怎么算" in r.content          # snippet lists the section headings
    assert [s.page_id for s in r.sources] == ["p5"] and r.sources[0].segment_id is None


def test_long_results_keep_whole_blocks(ctx):
    from evowiki.agent.tool_helpers import SEARCH_CHARS
    from evowiki.goals.page_reader import InMemoryPageStore
    from tests.assistant.tools.conftest import make_page
    many = InMemoryPageStore({"u1": [make_page(f"p{i}", "z-score " + "长标题" * 300,
                                               body2="z-score " * 200) for i in range(8)]})
    r = SearchWikiTool(many).run({"query": "z-score", "limit": 8}, ctx)
    assert len(r.content) <= SEARCH_CHARS
    shown = r.content
    assert shown.endswith("…")                       # whole blocks only: last snippet intact
    assert not shown.endswith("字]")                 # (no clip marker at the end)
    assert 0 < len(r.sources) < 8
    assert r.content.count("[W") == len(r.sources)       # a source per block the model saw


def test_single_latin_letter_matches_whole_word_only(store, ctx):
    assert score_text("z", "zebra crossing") == 0
    assert score_text("z", "z-score 怎么算") == 1
    assert score_text("z", "z分数") == 1
    r = SearchWikiTool(store).run({"query": "z"}, ctx)
    assert r.error is None and "z-score 怎么算" in r.content


def test_single_letter_does_not_match_inside_words(ctx):
    from evowiki.goals.page_reader import InMemoryPageStore
    from tests.assistant.tools.conftest import make_page
    wp = make_page("p7", "动物", body2="zebra 斑马")
    outline = wp.page.outline.model_copy(update={"sections": tuple(
        sec.model_copy(update={"heading": f"第{i}段"})
        for i, sec in enumerate(wp.page.outline.sections))})
    wp = wp.model_copy(update={"page": wp.page.model_copy(update={"outline": outline})})
    r = SearchWikiTool(InMemoryPageStore({"u1": [wp]})).run({"query": "z"}, ctx)
    assert r.error is None and "没有找到" in r.content


def test_empty_titles_fall_back_to_ids(ctx):
    from evowiki.goals.page_reader import InMemoryPageStore
    from tests.assistant.tools.conftest import make_page
    wp = make_page().model_copy(update={"title": ""})
    r = SearchWikiTool(InMemoryPageStore({"u1": [wp]})).run({"query": "z-score"}, ctx)
    assert r.error is None and r.sources and all(s.title for s in r.sources)


def test_spec_states_limit_and_limit_described():
    from evowiki.goals.page_reader import InMemoryPageStore
    s = SearchWikiTool(InMemoryPageStore({})).spec
    assert "8" in s.description and "4000" in s.description and len(s.description) <= 300
    assert s.parameters["properties"]["limit"].get("description")


def test_nothing_found_is_not_an_error(store, ctx):
    r = SearchWikiTool(store).run({"query": "傅里叶变换"}, ctx)
    assert r.error is None and "没有找到" in r.content and r.sources == ()


def test_page_store_failure_is_error(ctx):
    class Broken:
        def all(self, user_id):
            raise RuntimeError("db down")
        def get(self, user_id, page_id):
            raise RuntimeError("db down")
    assert SearchWikiTool(Broken()).run({"query": "x"}, ctx).error


def test_limits(ctx):
    from evowiki.goals.page_reader import InMemoryPageStore
    from tests.assistant.tools.conftest import make_page
    many = InMemoryPageStore({"u1": [make_page(f"p{i}", f"z-score 第{i}页",
                                               body2="z-score " * 2000) for i in range(20)]})
    t = SearchWikiTool(many)
    r = t.run({"query": "z-score", "limit": 8}, ctx)
    assert len(r.sources) <= 8 and len(r.content) <= 4000
    assert t.run({"query": ""}, ctx).error
    assert t.run({"query": "x", "limit": 9}, ctx).error
