"""Zero-LLM blocking contracts & single-batch entity disambiguation.

Pure `goals`-layer module (no `store`, `llm`, or `sources` imports):
- Blocking itself runs in `wikiapp/goal/disambig.py` with zero LLM calls.
- Only pending nodes with >= 1 blocking candidate enter `disambiguate_batch`, which executes
  at most ONE lightweight `planner` call for the whole batch and validates every returned
  `existing_id` strictly against both that node's candidate set and the live graph node set
  (deleted/hallucinated/cross-domain IDs fail closed to `"NEW"`).
"""

from __future__ import annotations

import json
from collections.abc import Collection, Sequence
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from evowiki.goals.language import Language, language_rule
from evowiki.goals.observe import JsonLLM

DISAMBIG_PURPOSE = "goals.disambiguate"
DISAMBIG_COSINE = 0.78
TOP_K_CANDIDATES = 3


class PendingNode(BaseModel):
    """A newly proposed concept/block waiting to be checked against existing graph nodes."""

    model_config = ConfigDict(frozen=True)

    key: str
    name: str
    definition: str = ""
    goal_context: str = ""


class CandidateNode(BaseModel):
    """One existing graph node surfaced by zero-LLM blocking."""

    model_config = ConfigDict(frozen=True)

    id: str
    name: str
    definition: str = ""
    goal_context: str = ""
    score: float = 0.0
    match_kind: Literal["exact_name", "bm25", "semantic"] = "exact_name"


class DisambigDecision(BaseModel):
    """Validated resolution for one pending node: either reuse an existing live node or create new."""

    model_config = ConfigDict(frozen=True)

    key: str
    action: Literal["reuse", "new"]
    existing_id: str | None = None
    reason: str = ""


class _RawDecision(BaseModel):
    model_config = ConfigDict(extra="ignore")

    key: str = ""
    decision: str = "NEW"
    reason: str = ""


class _DisambigBatchOut(BaseModel):
    model_config = ConfigDict(extra="ignore")

    decisions: list[_RawDecision] = Field(default_factory=list)


DISAMBIG_PROMPT = """你在为一个个人学习知识图谱做实体消歧。
下面给出本次规划拟新建的若干节点，以及每个节点在已有知识库中筛出的至多 3 个疑似撞车候选节点。

当前学习目标：「{goal}」

严格判定规则（防止跨目标同名劫持）：
1. 只有当拟新建节点与某个候选节点在**语义域、核心对象和知识范围**上确实是同一个知识点时，才返回该候选节点的 id（如 "c12"）。
2. 如果名字相同或相近，但语义域、学科或具体对象不同（例如「Java 并发锁」vs「数据库事务锁」、「斗鱼·繁殖」vs「黑壳虾·繁殖」），或者粒度明显不同（一个具体知识点 vs 一整个大模块），**必须返回 "NEW"**，绝不能错误合并。
3. 不确定时保守返回 "NEW"。
4. 每个 key 只能从它自己的候选 id 列表中选择，或返回 "NEW"，不要编造不存在的 id。

待判定的节点与候选：
{items_json}

只回复一个 JSON 对象：{{"decisions": [{{"key": "...", "decision": "<候选id或NEW>", "reason": "一句话理由"}}]}}
{language_rule}"""


def build_disambig_prompt(
    goal: str,
    items: Sequence[tuple[PendingNode, Sequence[CandidateNode]]],
    *,
    language: Language = "zh",
) -> str:
    payload = []
    for pending, cands in items:
        payload.append({
            "key": pending.key,
            "name": pending.name,
            "definition": pending.definition[:160],
            "goal_context": pending.goal_context[:120],
            "candidates": [
                {
                    "id": c.id,
                    "name": c.name,
                    "definition": c.definition[:160],
                    "goal_context": c.goal_context[:120],
                    "match_kind": c.match_kind,
                }
                for c in cands[:TOP_K_CANDIDATES]
            ],
        })
    return DISAMBIG_PROMPT.format(
        goal=goal,
        items_json=json.dumps(payload, ensure_ascii=False, indent=2),
        language_rule=language_rule(language),
    )


def disambiguate_batch(
    llm: JsonLLM,
    *,
    goal: str,
    items: Sequence[tuple[PendingNode, Sequence[CandidateNode]]],
    live_ids: Collection[str],
    language: Language = "zh",
) -> dict[str, DisambigDecision]:
    """Run ONE batched disambiguation call for pending nodes that have blocking candidates.

    - Empty `items` returns `{}` with ZERO LLM calls.
    - Every returned `existing_id` is strictly validated against BOTH that item's candidate ids
      AND `live_ids`. Unknown, deleted, or cross-item IDs fail closed to `action="new"`.
    """
    filtered = [(p, tuple(cands[:TOP_K_CANDIDATES])) for p, cands in items if cands]
    if not filtered:
        return {}

    live_set = set(live_ids)
    allowed_by_key = {p.key: {c.id for c in cands} for p, cands in filtered}
    prompt = build_disambig_prompt(goal, filtered, language=language)
    out = llm("generator", DISAMBIG_PURPOSE, prompt, _DisambigBatchOut)

    raw_by_key = {d.key.strip(): d for d in out.decisions if d.key and d.key.strip()}
    results: dict[str, DisambigDecision] = {}
    for pending, _ in filtered:
        raw = raw_by_key.get(pending.key)
        if raw is None:
            results[pending.key] = DisambigDecision(
                key=pending.key, action="new", reason="missing_decision_fallback_new",
            )
            continue
        choice = raw.decision.strip()
        if not choice or choice.upper() == "NEW":
            results[pending.key] = DisambigDecision(
                key=pending.key, action="new", reason=raw.reason.strip(),
            )
            continue
        if choice not in allowed_by_key[pending.key]:
            results[pending.key] = DisambigDecision(
                key=pending.key,
                action="new",
                reason=f"invalid_candidate_id_fallback_new:{choice}",
            )
            continue
        if choice not in live_set:
            results[pending.key] = DisambigDecision(
                key=pending.key,
                action="new",
                reason=f"stale_or_deleted_node_fallback_new:{choice}",
            )
            continue
        results[pending.key] = DisambigDecision(
            key=pending.key,
            action="reuse",
            existing_id=choice,
            reason=raw.reason.strip(),
        )
    return results
