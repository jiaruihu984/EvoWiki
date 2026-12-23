from datetime import datetime
from math import exp

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field

from evowiki.timeutil import days_between


class Belief(BaseModel):
    """Belief about one concept: Beta(alpha, beta) mastery + exponential forgetting."""

    model_config = ConfigDict(frozen=True)

    alpha: float = Field(gt=0.0)
    beta: float = Field(gt=0.0)
    stability: float = Field(gt=0.0)
    last_recall_ts: AwareDatetime | None
    evidence_count: int = 0

    @property
    def mastery(self) -> float:
        return self.alpha / (self.alpha + self.beta)

    def recall(self, now: datetime) -> float:
        if self.last_recall_ts is None:
            return 1.0
        dt = max(0.0, days_between(self.last_recall_ts, now))
        return exp(-dt / self.stability)
