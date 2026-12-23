"""The profile note: its sections, its text, and the learner's edits of it.

Each thing is kept in ONE place (「你是谁、你想要什么，在档案里; 以后怎么教你，
在规则里; 你会什么，在 K 里」). The profile stores only *owned* lines of 我是谁 and 想学什么
(`STORED`): what he typed there, and the facts the assistant wrote down from his own words
(`add_fact`). Every other section is a view the server derives (`profile.derive`): 怎么学比较好 is
his teaching rules (the spec), 已经会的 is K, 学到哪了 / 还不会的 are progress and K. The note shows
owned lines after the derived ones.

His edit wins (`merge_edit`): a line he added or changed in a stored section becomes owned; a
line he typed into a view goes to that view's store (`Edit.added`: 怎么学比较好 → a rule,
已经会的 → a self-report in K; the service does both); a line typed under 学到哪了 / 还不会的 or a
heading of his own is kept under 我是谁 (like text before the first heading). A derived line he
deleted is dropped and stays hidden while the server still derives it, and deleting a line of 怎么学比较好
revokes that rule, of 已经会的 takes back what he said in K (`Edit.removed`, `known.retraction`). Only a line that left the note counts as
deleted: moved under another heading it stays what it was, and a rule's text is never his line of
another section. A note without a single line (an empty file, a template of bare headings) says
nothing. `sent` remembers the derived lines of the copy last written to the vault, so a line derived
after that copy is never read as one he deleted.

Every copy has a version (`note_version`, the hash of its text), and a save names the copy it was
based on (`base`). Only a save based on the copy the server last handed out can retract: `sent` and
`sent_owned` describe that copy and no other. Any other save (another window, a note restored from
elsewhere, a client that names no base) fails closed: it adds his lines, deletes nothing and reports
what the note lacks (`Edit.kept`), so both sides stay."""

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field

from pydantic import BaseModel, ConfigDict, Field

WHO = "我是谁"                 # who he is, what he did, his non-concept skills (会用 Excel)
WANT = "想学什么"
HOW = "怎么学比较好"            # his teaching rules (`guidelines.said_rules`): a view of the spec
WHERE = "学到哪了"
KNOWN = "已经会的"              # what K holds he knows: a view of K
GAPS = "还不会的"

SECTIONS: tuple[str, ...] = (WHO, WANT, HOW, WHERE, KNOWN, GAPS)
EN_HEADINGS = dict(zip(SECTIONS, ("About me", "What I want to learn", "How I learn best",
                                    "My progress", "What I know", "What I need to learn"), strict=True))
_HEADINGS = {**{s: s for s in SECTIONS}, **{v: k for k, v in EN_HEADINGS.items()}}
_LINE_REF = re.compile(r"^<!--evowiki:derived ([a-f0-9]{16}) ([a-f0-9]{16})-->$")
# the sections the profile stores lines of; a fact from the chat may go only here
FACT_SECTIONS: tuple[str, ...] = (WHO, WANT)
STORED = FACT_SECTIONS
# views whose typed lines go to their own store (the service writes them, `Edit`)
VIEWS: tuple[str, ...] = (HOW, KNOWN)

Lines = Mapping[str, Sequence[str]]

_HEADING = re.compile(r"^##\s+(.+?)\s*#*\s*$")
_BULLET = re.compile(r"^\s*(?:[-*+]|\d+[.)])\s+(?:\[[ xX]\]\s+)?")


class FactMeta(BaseModel):
    """Where a fact the assistant wrote down came from (memory contract `Provenance`): his words
    in this message (explicit_current), in an earlier one he confirmed (explicit_history), or
    inferred and confirmed by him. `origin_ref`: `<session>/<message>` of the words (or
    `deleted:…` once that session was deleted); `evidence`: 「你说过「…」」 (redacted with the
    session). Only facts from the chat carry it; a line he typed into the note has none."""

    model_config = ConfigDict(frozen=True)

    provenance: str
    origin_ref: str | None = None
    evidence: str | None = None
    action_id: str | None = None        # the ledger row that wrote it


