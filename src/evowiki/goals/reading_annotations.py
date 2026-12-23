"""Exact, version-bound reading targets. Quotes are Markdown, not rendered-text guesses."""

import hashlib
import json
import logging
import re
from collections.abc import Callable, Sequence

from pydantic import BaseModel, ConfigDict, Field

log = logging.getLogger(__name__)



def text_fingerprint(heading: str, body: str) -> str:
    """One section's heading and body as stored (sha256 of their canonical JSON)."""
    text = json.dumps({"body": body, "heading": heading}, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(text.encode("utf-8")).hexdigest()

class KeyQuote(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    quote: str = Field(description="从正文逐字摘出的关键句（只按原文精确匹配，不要改写）")
    occurrence: int = Field(default=0, ge=0, description="原句在正文中第几次出现，从 0 开始")


class ReadingKey(KeyQuote):
    id: str


class ReadingAnnotations(BaseModel):
    model_config = ConfigDict(frozen=True)

    body_fingerprint: str
    keys: tuple[ReadingKey, ...] = ()


def _normalised(text: str) -> tuple[str, list[tuple[int, int]]]:
    """Collapse whitespace while retaining Python character offsets in the source."""
    chars: list[str] = []
    positions: list[tuple[int, int]] = []
    for match in re.finditer(r"\s+|\S", text):
        chars.append(" " if match.group().isspace() else match.group())
        positions.append(match.span())
    return "".join(chars), positions


def resolve_quote(body: str, key: KeyQuote) -> tuple[int, int] | None:
    """Resolve a zero-based occurrence after whitespace normalisation, never fuzzily."""
    needle = " ".join(key.quote.split())
    if not needle:
        return None
    text, positions = _normalised(body)
    start = -1
    for _ in range(key.occurrence + 1):
        start = text.find(needle, start + 1)
        if start < 0:
            return None
    return positions[start][0], positions[start + len(needle) - 1][1]


def annotate(section_id: str, heading: str, body: str, keys: Sequence[KeyQuote]) -> ReadingAnnotations:
    fingerprint = text_fingerprint(heading, body)
    resolved: dict[str, ReadingKey] = {}
    for index, key in enumerate(keys):
        span = resolve_quote(body, key)
        if span is None:
            log.warning("Reading key %d does not resolve in body %s; dropped", index, fingerprint)
            continue
        start, end = span
        identity = f"{section_id}:{fingerprint}:{start}:{end}"
        kid = "key-" + hashlib.sha256(identity.encode("utf-8")).hexdigest()[:24]
        resolved[kid] = ReadingKey(id=kid, quote=body[start:end], occurrence=key.occurrence)
    return ReadingAnnotations(body_fingerprint=fingerprint, keys=tuple(resolved.values()))


def current_keys(heading: str, body: str, annotations: ReadingAnnotations | None) -> list[ReadingKey]:
    if annotations is None or annotations.body_fingerprint != text_fingerprint(heading, body):
        return []
    return [key for key in annotations.keys if resolve_quote(body, key) is not None]


def rebind_annotations(section_id: str, heading: str, source: str, body: str, keys: Sequence[KeyQuote],
                       transform: Callable[[str], str]) -> ReadingAnnotations:
    """Map exact source spans through citation edits, even when two quotes become identical."""
    before = annotate(section_id, heading, source, keys)
    normalized, positions = _normalised(body)
    rebound = []
    for old in before.keys:
        span = resolve_quote(source, old)
        if span is None:
            continue
        quote = transform(old.quote).strip()
        if not quote:
            continue
        # Use the transformed prefix to identify this occurrence, never the nearest one.
        prefix = transform(source[:span[0]])
        start = len(prefix.rstrip())
        while start < len(body) and body[start].isspace():
            start += 1
        needle = " ".join(quote.split())
        occurrence = sum(positions[m.start()][0] < start
                         for m in re.finditer("(?=" + re.escape(needle) + ")", normalized))
        key = KeyQuote(quote=quote, occurrence=occurrence)
        resolved = resolve_quote(body, key)
        if resolved is not None and resolved[0] == start:
            rebound.append(key)
    return annotate(section_id, heading, body, rebound)
