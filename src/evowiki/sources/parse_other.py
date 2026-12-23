"""Parsers for everything that is not a PDF: Office files (docx / xlsx via MarkItDown, pptx via python-pptx), markdown / plain
text, web pages (trafilatura) and images. Office / md / txt / web pages are text taken straight
from the file, so a short page is simply short: the char-density judge (`unreadable`) is for PDF
pages only. These parsers mark EMPTY pages (picture-only slide, image-only docx, images) as
read_by="none" themselves."""

import re
import zipfile
from io import BytesIO

from evowiki.sources.models import SourceKind
from evowiki.sources.parsed import OutlineEntry, PageText, ParsedDoc, ParseError

MSG_BROKEN = "无法打开该文件，可能已损坏"
MSG_EMPTY = "文件中没有可读取的文字"
MSG_URL_UNREADABLE = "无法打开该网址，请粘贴正文"
MSG_UNPACKS_TOO_BIG = "文件解压后过大，无法读取"

# An Office file is a zip; its parsers inflate every part in memory. A real 50 MB deck or workbook unpacks to well
# under these (pictures are stored compressed); a zip bomb does not. zipfile never inflates a part past the size its
# header states, so checking the headers bounds what the parsers can inflate.
MAX_UNPACKED_BYTES = 1024 * 1024 * 1024
MAX_ZIP_ENTRIES = 20_000

_HEADING = re.compile(r"^ {0,3}(#{1,6})[ \t]+")
_FENCE_OPEN = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")
_FENCE_CLOSE = re.compile(r"^ {0,3}(`{3,}|~{3,})[ \t]*$")
_IMAGE_MD = re.compile(r"!\[[^\]]*\]\([^)]*\)")
_SHEET = re.compile(r"^## (.+?)\s*$", re.MULTILINE)
_EXT = {"docx": ".docx", "xlsx": ".xlsx"}


class MarkdownFence:
    """Tracks CommonMark fenced code block state across lines (shared by parser and TOC)."""

    def __init__(self) -> None:
        self._char: str | None = None
        self._len: int = 0

    def feed(self, line: str) -> bool:
        """Advance state with `line`. Returns True when `line` is inside a fenced code block
        (including its opening and closing fence lines)."""
        if self._char is None:
            m = _FENCE_OPEN.match(line)
            if m is None:
                return False
            marker, info = m.group(1), m.group(2)
            # CommonMark: backtick fence info strings cannot contain backticks.
            if marker[0] == "`" and "`" in info:
                return False
            self._char = marker[0]
            self._len = len(marker)
            return True
        m = _FENCE_CLOSE.match(line)
        if m is not None and m.group(1)[0] == self._char and len(m.group(1)) >= self._len:
            self._char = None
            self._len = 0
        return True


def match_heading(line: str) -> tuple[int, str] | None:
    """Parse an ATX Markdown heading line -> (depth, title), or None."""
    m = _HEADING.match(line)
    if m is None:
        return None
    # Check the optional closing run separately. Matching overlapping whitespace
    # groups against the entire line can take quadratic time on long pasted lines.
    title = line[m.end():].rstrip(" \t")
    before_hashes = title.rstrip("#")
    if not before_hashes:
        return None
    if len(before_hashes) < len(title) and before_hashes[-1] in " \t":
        title = before_hashes
    title = title.strip()
    return (len(m.group(1)) - 1, title) if title else None


def headings(text: str) -> tuple[OutlineEntry, ...]:
    """`#` headings outside code fences; depth = level - 1; no page number."""
    out: list[OutlineEntry] = []
    fence = MarkdownFence()
    for line in text.splitlines():
        if fence.feed(line):
            continue
        if (parsed := match_heading(line)) is not None:
            depth, title = parsed
            out.append(OutlineEntry(title, depth, None))
    return tuple(out)


def _title(text: str, title_hint: str | None) -> str:
    if title_hint:
        return title_hint
    for line in text.splitlines():
        if line.strip():
            return line.strip().lstrip("#").strip()[:40]
    return ""


MSG_BAD_TEXT = "无法打开该文件（可能已损坏）"
_BAD_RATIO = 0.05


def decode_text(data: bytes) -> str:
    if b"\0" in data:
        raise ParseError(MSG_BAD_TEXT)
    for enc in ("utf-8-sig", "gb18030"):
        try:
            text = data.decode(enc)
            break
        except UnicodeDecodeError:
            continue
    else:
        raise ParseError(MSG_BAD_TEXT)
    chars = [c for c in text if not c.isspace()]
    bad = sum(1 for c in chars if c == chr(0xFFFD) or ord(c) < 32 or 0xE000 <= ord(c) <= 0xF8FF)
    if chars and bad / len(chars) > _BAD_RATIO:
        raise ParseError(MSG_BAD_TEXT)
    return text


