"""ACE incremental Delta Playbook for `H1.*` guidance rules & `FailedMutation` ledger.

Layer `contracts` (pure Pydantic models + deterministic transformations):
- Upgrades `H1.*` guidance from whole-block string overwrite to atomic `RuleItem` entries.
- Legacy plain-text H1 guidance migrates conservatively with `source="user"` unless explicitly
  attributed to `"system"` or `"rsi"`, ensuring RSI can never silently overwrite user-written rules.
- `apply_deltas` enforces code-level protection: RSI (`actor="rsi"`) cannot `update` or `deprecate`
  any item with `source == "user"`.
- `selective_rollback_h1` reverts only RSI-applied changes while preserving all subsequent user edits.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Collection, Mapping, Sequence
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

RuleSource = Literal["system", "user", "rsi"]
RuleStatus = Literal["active", "deprecated"]
DeltaOpKind = Literal["add", "update", "deprecate"]
FailedStage = Literal["L0_static", "L1_probe", "L2_canary", "user_rejected"]

MAX_RULE_TEXT = 240
_BULLET_PREFIX = re.compile(r"^\s*(?:[-*•·]|\d+[.)、])\s+")


class H1RuleError(ValueError):
    """Raised when an H1 DeltaOp violates ownership, schema, or bulk-overwrite invariants."""


class RuleItem(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    rule_id: str = Field(min_length=1, max_length=64)
    scope: str = Field(min_length=1, max_length=120)
    text: str = Field(min_length=1, max_length=MAX_RULE_TEXT)
    status: RuleStatus = "active"
    source: RuleSource = "user"
    evidence_ids: tuple[str, ...] = ()

    @field_validator("text")
    @classmethod
    def _clean_text(cls, v: str) -> str:
        t = v.strip()
        if not t:
            raise ValueError("rule text cannot be empty")
        if "⟦" in t or "⟧" in t:
            raise ValueError("rule text cannot contain guidance markers ⟦ or ⟧")
        return t


class DeltaOp(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    op: DeltaOpKind
    scope: str = Field(min_length=1, max_length=120)
    rule_id: str | None = None
    text: str | None = None
    reason: str = Field(min_length=1, max_length=400)
    evidence_ids: tuple[str, ...] = ()

    @field_validator("text")
    @classmethod
    def _validate_text(cls, v: str | None) -> str | None:
        if v is None:
            return None
        t = v.strip()
        if not t:
            raise ValueError("delta text cannot be empty")
        if len(t) > MAX_RULE_TEXT:
            raise ValueError(f"delta text exceeds {MAX_RULE_TEXT} chars")
        if "⟦" in t or "⟧" in t:
            raise ValueError("delta text cannot contain guidance markers ⟦ or ⟧")
        return t


class FailedMutation(BaseModel):
    """Redacted-only ledger entry recording a failed RSI attempt so the improver does not
    repeat the same dead-end direction with rephrased wording."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    mutation_id: str = Field(min_length=1, max_length=80)
    scope: str = Field(min_length=1, max_length=120)
    summary: str = Field(min_length=1, max_length=240)
    failed_stage: FailedStage
    why: str = Field(min_length=1, max_length=400)
    created_at: datetime


def _chunk_text(text: str, limit: int = MAX_RULE_TEXT) -> list[str]:
    clean = " ".join(text.split()).strip()
    if not clean:
        return []
    out: list[str] = []
    while len(clean) > limit:
        cut = clean.rfind("。", 0, limit)
        if cut < limit // 2:
            cut = clean.rfind(" ", 0, limit)
        if cut < limit // 3:
            cut = limit
        else:
            cut += 1
        out.append(clean[:cut].strip())
        clean = clean[cut:].strip()
    if clean:
        out.append(clean)
    return out


def migrate_legacy_h1(
    scope: str,
    legacy_text: str,
    *,
    source: RuleSource | None = None,
) -> tuple[RuleItem, ...]:
    """Migrate a legacy plain-text `H1.*` block into atomic `RuleItem`s without data loss.

    When `source` is unknown (`None`), conservatively defaults to `"user"` so unattributed
    user-edited rules are protected from automated RSI modification.
    """
    effective_source: RuleSource = source if source is not None else "user"
    raw = (legacy_text or "").replace("⟦", "(").replace("⟧", ")").strip()
    if not raw:
        return ()

    segments: list[str] = []
    for line in raw.splitlines():
        cleaned = _BULLET_PREFIX.sub("", line).strip()
        if cleaned:
            segments.extend(_chunk_text(cleaned, MAX_RULE_TEXT))

    items: list[RuleItem] = []
    for idx, seg in enumerate(segments, 1):
        items.append(RuleItem(
            rule_id=f"r_legacy_{idx:02d}",
            scope=scope,
            text=seg,
            status="active",
            source=effective_source,
        ))
    return tuple(items)


