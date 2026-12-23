"""Page fingerprint: an action proposed against a page version must not overwrite a newer one."""

from collections.abc import Callable, Mapping, Sequence
from datetime import datetime
from typing import Any, Literal

from evowiki.agent.effects import payload_hash
from evowiki.goals.context import page_summary_of
from evowiki.goals.fold import Page
from evowiki.goals.page_fit import parse_page_card_summary
from evowiki.goals.reading_annotations import text_fingerprint
from evowiki.wikiapp.events import PageRecord, PageSummaryCard

ABSENT = "absent"


def summary_content_version(rec: PageRecord | None) -> str:
    """Deterministic fingerprint covering title + outline + section texts (excludes display-only
    state like folds/pins/checks so opening or collapsing a page does not invalidate its summary
    card, while title rename, hand-edit, partial revision, rewrite, or undo ALWAYS invalidates)."""
    if rec is None or rec.page is None:
        return ABSENT
    return payload_hash({
        "title": rec.title,
        "outline": rec.page.outline.model_dump(mode="json"),
        "texts": {
            k: v.model_dump(mode="json", include={"cue", "body"})
            for k, v in sorted(rec.page.texts.items())
        },
    })


def is_summary_card_valid(rec: PageRecord | None, *, trashed: bool = False) -> bool:
    if trashed or rec is None or rec.page is None or rec.summary_card is None:
        return False
    return rec.summary_card.content_version == summary_content_version(rec)


def effective_page_summary(rec: PageRecord | None, *, trashed: bool = False) -> str:
    """Return the semantic `summary_card.summary` when valid for the current title & content;
    otherwise deterministically fall back to `page_summary_of(rec.page)` with zero LLM calls."""
    if trashed or rec is None or rec.page is None:
        return ""
    if is_summary_card_valid(rec, trashed=trashed) and rec.summary_card is not None:
        return rec.summary_card.summary
    return page_summary_of(rec.page)


def page_card_fields(
    rec: PageRecord | None,
    *,
    written_for: str = "",
    trashed: bool = False,
) -> dict[str, Any]:
    """Extract structured 5-field `PageCard` attributes plus `summary` for `page_fit` coarse
    screening, falling back gracefully for legacy un-carded pages."""
    summary = effective_page_summary(rec, trashed=trashed)
    outline_headings: tuple[str, ...] = ()
    if rec is not None and rec.page is not None:
        outline_headings = tuple(
            s.heading.strip() for s in rec.page.outline.sections if s.heading.strip()
        )[:8]
    parsed = parse_page_card_summary(summary) if summary else {}
    return {
        "written_for": parsed.get("written_for") or written_for,
        "generality": parsed.get("generality", ""),
        "bound_object": parsed.get("bound_object", ""),
        "core_question": parsed.get("core_question", ""),
        "headings": parsed.get("headings") or outline_headings,
        "summary": summary,
    }


def backfill_page_summary(
    repo: Any,
    user_id: str,
    page_id: str,
    summarizer: Callable[[PageRecord], str],
    *,
    now: Callable[[], datetime],
    new_id: Callable[[str], str],
) -> PageSummaryCard | None:
    """Explicit, authorized single-shot summary backfill for a legacy/stale page.

    - If the page already has a valid `summary_card`, returns it immediately with ZERO LLM calls.
    - If missing/trashed/unwritten, returns None with ZERO LLM calls.
    - Otherwise generates ONCE outside the write lock and re-verifies `summary_content_version`
      and non-trashed state inside the commit transaction so concurrent edits or retries never
      commit a stale card or create two valid versions."""
    from evowiki.wikiapp.events import PageSaved, WikiEvent
    from evowiki.wikiapp.repo import Commit, WikiConflict

    snap = repo.load(user_id)
    if page_id in snap.state.trashed_pages:
        return None
    rec = snap.state.pages.get(page_id)
    if rec is None or rec.page is None or not rec.has_body:
        return None
    if is_summary_card_valid(rec):
        return rec.summary_card
    expected_version = summary_content_version(rec)
    raw = (summarizer(rec) or "").strip()
    if not raw:
        return None
    card = PageSummaryCard(
        summary=raw[:320],
        content_version=expected_version,
        covered_concepts=rec.concepts,
        section_count=len(rec.page.texts),
        generated_at=now(),
        source="backfill",
    )
    # Re-load after model call and verify version + non-trashed before optimistic-concurrency commit
    cur_snap = repo.load(user_id)
    if page_id in cur_snap.state.trashed_pages:
        return None
    cur_rec = cur_snap.state.pages.get(page_id)
    if cur_rec is None or cur_rec.page is None or not cur_rec.has_body:
        return None
    if is_summary_card_valid(cur_rec):
        return cur_rec.summary_card
    if summary_content_version(cur_rec) != expected_version:
        return None
    updated = cur_rec.model_copy(update={"summary_card": card})
    ev = WikiEvent(
        event_id=new_id("wev"),
        ts=card.generated_at,
        body=PageSaved(record=updated, action="summary_backfill"),
    )
    try:
        repo.commit(cur_snap, Commit(wiki=[ev]))
    except WikiConflict:
        return None
    return card


