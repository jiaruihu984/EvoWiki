"""`same_page`: what is derived from the text (讲课, key sentences) is no edit, and an action made before
those were left out of the fingerprint can still be undone; a real edit is still refused."""

from datetime import UTC, datetime

from evowiki.agent.effects import payload_hash
from evowiki.goals.contracts import OutlineSection, PageOutline, SectionRole, SectionText
from evowiki.goals.fold import Lecture, LectureBeat, Page
from evowiki.goals.reading_annotations import KeyQuote, annotate
from evowiki.wikiapp.events import PageRecord
from evowiki.wikiapp.page_version import (
    matches_revision,
    page_fingerprint,
    revision_fingerprint,
    same_page,
)


def record(body="均值是中心。", keys=(), lecture=None) -> PageRecord:
    outline = PageOutline(page_id="p", goal="g", concepts=("c",), targets=("c",),
                          sections=(OutlineSection(id="s1", heading="均值", role=SectionRole.EXPLAIN),))
    text = SectionText(section_id="s1", body=body, cache_key="k",
                       reading_annotations=annotate("s1", "均值", body, [KeyQuote(quote=k) for k in keys]))
    return PageRecord(page_id="p", title="均值", goal="g", concepts=("c",), targets=("c",),
                      page=Page(outline=outline, states={}, texts={"s1": text}, lecture=lecture),
                      created_at=datetime(2026, 12, 23, tzinfo=UTC))


TALK = Lecture(text_version="v", beats=(LectureBeat(section="s1", say="看"),))


def test_a_talk_and_key_sentences_are_no_edit():
    plain, dressed = record(), record(keys=("均值是中心。",), lecture=TALK)
    assert page_fingerprint(plain) == page_fingerprint(dressed)
    assert revision_fingerprint(plain) == revision_fingerprint(dressed)
    assert page_fingerprint(plain) != page_fingerprint(record(body="中位数是中心。"))


def test_versions_stored_in_the_older_shapes_still_match():
    rec = record(keys=("均值是中心。",))
    whole = rec.page.model_dump(mode="json")
    with_talk_field = payload_hash(whole)
    del whole["lecture"]
    whole["texts"]["s1"]["reading_annotations"]["lecture"] = []
    oldest = payload_hash(whole)
    now = record(keys=("均值是中心。",), lecture=TALK)
    edited = record(body="中位数是中心。", keys=("中位数是中心。",))
    for version in (with_talk_field, oldest):
        assert same_page(now, version) and matches_revision(now, version)
        assert not same_page(edited, version)
