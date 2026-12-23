from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from evowiki.goals.contracts import Aspect, Band

Changed = Literal["cached", "rewritten", "inserted", "folded", "unfolded"]  # 缓存/改了/新加/已折叠/已展开
IDK = -1                                                          # 「不知道」

ConflictKind = Literal["line_weak", "pinned_line_weak", "assumed_lost",
                       "uncovered_untaught", "uncovered_absent"]


class _In(BaseModel):
    model_config = ConfigDict(extra="forbid")


# ---- shared pieces ----
class CellOut(BaseModel):
    cell: str
    concept_id: str
    concept_name: str     # as the intake LLM named it
    aspect: Aspect
    band: Band
    declared: Literal["know", "dont"] | None = None


class ConflictOut(BaseModel):
    """One unresolved conflict, structured (one per cell)."""
    kind: ConflictKind
    section_id: str | None = None        # the related section (a pinned one-line section too); None if none
    cell: str | None = None


class ChangeOut(BaseModel):
    """What one action changed (section ids). `llm_calls` = LLM calls this request made."""
    __module__ = __package__  # Keep the original qualified OpenAPI component name.

    rewritten: list[str] = []
    inserted: list[str] = []
    moved: list[str] = []
    folded: list[str] = []
    unfolded: list[str] = []
    llm_calls: int = 0
    other_pages_stale: list[str] = []          # page ids now marked 待更新
    # conflicts: structured twin of unresolved_conflicts (K2)
    unresolved_conflicts: list[str] = []       # organizer lane messages, as-is
    conflicts: list[ConflictOut] = []          # same source as unresolved_conflicts, structured
    budget_exceeded: bool = False              # the piggybacked page update only folded (over budget, no LLM)


class CellChangeOut(BaseModel):
    model_config = ConfigDict(populate_by_name=True, serialize_by_alias=True)
    cell: str
    from_: Band = Field(alias="from")
    to: Band


class DiffNoteOut(BaseModel):                  # 「自你上次来」
    cell_changes: list[CellChangeOut] = []
    folded: list[str] = []
    unfolded: list[str] = []
    patched: list[str] = []                    # sections the open-time patch rewrote / inserted
