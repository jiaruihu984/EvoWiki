"""A review card: a section's recall cue (mode "cue") or its verified check (mode "check"), named by
`review.card_id`. Feedback on a card goes to the assistant (fix_card / drop_card), whose tools and
executors find the card and check a new cue here."""

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from evowiki.belief.aspects import AspectKView
from evowiki.goals.contracts import OutlineSection, split_cell
from evowiki.goals.fold import Page
from evowiki.goals.guardrails import BAND_ZH
from evowiki.wikiapp.events import PageRecord
from evowiki.wikiapp.review import card_id
from evowiki.wikiapp.state import WikiState

# A cue that asks for a summary of the section, not one specific point (Matuschak / SuperMemo:
# one thing per card, a precise cue with one stable answer) is unusable.
SUMMARY_CUE_WORDS = ("讲的是什么", "讲了什么", "主要内容", "这一段", "这一节", "本段", "本节")
EVIDENCE_NOTES = 5                             # the latest answers / notes shown per cell
Mode = Literal["cue", "check"]
class _CheckOut(BaseModel):
    model_config = ConfigDict(extra="ignore")

    stem: str = ""
    options: list[str | int | float] = []
    answer: int = -1
    misconceptions: tuple[str, ...] = Field(default=(), description="每个错误选项对应的错误想法，简短写明；正确选项留空")


class Card:
    """A resolved, not hidden card of an organized page."""

    def __init__(self, rec: PageRecord, page: Page, section: OutlineSection, mode: Mode):
        self.rec, self.page, self.section, self.mode = rec, page, section, mode

    @property
    def cell(self) -> str:
        if self.mode == "check" and self.section.check is not None:
            return self.section.check.cell
        return self.section.cells[0] if self.section.cells else ""


def find_card(state: WikiState, cid: str) -> Card | None:
    """The card with this id over every organized, not trashed page (a cue card needs a cue and an
    answer, a check card a verified item); None when unknown or hidden."""
    if cid in state.hidden_cards:
        return None
    for pid in state.page_order:
        rec = state.pages[pid]
        page = rec.page
        if page is None or pid in state.trashed_pages:
            continue
        for s in page.outline.sections:
            t = page.texts.get(s.id)
            if (t is not None and t.cue.strip() and t.answer.strip()
                    and card_id(pid, s.id, "cue") == cid):
                return Card(rec, page, s, "cue")
            if s.check is not None and s.check.verified and card_id(pid, s.id, "check") == cid:
                return Card(rec, page, s, "check")
    return None


def cell_evidence(kv: AspectKView, cell: str) -> str:
    """What K already holds on one cell, for a prompt that asks the learner again (rule ASK): the
    band and his latest answers / notes on that cell (a note's display label when it has one)."""
    cid, _ = split_cell(cell)
    notes = [n.label or n.text for n in kv.note(cid) if n.cell == cell][-EVIDENCE_NOTES:]
    return (f"系统对他这一格的判断：{BAND_ZH[kv.cell(cell).band]}\n他在这一格上的作答和记录："
            + ("".join(f"\n- {x}" for x in notes) if notes else "（暂无）"))


def summary_cue(cue: str) -> bool:
    """A summary-style cue (「这一段讲的是什么」), not one specific point."""
    return any(w in cue for w in SUMMARY_CUE_WORDS)
