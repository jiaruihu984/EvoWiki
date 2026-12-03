"""Option metadata survives storage/conversion and never becomes question identity or a hint."""

import pytest
from pydantic import ValidationError

from evowiki.goals.contracts import CheckItem, OutlineSection, PageOutline, SectionRole
from evowiki.goals.diagnostic import _shuffled
from evowiki.goals.guardrails import (
    DraftCheck,
    DraftOutline,
    DraftSection,
    draft_of,
    page_bands,
    to_outline,
)
from evowiki.goals.itemflaws import judge_check
from evowiki.goals.probe import CheckPick, answered_question
from evowiki.goals.review import sources_from_page
from evowiki.wikiapp.lineage import card_key, check_key
from evowiki.wikiapp.views import check_out
from tests.goals.fakes_k import zscore_k, zscore_spec

RAW = {"cell": "z_score.interpret", "stem": "z = 2 表示？",
       "options": ("高于均值两个标准差", "高于均值两分", "是均值的两倍"), "answer": 0}
IDEAS = ("", "把标准差单位当成原始分数", "把标准分数当成倍数")


@pytest.mark.parametrize("ideas", [(), IDEAS, ("", "", "")])
def test_valid_option_metadata(ideas):
    assert CheckItem(**RAW, misconceptions=ideas).misconceptions == ideas


@pytest.mark.parametrize("ideas", [("", "太少"), ("正确项不该有错因", "", "")])
def test_metadata_must_align_and_leave_the_key_empty(ideas):
    with pytest.raises(ValidationError):
        CheckItem(**RAW, misconceptions=ideas)


def test_missing_metadata_is_unknown_in_stored_items():
    assert CheckItem.model_validate(RAW).misconceptions == ()


def test_shuffle_keeps_each_options_idea_and_unknown_stays_unknown():
    original = CheckItem(**RAW, misconceptions=IDEAS)
    shuffled = _shuffled(original)
    assert dict(zip(shuffled.options, shuffled.misconceptions, strict=True)) == dict(
        zip(original.options, original.misconceptions, strict=True))
    assert shuffled.misconceptions[shuffled.answer] == ""
    assert _shuffled(CheckItem(**RAW)).misconceptions == ()


def test_producer_and_draft_roundtrip_preserve_metadata():
    item, flaws = judge_check(**RAW, misconceptions=IDEAS)
    assert item is not None and flaws == () and item.misconceptions == IDEAS
    draft = DraftOutline(sections=[DraftSection(id="q", heading="确认", role="check",
                                               check=DraftCheck(**RAW, misconceptions=IDEAS))])
    spec = zscore_spec()
    outline = to_outline(draft, spec, page_bands(spec, zscore_k()))
    assert outline.sections[0].check.misconceptions == IDEAS
    assert draft_of(outline).sections[0].check.misconceptions == IDEAS
    malformed = draft.model_copy(deep=True)
    malformed.sections[0].check.misconceptions = ("",)
    from evowiki.goals.guardrails import check_outline
    assert any("misconceptions" in v.message for v in check_outline(
        malformed, spec, page_bands(spec, zscore_k())))


def test_probe_and_review_sources_preserve_metadata():
    item = CheckItem(**RAW, misconceptions=IDEAS, verified=True)
    pick = CheckPick(intent="goal_use", node="z_score", name="标准分数", cell=item.cell)
    assert answered_question(pick, item).item().misconceptions == IDEAS
    section = OutlineSection(id="q", heading="确认", role=SectionRole.CHECK, check=item)
    outline = PageOutline(page_id="p", goal="标准分数", concepts=("z_score",),
                          targets=("z_score",), sections=(section,))
    assert sources_from_page(outline, {})[0].check.misconceptions == IDEAS
    before = check_out(section, None).model_dump(mode="json")
    assert "misconceptions" not in before
    assert not any(idea in str(before) for idea in IDEAS if idea)


def test_metadata_does_not_change_check_or_card_identity():
    original = CheckItem(**RAW)
    annotated = CheckItem(**RAW, misconceptions=IDEAS)
    assert check_key(original) == check_key(annotated)
    assert card_key("确认", "check", check=original) == card_key("确认", "check", check=annotated)
