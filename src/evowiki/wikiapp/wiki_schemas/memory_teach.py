from typing import Annotated, Literal

from pydantic import AwareDatetime, BaseModel, Field, field_validator

from evowiki.goals.text import CUE_MAX
from evowiki.rules.events import DecisionVia
from evowiki.teach.contracts import (
    MAX_ITEM_TEXT,
    SUGGESTED_SPEC_ITEMS,
    Exemplar,
    RepParams,
    Signal,
    SpecItem,
    SpecScope,
)
from evowiki.wikiapp.events import SpecAction

from .common import _In
from .pages import PageOut

# ---- R1: teaching spec θ_rep,u (/wiki/teach) ----
# Every change below saves one whole new version (version = previous + 1). A user who never saved
# one reads the virtual v1 (default items + their old guidelines, `stored` false); their first
# change commits v1 (action "migrated") and then the change as v2. Each write takes an optional
# `?base_version=` query parameter: when it is not the current version → 409, nothing changed.
# Caps → 422 (3 exemplars, 500-character rule, 60-character domain, 60_000-character
# exemplar); an unknown item / exemplar / version → 404.

class RuleDecisionOut(BaseModel):
    """A user's decision in force on a rule no longer in the spec (个性化 · 管理偏好 「没采用和撤回的」):
    rejected = a pending / proposed rule not adopted, revoked = a rule the user removed."""

    decision_id: str
    rule_id: str
    text: str
    action: Literal["rejected", "revoked"]
    via: DecisionVia
    scope: str | None = None
    domain: str | None = None


class TeachSpecOut(BaseModel):
    version: int                               # 1 for the virtual v1
    stored: bool                               # False: nothing saved yet (virtual v1)
    items: list[SpecItem]                      # spec order (what the writers read, in order)
    exemplars: list[Exemplar]
    params: RepParams
    evidence: dict[str, str] = {}              # item id -> why it was adopted (feedback / proposal)
    decisions: list[RuleDecisionOut] = []      # rejected / revoked rules not in the spec, newest first
    max_items: int = SUGGESTED_SPEC_ITEMS      # a suggestion only: never enforced (no item count cap)
    max_exemplars: int = 3


class TeachVersionOut(BaseModel):
    version: int
    at: AwareDatetime
    action: SpecAction                         # migrated|edit|params|import|exemplar|restore|guideline|rsi|rsi_undo
    origin: str | None = None                  # import name / "v{n}" for a restore / proposal id
    n_items: int
    n_exemplars: int


class TeachVersionsOut(BaseModel):
    current: int                               # effective version (1 when nothing is stored)
    items: list[TeachVersionOut]               # oldest first; [] when nothing is stored


class SpecItemIn(_In):
    text: str = Field(min_length=1, max_length=MAX_ITEM_TEXT)
    scope: SpecScope = "any"
    domain: str | None = Field(default=None, max_length=60)      # None / blank = every domain

    @field_validator("text")
    @classmethod
    def _not_blank(cls, v: str) -> str:
        if not v.strip():
            raise ValueError("规则不能为空")
        return v


class SpecItemPatchIn(_In):
    """Only the fields sent change; `"domain": null` clears the domain, leaving it out keeps it."""

    text: str | None = Field(default=None, min_length=1, max_length=MAX_ITEM_TEXT)
    scope: SpecScope | None = None
    domain: str | None = Field(default=None, max_length=60)

    @field_validator("text")
    @classmethod
    def _not_blank(cls, v: str | None) -> str | None:
        if v is not None and not v.strip():
            raise ValueError("规则不能为空")
        return v


class WikiPageExemplarIn(_In):
    """The server snapshots the organized page (title + each section's heading / cue / body)."""

    kind: Literal["wiki_page"]
    ref: str = Field(min_length=1, max_length=400)              # page id


class VaultNoteExemplarIn(_In):
    """A vault note the plugin uploaded as a snapshot."""

    kind: Literal["vault_note"]
    ref: str = Field(min_length=1, max_length=400)              # vault-relative path
    title: str = Field(min_length=1, max_length=200)
    text: str = Field(min_length=1, max_length=60_000)


ExemplarIn = Annotated[WikiPageExemplarIn | VaultNoteExemplarIn, Field(discriminator="kind")]


# ---- R1: feedback signals ----
# Page feedback (body `teach.contracts.PageFeedbackIn`) and hand edits each record one signal and a
# usage record (「整页反馈」 / 「改了笔记」). Unknown page → 404; a section_id not in the page's outline
# → 422; an empty page feedback (no chip, blank text) → 422.
# GET /wiki/teach/signals: the user's signals paged by COMMIT order (stored signals by wiki_event
# seq, assistant selections by the assistant store's insertion order — never by `at`, which can be
# older than a signal committed later). `after` = the opaque, URL-safe cursor ("w{seq}.a{pos}",
# only [A-Za-z0-9.-]) of an earlier response; a signal committed after that response is returned
# from its cursor even if its `at` is older. Items within one page are sorted by (at, signal_id).
# `cursor` is always set (continue / poll from it); `next` = the same cursor while more signals are
# waiting, None once both sources are exhausted. A cursor belongs to its `kinds` filter. limit
# 1..500 (default 200); kinds = comma-separated SignalKind values. Bad cursor / unknown kind → 422.
MAX_NOTE_SUMMARY = 2000
DEFAULT_SIGNAL_LIMIT = 200
MAX_SIGNAL_LIMIT = 500


class HandEditSectionIn(_In):
    """One section the user changed in his note. `body`: the text as everything reads it; `note_body`:
    the same text as he typed it, the note shows this. `heading` / `cue` / `folded`: only when he changed
    them."""

    section_id: str = Field(min_length=1)
    body: str = Field(min_length=1)
    note_body: str = Field(min_length=1)
    heading: str | None = Field(default=None, min_length=1)
    cue: str | None = Field(default=None, max_length=CUE_MAX)
    folded: bool | None = None
    fingerprint: str | None = None       # SectionOut.fingerprint of the copy the note was written from


class HandEditRemovedIn(_In):
    section_id: str = Field(min_length=1)
    fingerprint: str = Field(min_length=1)


class HandEditIn(_In):
    """What the user did in the page's note (plugin side): the sections he changed, those he deleted,
    and a short summary of it (the `note_edit` signal's text)."""

    sections: list[HandEditSectionIn] = []  # noqa: RUF012 - Pydantic copies list defaults
    removed: list[HandEditRemovedIn] = []  # noqa: RUF012 - Pydantic copies list defaults
    summary: str = Field(min_length=1, max_length=MAX_NOTE_SUMMARY)


class HandEditOut(BaseModel):
    """The page after a hand edit or its undo. `edit_id`: the edit, None when nothing changed."""

    edit_id: str | None = None
    page: "PageOut"


class SignalCreatedOut(BaseModel):
    signal_id: str


class SignalsOut(BaseModel):
    items: list[Signal]                        # this page, sorted by (at, signal_id)
    cursor: str                                # always: `after` to continue / poll from here
    next: str | None = None                    # = cursor while more are waiting; None at the end
