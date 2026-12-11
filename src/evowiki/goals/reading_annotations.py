"""Exact, version-bound reading targets. Quotes are Markdown, not rendered-text guesses."""

import hashlib
import json
import logging
import re
from collections.abc import Callable, Sequence
from typing import Literal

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


class LectureBeat(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    id: str
    kind: Literal["board", "narration"] = Field(description="写页面时填 narration（board 由系统生成）")
    target_ids: list[str] = Field(description="引用的讲课目标 id（write_section 返回的）")
    narration: str = Field(default="", description="简短讲课旁白，独立可读")
    ink: Literal["dot", "line", "box", "hl", "none"] = "none"
    keep: bool = False


class LectureTarget(ReadingKey):
    kind: Literal["heading", "math", "figure", "definition"]


class ReadingAnnotations(BaseModel):
    model_config = ConfigDict(frozen=True)

    body_fingerprint: str
    keys: tuple[ReadingKey, ...] = ()
    lecture: tuple[LectureBeat, ...] = ()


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


def annotate(section_id: str, heading: str, body: str, keys: Sequence[KeyQuote],
             lecture: Sequence[LectureBeat] = ()) -> ReadingAnnotations:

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
    targets = {k.id for k in resolved.values()} | {t.id for t in block_targets(body)}
    valid = []
    for beat in lecture:
        if beat.kind != "narration" or not beat.target_ids or not set(beat.target_ids) <= targets:
            log.warning("Lecture beat %s has unresolved targets; dropped", beat.id)
        else:
            valid.append(beat)
    return ReadingAnnotations(body_fingerprint=fingerprint, keys=tuple(resolved.values()), lecture=tuple(valid))


def current_keys(heading: str, body: str, annotations: ReadingAnnotations | None) -> list[ReadingKey]:

    if annotations is None or annotations.body_fingerprint != text_fingerprint(heading, body):
        return []
    return [key for key in annotations.keys if resolve_quote(body, key) is not None]


def block_targets(body: str) -> list[LectureTarget]:
    """Anchors are exact Markdown blocks, content hash + zero-based repeated occurrence.

    Fenced code is excluded. MathJax targets are whole display formulas; Obsidian
    definition callouts and Markdown figures are whole blocks, never formula terms.
    """
    lines = body.splitlines(keepends=True)
    targets: list[LectureTarget] = []
    fence: tuple[str, int] | None = None
    figure_start: int | None = None
    i = 0
    while i < len(lines):
        line = lines[i]
        marker = re.match(r"^\s*(`{3,}|~{3,})", line)
        if marker:
            run = marker[1]
            if fence is None:
                fence = (run[0], len(run))
                figure_start = i if re.match(r"^\s*`{3,}evowiki-image\s*$", line) else None
            elif run[0] == fence[0] and len(run) >= fence[1]:
                if figure_start is not None:
                    quote = "".join(lines[figure_start:i + 1]).strip()
                    occurrence = sum(t.quote == quote for t in targets)
                    identity = f"{quote}:{occurrence}"
                    targets.append(LectureTarget(
                        id="block-" + hashlib.sha256(identity.encode("utf-8")).hexdigest()[:24],
                        quote=quote, occurrence=occurrence, kind="figure"))
                    figure_start = None
                fence = None
            i += 1
            continue
        if fence:
            i += 1
            continue
        start = i
        kind = None
        if re.match(r"^\s*#{1,6}\s+", line):
            kind = "heading"
        elif re.match(r"^\s*\$\$", line):
            kind = "math"
            if not re.search(r"\$\$.+\$\$", line):
                i += 1
                while i < len(lines) and "$$" not in lines[i]:
                    i += 1
                if i == len(lines):
                    break
        elif re.match(r"^\s*>\s*\[!(?:definition|theorem|lemma|proposition|corollary|axiom)\]", line, re.IGNORECASE):
            kind = "definition"
            while i + 1 < len(lines) and re.match(r"^\s*>", lines[i + 1]):
                i += 1
        elif re.match(r"^\s*(?:!\[[^\]]*\]\([^\n]+\)|!\[\[[^\n]+\]\]|\{\{image:[^{}\s]+\}\})\s*$", line):
            kind = "figure"
        if kind:
            quote = "".join(lines[start:i + 1]).strip()
            offset = sum(map(len, lines[:start])) + len(lines[start]) - len(lines[start].lstrip())
            needle = " ".join(quote.split())
            normalized, positions = _normalised(body)
            occurrence = sum(1 for m in re.finditer(re.escape(needle), normalized)
                             if positions[m.start()][0] < offset)
            identity = f"{quote}:{occurrence}"
            targets.append(LectureTarget(id="block-" + hashlib.sha256(identity.encode("utf-8")).hexdigest()[:24],
                                         quote=quote, occurrence=occurrence, kind=kind))
        i += 1
    return targets


def current_lecture(section_id: str, heading: str, body: str, annotations: ReadingAnnotations | None
                    ) -> tuple[list[LectureBeat], list[LectureTarget]]:
    """Boards in source order; after each board come the model's narrations whose targets are all shown."""

    if annotations is None or annotations.body_fingerprint != text_fingerprint(heading, body):
        return [], []
    keys = current_keys(heading, body, annotations)
    targets = block_targets(body)
    ordered = sorted([*keys, *targets], key=lambda k: resolve_quote(body, k) or (len(body), len(body)))
    beats: list[LectureBeat] = []
    allowed = {k.id for k in ordered}
    pending = []
    for beat in annotations.lecture:
        if beat.kind == "narration" and beat.target_ids and set(beat.target_ids) <= allowed:
            pending.append(beat)
        else:
            log.warning("Lecture beat %s has unresolved targets; dropped", beat.id)
    revealed = {t.id for t in targets if t.kind == "heading"}
    nested: dict[str, list[str]] = {}
    for target in targets:
        if target.kind == "definition":
            start, end = resolve_quote(body, target)
            nested[target.id] = [k.id for k in keys if (span := resolve_quote(body, k)) is not None
                                 and start <= span[0] and span[1] <= end]
    for target in ordered:
        if target.id in revealed:
            continue
        ids = [target.id, *nested.get(target.id, ())]
        beats.append(LectureBeat(id="board-" + target.id, kind="board", target_ids=ids))
        revealed.update(ids)
        ready = [b for b in pending if set(b.target_ids) <= revealed]
        beats.extend(ready)
        pending = [b for b in pending if b not in ready]
    return beats, targets


def annotate_transformed(section_id: str, heading: str, source: str, body: str,
                         keys: Sequence[KeyQuote], lecture: Sequence[LectureBeat],
                         expand: Callable[[str], str] | None = None) -> ReadingAnnotations:
    """Rebind targets across the writer's known placeholder expansion, never a reader edit.

    Only exact unchanged quotes with unchanged occurrence counts survive. The saved
    annotations are fingerprinted against the final body, including expanded assets.
    """
    before = annotate(section_id, heading, source, keys)
    after = annotate(section_id, heading, body, keys)
    old_targets = [*before.keys, *block_targets(source)]
    new_targets = [*after.keys, *block_targets(body)]
    old_text = " ".join(source.split())
    new_text = " ".join(body.split())
    mapping: dict[str, str] = {}
    for old in old_targets:
        quote = expand(old.quote).strip() if expand else old.quote
        needle = " ".join(old.quote.split())
        expanded_needle = " ".join(quote.split())
        if not expanded_needle or old_text.count(needle) != new_text.count(expanded_needle):
            continue
        match = next((t for t in new_targets if t.quote == quote and t.occurrence == old.occurrence), None)
        if match:
            mapping[old.id] = match.id
    rebound = []
    for beat in lecture:
        if not beat.target_ids or any(t not in mapping for t in beat.target_ids):
            log.warning("Lecture beat %s changed during body expansion; dropped", beat.id)
            continue
        rebound.append(beat.model_copy(update={"target_ids": [mapping[t] for t in beat.target_ids]}))
    return annotate(section_id, heading, body, keys, rebound)