def apply_deltas(
    items: Sequence[RuleItem],
    deltas: Sequence[DeltaOp],
    *,
    actor: RuleSource = "rsi",
    next_id: Callable[[], str] | None = None,
) -> tuple[RuleItem, ...]:
    """Apply incremental `DeltaOp`s atomically with hard protection for `source == 'user'` items.

    - `actor == 'rsi'` is strictly forbidden from updating or deprecating any `source == 'user'`
      item (raises `H1RuleError`).
    - Rejects missing `rule_id`, unknown `rule_id`, `scope` mismatch, or empty `text`.
    - Returns the complete updated immutable tuple (or raises before mutating caller data).
    """
    if not deltas:
        return tuple(items)

    working = list(items)
    by_id = {it.rule_id: i for i, it in enumerate(working)}
    seq = len(working)

    def _alloc_id(scope: str) -> str:
        nonlocal seq
        if next_id is not None:
            cand = next_id()
            if cand not in by_id:
                return cand
        slug = re.sub(r"[^a-zA-Z0-9]+", "_", scope).strip("_").lower()[:20] or "rule"
        while True:
            seq += 1
            cand = f"r_{slug}_{seq:02d}"
            if cand not in by_id:
                return cand

    for op in deltas:
        if op.op == "add":
            if not op.text:
                raise H1RuleError("add 操作必须提供非空 text")
            rid = op.rule_id.strip() if op.rule_id else _alloc_id(op.scope)
            if rid in by_id:
                raise H1RuleError(f"rule_id 已存在，不能重复 add：{rid}")
            new_item = RuleItem(
                rule_id=rid,
                scope=op.scope,
                text=op.text,
                status="active",
                source=actor,
                evidence_ids=op.evidence_ids,
            )
            by_id[rid] = len(working)
            working.append(new_item)
        elif op.op in ("update", "deprecate"):
            if not op.rule_id:
                raise H1RuleError(f"{op.op} 操作必须提供 rule_id")
            idx = by_id.get(op.rule_id)
            if idx is None:
                raise H1RuleError(f"找不到要修改的规则条目：{op.rule_id}")
            target = working[idx]
            if target.scope != op.scope:
                raise H1RuleError(f"规则 {op.rule_id} 属于 {target.scope}，与 {op.scope} 不匹配")
            if actor == "rsi" and target.source == "user":
                raise H1RuleError(
                    f"规则 {op.rule_id} 由用户编写（source=user），RSI 禁止修改或废弃"
                )
            if op.op == "update":
                if not op.text:
                    raise H1RuleError("update 操作必须提供非空 text")
                working[idx] = target.model_copy(update={
                    "text": op.text,
                    "status": "active",
                    "evidence_ids": tuple(dict.fromkeys((*target.evidence_ids, *op.evidence_ids))),
                })
            else:
                working[idx] = target.model_copy(update={
                    "status": "deprecated",
                    "evidence_ids": tuple(dict.fromkeys((*target.evidence_ids, *op.evidence_ids))),
                })
        else:
            raise H1RuleError(f"不支持的 DeltaOp：{op.op}")

    return tuple(working)


def selective_rollback_h1(
    current_items: Sequence[RuleItem],
    *,
    applied_rule_ids: Collection[str],
    before_by_id: Mapping[str, RuleItem],
) -> tuple[RuleItem, ...]:
    """Roll back ONLY RSI changes in `applied_rule_ids` while preserving ALL later user edits.

    - If a rule in `applied_rule_ids` was added by RSI (not in `before_by_id`) and is STILL
      `source != 'user'`, remove it.
    - If a rule in `applied_rule_ids` existed before (`in before_by_id`) and was NOT later taken
      over by a user (`source != 'user'`), restore its `before_by_id` snapshot.
    - Any rule added or edited by `source == 'user'` after the RSI change is kept intact!
    """
    applied_set = set(applied_rule_ids)
    out: list[RuleItem] = []
    seen: set[str] = set()
    for it in current_items:
        if it.rule_id not in applied_set:
            out.append(it)
            seen.add(it.rule_id)
            continue
        if it.source == "user":
            # Later user edit/ownership always wins over RSI rollback
            out.append(it)
            seen.add(it.rule_id)
            continue
        prev = before_by_id.get(it.rule_id)
        if prev is not None:
            out.append(prev)
            seen.add(it.rule_id)
        # else: was newly added by RSI -> omit (rolled back)
    # Restore any pre-existing rule that was deleted externally if needed
    for rid, prev in before_by_id.items():
        if rid in applied_set and rid not in seen:
            out.append(prev)
    return tuple(out)


def render_h1(items: Sequence[RuleItem]) -> str:
    """Render active `RuleItem`s into prompt-ready guidance text."""
    lines = [f"- {it.text}" for it in items if it.status == "active"]
    return "\n".join(lines)


def parse_h1_value(scope: str, value: object, *, default_source: RuleSource = "user") -> tuple[RuleItem, ...]:
    """Parse either a legacy string or a structured `list[dict | RuleItem]` into `RuleItem`s."""
    if isinstance(value, str):
        return migrate_legacy_h1(scope, value, source=default_source)
    if isinstance(value, (list, tuple)):
        return tuple(
            it if isinstance(it, RuleItem) else RuleItem.model_validate(it)
            for it in value
        )
    raise H1RuleError(f"{scope} 必须是旧版文本或 RuleItem 列表")
