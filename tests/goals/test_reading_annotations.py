import pytest

from evowiki.goals.reading_annotations import KeyQuote, annotate, current_keys, resolve_quote


@pytest.mark.parametrize(("body", "quote", "occurrence", "expected"), [
    ("背景。关键句。补充。", "关键句。", 0, "关键句。"),
    ("背景。中英 mixed\n\t words 😀。", "中英 mixed words 😀。", 0, "中英 mixed\n\t words 😀。"),
    ("重复。补充。重复。", "重复。", 1, "重复。"),
    ("含 $x$ 和 [链接](target) 的 **原句**。", "含 $x$ 和 [链接](target) 的 **原句**。", 0,
     "含 $x$ 和 [链接](target) 的 **原句**。"),
])
def test_exact_source_range(body, quote, occurrence, expected):
    start, end = resolve_quote(body, KeyQuote(quote=quote, occurrence=occurrence))
    assert body[start:end] == expected
    if occurrence:
        assert start == body.rindex(expected)


def test_unresolvable_quotes_are_dropped_and_logged(caplog):
    result = annotate("s1", "标题", "关键句。", [KeyQuote(quote="关键句!"), KeyQuote(quote=""),
                                      KeyQuote(quote="关键句。", occurrence=1), KeyQuote(quote="关键句。")])
    assert [key.quote for key in result.keys] == ["关键句。"]
    assert len(caplog.records) == 3
    assert all("dropped" in record.message for record in caplog.records)


def test_ids_are_stable_unique_and_bound_to_body_and_heading():
    keys = [KeyQuote(quote="重复。"), KeyQuote(quote="重复。", occurrence=1)]
    first = annotate("s1", "标题", "重复。重复。", keys)
    assert first == annotate("s1", "标题", "重复。重复。", keys)
    assert len({key.id for key in first.keys}) == 2
    assert first.keys[0].id != annotate("s2", "标题", "重复。重复。", keys).keys[0].id
    assert current_keys("标题", "重复。重复。", first) == list(first.keys)
    assert current_keys("新标题", "重复。重复。", first) == []
    assert current_keys("标题", "重复。重复。新内容。", first) == []
    assert current_keys("标题", "重复。重复。", None) == []


def test_canonical_quote_retains_original_whitespace_and_roundtrips():
    annotations = annotate("s1", "标题", "A\n B。", [KeyQuote(quote="A B。")])
    stored = type(annotations).model_validate_json(annotations.model_dump_json())
    assert stored.keys[0].quote == "A\n B。"
    assert current_keys("标题", "A\n B。", stored) == list(stored.keys)
