"""What a page's text was written from: the materials, and the passages of them the writer read
(`PageRecord.sources`; checked for changes by `wikiapp.source_freshness`)."""
from typing import Literal

from pydantic import BaseModel, ConfigDict

from evowiki.sources.config import PAGE_MARK_RE
from evowiki.sources.summary import text_hash


class _M(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


def digest(text: str) -> str:
    # swap_reads lays out the same page markers on new lines. Their surrounding whitespace
    # is not material text. Preserve internal whitespace (including indentation in code).
    parts = PAGE_MARK_RE.split(text.replace("\r\n", "\n"))
    return text_hash("\x00".join(part.strip() for part in parts))


def passage_text(text: str) -> str:
    """Retrieval chunks standardize paragraph separators. Compare their words in order."""
    return " ".join(text.split())



class SourceTextFingerprint(_M):
    """The text a writer saw and the wiki sections still based on that read."""

    section_id: str | None             # precise OCR reads the physical page across sections
    kind: Literal["text", "summary", "lead", "passage", "page_ocr"] = "text"
    char_from: int = 0
    char_count: int = 0
    anchor: str = ""                       # first words of an indexed paragraph span
    para_from: int | None = None
    para_to: int | None = None
    page_from: int | None = None
    page_to: int | None = None
    digest: str
    parsed_digest: str | None = None        # parsed body behind a generated summary
    sections: tuple[str, ...] = ()
    changed: bool = False


class PageSource(_M):
    """A material a page's current text was written from, with its title at that time: the
    page's citation marks name it by that title (a later rename still resolves through the id)."""

    source_id: str
    title: str
    page_offset: int | None = None               # PDF page − printed page then (citation check)
    fingerprints: tuple[SourceTextFingerprint, ...] = ()
    changed_title: str | None = None             # live title when OCR marked this material