_SITE_TAIL = r"\s+[-–—|·_]\s+\S"


def parse_plain(text: str, kind: SourceKind, *, title_hint: str | None,
                markdown: bool | None = None) -> ParsedDoc:
    """md / txt / pasted text: one page. Markdown keeps its headings inline; `markdown=False`
    makes `#` lines ordinary text (plain text served by a URL)."""
    if not text.strip():
        raise ParseError(MSG_EMPTY)
    md = kind in ("md", "url", "docx") if markdown is None else markdown
    text = text.strip("\r\n") if md else text.strip()
    outline = headings(text) if md else ()
    first = outline[0].title if outline else None
    title = title_hint or first or _title(text, None)
    return ParsedDoc(kind=kind, title=title, pages=(PageText(1, text, "text"),),
                     outline=outline, headings_inline=md)


def check_office_zip(data: bytes) -> None:
    """Refuses an Office file whose parts unpack to more than MAX_UNPACKED_BYTES or that has more than MAX_ZIP_ENTRIES
    parts; a file that is not a zip is left to the parser (which reports it as broken)."""
    try:
        with zipfile.ZipFile(BytesIO(data)) as z:
            infos = z.infolist()
    except (zipfile.BadZipFile, ValueError):
        return
    if len(infos) > MAX_ZIP_ENTRIES or sum(i.file_size for i in infos) > MAX_UNPACKED_BYTES:
        raise ParseError(MSG_UNPACKS_TOO_BIG)


def _markitdown(kind: str, data: bytes) -> str:
    from markitdown import MarkItDown
    check_office_zip(data)
    try:
        return MarkItDown().convert_stream(BytesIO(data), file_extension=_EXT[kind]).markdown
    except Exception as e:                      # corrupt zip, bad XML, missing extra ...
        raise ParseError(MSG_BROKEN) from e


def _parse_xlsx(md: str, title_hint: str) -> ParsedDoc:
    md = md.strip()
    if not md:
        raise ParseError(MSG_EMPTY)
    outline = tuple(OutlineEntry(m.group(1), 0, None) for m in _SHEET.finditer(md))
    return ParsedDoc("xlsx", title_hint, (PageText(1, md, "text"),), outline, False)


def parse_office(kind: SourceKind, data: bytes, *, title_hint: str) -> ParsedDoc:
    if kind == "pptx":
        from evowiki.sources.parse_pptx import parse_pptx
        return parse_pptx(data, title_hint=title_hint)[0]
    md = _markitdown(kind, data)
    if kind == "xlsx":
        return _parse_xlsx(md, title_hint)
    clean = _IMAGE_MD.sub("", md)
    if not clean.strip():                                         # image-only or empty document
        reason = "image" if _IMAGE_MD.search(md) else "no_text"
        return ParsedDoc("docx", title_hint, (PageText(1, "", "none", reason),), (), True)
    doc = parse_plain(clean, "docx", title_hint=None)    # docx: headings in the text
    outline = doc.outline
    return ParsedDoc("docx", outline[0].title if outline else title_hint, doc.pages, outline,
                     True)


def parse_image(title_hint: str) -> ParsedDoc:
    page = PageText(1, "", "none", "image")
    return ParsedDoc("image", title_hint, (page,), (), False)


def parse_html(html: str, *, url: str) -> ParsedDoc:
    """Main text of a web page as markdown; navigation and footers are dropped."""
    import trafilatura
    try:
        text = trafilatura.extract(html, output_format="markdown", include_tables=True) or ""
        meta = trafilatura.extract_metadata(html) if text.strip() else None
    except Exception as e:                      # lxml / trafilatura internals
        raise ParseError(MSG_URL_UNREADABLE) from e
    if not text.strip():
        raise ParseError(MSG_EMPTY)
    doc = parse_plain(text, "url", title_hint=None)
    title = (meta.title if meta is not None and meta.title else None) or doc.title or url
    if doc.outline and re.match(_SITE_TAIL, title.removeprefix(doc.outline[0].title)):
        title = doc.outline[0].title       # 「行列式 - 维基百科，自由的百科全书」: the page, not the site
    return ParsedDoc("url", title, doc.pages, doc.outline, True)
