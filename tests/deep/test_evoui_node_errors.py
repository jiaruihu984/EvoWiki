"""A malformed node's error says what to write instead: a writer that only reads 「not a node」 retried the same shape
15 times (live run 2026-12-09, vector-visual)."""

from evowiki.deep.evoui import validate

BLOCK = {"type": "evoui", "title": "t", "question": "q", "state": {}, "derived": {}, "fallback": "f"}


def test_a_list_body_says_to_wrap_it_in_a_box():
    errs = validate({**BLOCK, "body": [{"kind": "text", "text": "a"}]})
    assert any('{"kind": "box", "children": [...]}' in x for x in errs)


def test_a_kind_used_as_a_wrapper_key_says_how_to_write_it():
    errs = validate({**BLOCK, "body": {"app": {"html": "<p>x</p>"}}})
    assert any('write {"kind": "app", ...}' in x for x in errs)
