from evowiki.goals.reading_annotations import (
    KeyQuote,
    LectureBeat,
    annotate,
    annotate_transformed,
    block_targets,
    current_lecture,
)


def test_boards_follow_source_order_and_exclude_fenced_examples():
    body = "主线。\n\n$$x=1$$\n\n> [!definition] 定义\n> 内容\n\n![图](figure.png)\n\n### 继续\n\n```md\n$$fake$$\n```"
    annotations = annotate("s", "标题", body, [KeyQuote(quote="主线。")])
    beats, targets = current_lecture("s", "标题", body, annotations)
    assert [t.kind for t in targets] == ["math", "definition", "figure", "heading"]
    assert [b.target_ids for b in beats] == [[k.id] for k in [*annotations.keys, *targets[:-1]]]
    assert all(b.kind == "board" for b in beats)
    assert block_targets(body) == targets


def test_narration_waits_for_all_targets_and_invalid_targets_are_logged(caplog):
    body = "第一句。\n\n第二句。"
    keys = [KeyQuote(quote="第一句。"), KeyQuote(quote="第二句。")]
    base = annotate("s", "标题", body, keys)
    valid = LectureBeat(id="n1", kind="narration", target_ids=[k.id for k in base.keys],
                        narration="两句之间有联系。", ink="line", keep=True)
    invalid = valid.model_copy(update={"id": "n2", "target_ids": ["missing"]})
    annotations = annotate("s", "标题", body, keys, [valid, invalid])
    assert "n2" in caplog.text and "dropped" in caplog.text
    beats, _ = current_lecture("s", "标题", body, annotations)
    assert [b.kind for b in beats] == ["board", "board", "narration"]
    assert beats[-1] == valid
    assert current_lecture("s", "标题", body + "改变。", annotations) == ([], [])
    assert current_lecture("s", "标题", body, None) == ([], [])


def test_repeated_blocks_have_unique_exact_anchors():
    targets = block_targets("$$x$$\n\n$$x$$")
    assert [t.occurrence for t in targets] == [0, 1]
    assert targets[0].id != targets[1].id


def test_stored_image_fence_is_a_figure_but_other_code_is_not():
    targets = block_targets("```evowiki-image\nasset: image-1\n```\n\n```python\nprint(1)\n```")
    assert len(targets) == 1
    assert targets[0].kind == "figure"
    assert "asset: image-1" in targets[0].quote


def test_definition_reveals_nested_key_in_one_board():
    body = "> [!definition] 定义\n> 关键定义。"
    annotations = annotate("s", "标题", body, [KeyQuote(quote="关键定义。")])
    beats, targets = current_lecture("s", "标题", body, annotations)
    assert len(beats) == 1
    assert beats[0].target_ids == [targets[0].id, annotations.keys[0].id]


def test_known_body_expansion_rebinds_exact_keys_and_drops_ambiguous_ones(caplog):
    source = "主线。\n\n{{block:figure}}"
    keys = [KeyQuote(quote="主线。")]
    old = annotate("s", "标题", source, keys)
    beat = LectureBeat(id="n", kind="narration", target_ids=[old.keys[0].id], narration="主线给出了结论。", ink="dot")
    body = "主线。\n\n```evoui\nasset: a1\n```"
    saved = annotate_transformed("s", "标题", source, body, keys, [beat])
    assert saved.lecture[0].target_ids == [saved.keys[0].id]
    assert saved.keys[0].id != old.keys[0].id
    assert current_lecture("s", "标题", source, saved) == ([], [])
    ambiguous = annotate_transformed("s", "标题", source, body + "\n\n主线。", keys, [beat])
    assert ambiguous.lecture == ()
    assert "changed during body expansion" in caplog.text


def test_image_placeholder_is_offered_and_known_expansion_rebinds_figure(caplog):
    source = "主线。\n\n{{image:diagram}}"
    target = block_targets(source)[0]
    assert target.kind == "figure"
    assert target.quote == "{{image:diagram}}"
    figure = "```evowiki-image\nasset: a1\n```"
    body = source.replace(target.quote, figure)
    beat = LectureBeat(id="figure-narration", kind="narration", target_ids=[target.id],
                       narration="图中的箭头表示对应关系。", ink="box")
    expand = lambda text: text.replace(target.quote, figure)
    saved = annotate_transformed("s", "标题", source, body, [], [beat], expand=expand)
    assert saved.lecture[0].target_ids == [block_targets(body)[0].id]
    assert current_lecture("s", "标题", body, saved)[0][-1].narration == beat.narration
    missing = annotate_transformed("s", "标题", source, body, [], [beat])
    assert missing.lecture == ()
    unrelated = annotate_transformed("s", "标题", source, body, [], [beat],
                                     expand=lambda text: text.replace(target.quote, "![别的图](other.png)"))
    assert unrelated.lecture == ()
    assert "figure-narration changed during body expansion" in caplog.text
