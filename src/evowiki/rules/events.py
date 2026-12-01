"""The user decisions that record a teaching rule's provenance."""

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from evowiki.teach.contracts import SpecScope
from evowiki.teach.rule_authority import DecisionAction


class _M(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


DecisionVia = Literal["ui", "chat", "ledger_undo", "ledger_reject", "profile"]


class RuleDecided(_M):
    """A user's decision on a teaching rule (rule provenance contract §1.2). Only user actions write
    it; RSI's own rollbacks and gate refusals never do. `rule_id` stays after the rule is gone;
    `rule_rev` is the content version decided on; `text_key` = `teach.textsim.normalize(text)`;
    `scope` / `domain` bound the decision (one rejection never becomes a ban on a whole topic).
    rejected: a proposal or pending rule refused · revoked: a rule in force removed by the user ·
    reaccepted: the user re-added / re-said / restored / confirmed a rule (an earlier rejection or
    revocation of it no longer holds) · taken_over: the user made an RSI rule their own (「设为我的
    规则」, decision 2: origin unchanged, authority user)."""

    type: Literal["rule_decided"] = "rule_decided"
    decision_id: str
    rule_id: str
    rule_rev: int = Field(default=1, ge=1)
    text: str = Field(min_length=1, max_length=2000)
    text_key: str
    scope: SpecScope = "any"
    domain: str | None = None
    action: DecisionAction
    actor: Literal["user"] = "user"
    via: DecisionVia
    ref: str | None = Field(default=None, max_length=400)
    reason: str | None = Field(default=None, max_length=600)