def page_fingerprint(rec: PageRecord | None) -> str:
    if rec is None or rec.page is None:
        return ABSENT
    return payload_hash(_content(rec.page))


def _content(page: Page) -> dict[str, Any]:
    """The page without what is derived from its text and comes and goes with no edit: the talk of
    讲课 and the key sentences of 「要点」."""
    data = page.model_dump(mode="json", exclude={"lecture"})
    for text in data["texts"].values():
        text.pop("reading_annotations", None)
    return data


def same_page(rec: PageRecord | None, version: str | None) -> bool:
    """Whether the page still is the one `version` (a `page_fingerprint`) was taken of. Rows written
    before hold a hash of the whole page, in one of two shapes: they stay undoable."""
    if version == page_fingerprint(rec):
        return True
    if rec is None or rec.page is None:
        return False
    whole = rec.page.model_dump(mode="json")
    if version == payload_hash({**whole, "lecture": None}):
        return True
    del whole["lecture"]                    # before 讲课 was kept on the page: beats per section
    for text in whole["texts"].values():
        if text.get("reading_annotations") is not None:
            text["reading_annotations"]["lecture"] = []
    return version == payload_hash(whole)


def revision_fingerprint(rec: PageRecord | None) -> str:
    """Source revisions depend on the outline, text and user locks, not K-derived display state."""
    if rec is None or rec.page is None:
        return ABSENT
    data = _content(rec.page)
    return payload_hash({"outline": data["outline"], "texts": data["texts"], "locks": _locks(rec.page)})


def _locks(page: Page) -> dict[str, Any]:
    return {sid: state.model_dump(mode="json") for sid, state in page.states.items()
            if state.pinned or state.fold_locked}


def _whole_revision(rec: PageRecord | None) -> str:
    """`revision_fingerprint` as rows written before hold it."""
    if rec is None or rec.page is None:
        return ABSENT
    return payload_hash({**rec.page.model_dump(mode="json", include={"outline", "texts"}), "locks": _locks(rec.page)})


def matches_revision(rec: PageRecord | None, version: str | None) -> bool:
    # Existing proposals and other revision producers still use the full page fingerprint.
    return version in (revision_fingerprint(rec), _whole_revision(rec)) or same_page(rec, version)


def revision_mismatch(
    rec: PageRecord | None,
    *,
    base_version: str,
    page_version: str | None = None,
    scope: Sequence[str] = (),
    section_versions: Mapping[str, str] | None = None,
    trashed: bool = False,
) -> Literal["gone", "locked", "stale"] | None:
    """Shared eligibility check for revision preview (`revise_out`) and execution (`PageReviseExecutor`)."""
    if rec is None or trashed:
        return "gone"
    if rec.page is None:
        return "stale"
    if scope and section_versions and all(sid in section_versions for sid in scope):
        if any(rec.page.state(sid).pinned for sid in scope):
            return "locked"
        if not all(section_fingerprint(rec, sid) == section_versions[sid] for sid in scope):
            return "stale"
        return None
    if page_version is not None and page_version != base_version:
        return "stale"
    if not matches_revision(rec, page_version or base_version):
        return "stale"
    return None


def page_text_fingerprint(rec: PageRecord | None) -> str:
    """What the page says: its title plus its sections' headings and texts. Opening a page, folds
    and K marks save the record without changing this, while renaming the page or editing any
    heading/body invalidates cached `PageFit` judgements."""
    page = rec.page if rec is not None else None
    if page is None:
        return ABSENT
    return payload_hash([
        rec.title,
        [[s.id, s.heading, t.body if (t := page.texts.get(s.id)) is not None else ""]
         for s in page.outline.sections],
    ])


def section_fingerprint(rec: PageRecord | None, section_id: str | None) -> str:
    """One section's heading and text: a change made for that section can still go onto the page
    after other sections changed, as long as this one is the same (re-anchoring)."""
    page = rec.page if rec is not None else None
    sec = next((s for s in page.outline.sections if s.id == section_id), None) if page else None
    if page is None or sec is None:
        return ABSENT
    text = page.texts.get(sec.id)
    return text_fingerprint(sec.heading, text.body if text is not None else "")
