"""Compare a page writer's material reads with parsed text. No I/O or rewrite scheduling."""

from collections.abc import Collection, Mapping, Sequence

from evowiki.goals.reading import UnitSpan
from evowiki.sources.config import PAGE_MARK_RE
from evowiki.sources.excerpts import SpanGone, _span_text, pages_of
from evowiki.sources.labels import lead, paragraphs
from evowiki.sources.models import SectionRow
from evowiki.sources.summary import text_hash
from evowiki.wikiapp.events import PageRecord, PageSource, SourceTextFingerprint


def digest(text: str) -> str:
    # swap_reads lays out the same page markers on new lines. Their surrounding whitespace
    # is not material text. Preserve internal whitespace (including indentation in code).
    parts = PAGE_MARK_RE.split(text.replace("\r\n", "\n"))
    return text_hash("\x00".join(part.strip() for part in parts))


def passage_text(text: str) -> str:
    """Retrieval chunks standardize paragraph separators. Compare their words in order."""
    return " ".join(text.split())


def _check_passage(fp: SourceTextFingerprint, text: str) -> SourceTextFingerprint:
    text = passage_text(text)
    pos = fp.char_from
    if pos + fp.char_count <= len(text) and digest(text[pos:pos + fp.char_count]) == fp.digest:
        return fp.model_copy(update={"changed": False})
    # An insertion before this passage can shift it. Accept only a full digest match,
    # and only one possible new location.
    found = None
    if not fp.anchor:
        return fp.model_copy(update={"changed": True})
    stop = len(text) - fp.char_count + len(fp.anchor)
    pos = text.find(fp.anchor)
    while 0 <= pos <= len(text) - fp.char_count:
        if digest(text[pos:pos + fp.char_count]) == fp.digest:
            if found is not None:
                return fp.model_copy(update={"changed": True})
            found = pos
        pos = text.find(fp.anchor, pos + 1, stop)
    return fp.model_copy(update={"changed": found is None,
                                 "char_from": fp.char_from if found is None else found})


def _check_read(fp: SourceTextFingerprint, sec: SectionRow) -> SourceTextFingerprint:
    if fp.kind == "passage":
        text = (sec.text if fp.page_from is None else
                pages_of([sec], [fp.page_from]).get(fp.page_from, ""))
        return _check_passage(fp, text if sec.read_by != "none" else "")
    span = UnitSpan(section_id=fp.section_id, para_from=fp.para_from, para_to=fp.para_to)
    try:
        text = _span_text(sec, span)
    except SpanGone:
        return fp.model_copy(update={"changed": True})
    parsed_digest = fp.parsed_digest
    if fp.kind == "summary":
        # Even a no-op OCR can drop and regenerate the cached summary.
        parsed = digest(text)
        if parsed_digest is not None and parsed == parsed_digest:
            return fp.model_copy(update={"changed": False})
        text = (sec.summary if span.whole else None) or lead(text)
        if digest(text) == fp.digest:
            parsed_digest = parsed
    elif fp.kind == "lead":
        text = lead(text)
    return fp.model_copy(update={"changed": digest(text) != fp.digest, "parsed_digest": parsed_digest})


def _check_section(fp: SourceTextFingerprint, sec: SectionRow) -> SourceTextFingerprint:
    result = _check_read(fp, sec)
    if not result.changed or not fp.anchor or fp.para_from is None or fp.para_to is None:
        return result
    # An insertion above a reading unit moves its paragraphs without changing what it read.
    # Its existing anchor locates candidates; only an exact fingerprint match can move it.
    width = fp.para_to - fp.para_from
    for para in paragraphs(sec.text, page=sec.page_from):
        if para.head.startswith(fp.anchor) and para.index != fp.para_from:
            moved = fp.model_copy(update={"para_from": para.index, "para_to": para.index + width})
            candidate = _check_read(moved, sec)
            if not candidate.changed:
                return candidate
    return result