class Profile(BaseModel):
    model_config = ConfigDict(frozen=True)

    owned: dict[str, tuple[str, ...]] = Field(default_factory=dict)
    dropped: dict[str, tuple[str, ...]] = Field(default_factory=dict)
    sent: dict[str, tuple[str, ...]] = Field(default_factory=dict)
    # line_key(section, line) -> where that owned line came from (facts from the chat only)
    fact_meta: dict[str, FactMeta] = Field(default_factory=dict)
    # his 已经会的 lines of the last save that K did not take, each with why (`known.unmatched`):
    # shown in the note until he changes them, never in a prompt, never in K
    unmatched: tuple[str, ...] = ()
    # the owned lines and the version of the copy last handed out (`with_sent`)
    sent_owned: dict[str, tuple[str, ...]] = Field(default_factory=dict)
    version: str = ""


def line_key(section: str, line: str) -> str:
    """The key of one owned line: its section and a hash of its text."""
    import hashlib
    h = hashlib.sha256(" ".join(line.split()).encode("utf-8")).hexdigest()[:12]
    return f"{section}:{h}"


def note_version(text: str) -> str:
    """The version of one copy of the note."""
    import hashlib
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


def _norm(line: str) -> str:
    return " ".join(line.split())


def owned_lines(profile: Profile) -> dict[str, tuple[str, ...]]:
    """His stored lines: only those of `STORED` (an old profile's lines of other sections are not
    read; no migration)."""
    return {s: v for s, v in profile.owned.items() if s in STORED and v}


def shown(profile: Profile, derived: Lines) -> dict[str, tuple[str, ...]]:
    """Every section's lines as the note shows them: derived (minus the dropped), then owned."""
    own_all = owned_lines(profile)
    out: dict[str, tuple[str, ...]] = {}
    for s in SECTIONS:
        drop = set(profile.dropped.get(s, ()))
        own = own_all.get(s, ())
        lines = [d for d in derived.get(s, ()) if d not in drop and d not in own]
        out[s] = tuple(dict.fromkeys([*lines, *own]))
    return out


def render(sections: Lines) -> str:
    """The note's text: one `## heading` per section, a bullet per line (empty sections keep their
    heading, so he can write under it)."""
    blocks = []
    for name, lines in sections.items():
        body = "\n".join(f"- {line}" for line in lines)
        blocks.append(f"## {name}\n{body}" if body else f"## {name}")
    return "\n\n".join(blocks) + "\n"


def parse(text: str, *, canonical: Mapping[str, str] | None = None) -> dict[str, tuple[str, ...]]:
    """The note's sections as he left them. Text before the first heading is his and goes to
    我是谁; a line is a bullet's text or any other non-empty line; frontmatter is skipped."""
    out: dict[str, list[str]] = {}
    current = WHO
    pending = None
    body = text
    if body.startswith("---\n"):
        end = body.find("\n---", 4)
        body = body[end + 4:] if end >= 0 else body
    fence = None
    for raw in body.splitlines():
        marker = raw.lstrip()[:3]
        if marker in ("```", "~~~"):
            if fence is None:
                fence = marker
            elif fence == marker:
                fence = None
        if ref := _LINE_REF.fullmatch(raw.strip()):
            pending = ref
            continue
        m = None if fence else _HEADING.match(raw)
        if m:
            pending = None
            heading = m.group(1).strip()
            current = _HEADINGS.get(heading, heading)
            out.setdefault(current, [])
            continue
        if not fence and raw.lstrip().startswith("#"):
            continue
        line = _norm(_BULLET.sub("", raw))
        if pending is not None and line:
            if canonical is not None and note_version(line) == pending[2]:
                # An expired system line never becomes an asserted user fact.
                line = canonical.get(pending[1], "")
            pending = None
        if line.startswith("<!--") and line.endswith("-->"):
            continue
        if line:
            out.setdefault(current, []).append(line)
    return {k: tuple(dict.fromkeys(v)) for k, v in out.items()}


@dataclass(frozen=True)
class Edit:
    """What one save of the note did. `profile`: the new profile (owned lines of `STORED` only).
    `added`: per view (`VIEWS`), the lines he typed there (怎么学比较好 → new rules, 已经会的 →
    self-reports); `removed`: 怎么学比较好's derived lines he deleted (rules to revoke); `kept`: his
    rules and owned lines a save that may not retract left out of the note (they stay)."""

    profile: Profile
    added: dict[str, tuple[str, ...]] = field(default_factory=dict)
    removed: dict[str, tuple[str, ...]] = field(default_factory=dict)
    kept: tuple[str, ...] = ()
