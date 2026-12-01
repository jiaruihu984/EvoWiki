"""The memory layer's shared contract (S3 imports it): where a remembered thing came from, what
it applies to, and the evidence that backs it. Shapes only; no I/O."""

from datetime import datetime
from typing import Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, model_validator

Provenance = Literal["explicit_current", "explicit_history", "observed", "inferred"]
ScopeType = Literal["global", "goal", "page", "concept"]
ItemKind = Literal["preference", "about_me", "decision", "open_question"]
ItemStatus = Literal["active", "superseded", "resolved"]   # decision / open_question only
Role = Literal["user", "assistant"]


class ForgetBusy(RuntimeError):
    """A DBOS workflow of what is being forgotten is still running or queued: deleting it now
    would let it write again. The request fails and is retried."""


class _M(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class EvidenceRef(_M):
    """Exactly one of a session message (with its session, its role, and optionally the verbatim
    quote of the learner's words in it) or a learning event."""

    message_id: str | None = None
    session_id: str | None = None
    role: Role | None = None
    quote: str | None = None
    event_id: str | None = None

    @model_validator(mode="after")
    def _one(self) -> "EvidenceRef":
        if (self.message_id is None) == (self.event_id is None):
            raise ValueError("evidence names exactly one of message_id / event_id")
        if self.message_id is not None and (self.role is None or self.session_id is None):
            raise ValueError("message evidence needs its session_id and role")
        if self.event_id is not None and (self.role or self.quote or self.session_id):
            raise ValueError("event evidence carries no role, quote or session")
        return self


class MemoryScope(_M):
    scope_type: ScopeType
    scope_id: str | None = None

    @model_validator(mode="after")
    def _id(self) -> "MemoryScope":
        if (self.scope_type == "global") != (self.scope_id is None):
            raise ValueError("global has no scope_id; goal / page / concept need one")
        return self


class PastTurn(_M):
    """One answered turn read back from the session log, whole."""

    session_id: str
    message_id: str
    at: AwareDatetime
    page_id: str | None
    user_text: str
    answer_text: str


MemoryConflictCategory = Literal["rule", "profile", "decision"]
# 聊天里说的 / 从对话里整理的 / 规则页手写的 / 档案里写的
MemoryConflictSource = Literal["chat", "consolidation", "rule_page", "profile"]


class MemoryConflictItemOut(BaseModel):
    """One entry of his memory library (what is in force for him): a rule of his (`rule`), a
    line he wrote in his profile (`profile`), a decision from a chat (`decision`).
    `id`: the spec item id / profile line key / memory item id.
    `where` / `where_kind`: what it is limited to — a rule's domain (`domain`, the bare name: 数学),
    a decision's page (`page`, its title), goal or concept (`goal` / `concept`, the id); both None
    for everything (a profile line too; its column is `section`). `origin_ref`:
    `<session>/<message>` of his words when known (`deleted:…` once that session was deleted:
    `origin_deleted`); `origin_title`: that conversation's title (None when deleted or unknown);
    `quote`: his words (or 「你说过「…」」)."""

    model_config = ConfigDict(frozen=True)

    id: str
    category: MemoryConflictCategory
    text: str
    date: datetime | None = None
    source: MemoryConflictSource
    where: str | None = None
    where_kind: Literal["domain", "page", "goal", "concept"] | None = None
    section: str | None = None
    origin_ref: str | None = None
    origin_title: str | None = None
    origin_deleted: bool = False
    quote: str | None = None


class MemoryConflictOut(BaseModel):
    conflict_id: str
    why: str
    detected_at: datetime
    items: list[MemoryConflictItemOut]