def _locate(fp: SourceTextFingerprint, rows: Mapping[str, SectionRow]) -> SourceTextFingerprint:
    if fp.kind == "page_ocr":
        page = fp.page_from
        assert page is not None
        text = pages_of(list(rows.values()), [page]).get(page, "")
        if digest(passage_text(text)) == fp.parsed_digest:
            return fp.model_copy(update={"changed": False})
        return _check_passage(fp, text)
    if (sec := rows.get(fp.section_id)) is not None:
        return _check_section(fp, sec)
    # A rebuilt TOC can assign new ids to the same text. Rebind an unambiguous identical
    # read on the original physical pages so the next OCR patch finds its new section id.
    matches = []
    for sec in rows.values():
        if fp.page_from is not None and (sec.page_from is None or sec.page_from > fp.page_from):
            continue
        if fp.page_to is not None and (sec.page_to is None or sec.page_to < fp.page_to):
            continue
        match = _check_section(fp, sec)
        if not match.changed:
            matches.append(match.model_copy(update={"section_id": sec.section_id}))
    return matches[0] if len(matches) == 1 else fp.model_copy(update={"changed": True})


def compare(source: PageSource, rows: Mapping[str, SectionRow], *, title: str,
            changed: Collection[str] | None = None, keep_marks: bool = False) -> PageSource:
    """A hook only adds marks. A completed write compares its own fresh baseline from scratch."""
    prints = []
    for fp in source.fingerprints:
        if (keep_marks and fp.changed) or (changed is not None and fp.section_id is not None
                                           and fp.section_id not in changed):
            prints.append(fp)
            continue
        prints.append(_locate(fp, rows))
    marked_title = title if any(fp.changed for fp in prints) else None
    if tuple(prints) == source.fingerprints and marked_title == source.changed_title:
        return source
    return source.model_copy(update={"fingerprints": tuple(prints), "changed_title": marked_title})


def mark_changed(record: PageRecord, source_id: str, sections: Sequence[SectionRow],
                 changed: Collection[str] | None = None, *, title: str | None = None) -> PageRecord:
    rows = {s.section_id: s for s in sections}
    sources = tuple(compare(s, rows, title=title or s.title, changed=changed, keep_marks=True)
                    if s.source_id == source_id and s.fingerprints else s for s in record.sources)
    return record if sources == record.sources else record.model_copy(update={"sources": sources})


def changed_titles(record: PageRecord) -> list[str]:
    return list(dict.fromkeys(s.changed_title for s in record.sources if s.changed_title))


def for_written_sections(previous: Sequence[PageSource], used: Sequence[PageSource],
                         cited: Sequence[PageSource], written: Collection[str],
                         untouched: Collection[str]) -> tuple[PageSource, ...]:
    """Retain old baselines for surviving prose, including pinned sections. Sources can also
    survive solely to resolve existing citation marks after a rename."""
    out = {}
    for s in used:
        prints = tuple(f.model_copy(update={"sections": tuple(written)}) for f in s.fingerprints
                       if written)
        out[s.source_id, s.title] = s.model_copy(update={
            "fingerprints": prints, "changed_title": s.changed_title if prints else None})
    evidenced = {s.source_id for s in used if s.fingerprints and written}
    cited_keys = {(s.source_id, s.title) for s in cited}
    for old in previous:
        key = old.source_id, old.title
        prints = []
        for fp in old.fingerprints:
            remaining = tuple(sid for sid in fp.sections if sid in untouched)
            if fp.changed and old.source_id not in evidenced:
                # Replacing the outline or dropping its material links is not an acknowledgement
                # of the new text. Carry the unresolved read onto the replacement prose.
                rewritten = tuple(sid for sid in fp.sections if sid in written)
                remaining += rewritten or (() if remaining else tuple(written))
            if remaining:
                prints.append(fp.model_copy(update={"sections": remaining}))
        if not prints and key not in cited_keys:
            continue
        source = out.get(key, old.model_copy(update={"fingerprints": (), "changed_title": None}))
        # Multiple partial writes of identical material share one baseline.
        by_read = {}
        for fp in (*source.fingerprints, *prints):
            read = fp.model_copy(update={"sections": ()})
            by_read.setdefault(read, []).extend(fp.sections)
        out[key] = source.model_copy(update={
            "fingerprints": tuple(fp.model_copy(update={"sections": tuple(dict.fromkeys(ids))})
                                  for fp, ids in by_read.items()),
            "changed_title": source.changed_title or
                             (old.changed_title if any(fp.changed for fp in prints) else None)})
    return tuple(out.values())
