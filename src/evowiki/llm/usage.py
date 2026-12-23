"""Usage accounting contract. Every model call — plain JSON calls and the
assistant's tool-calling turns — reports here, and checks the budget here before it starts.

Lane G implements a persistent meter and wires it into `Gateway.call`; lane F1's tool-calling
path must call the same meter. The account never enters `LLMRequest` (that would change every
input hash and break recorded replays); it travels as a separate argument."""

from typing import Literal, Protocol

from pydantic import BaseModel, ConfigDict, Field

PurposeGroup = Literal[
    "page", "assistant", "planner", "vision",
    "curator", "diagnostic", "review", "other", "proactive", "rsi",
]
# The six roles a user picks a model and reasoning level for (设置 · 模型): assistant answers,
# path planning, page writing, image viewing, background work (materials, diagnosis, review,
# compaction, memory, the Bot's own calls) and the RSI improver. Every purpose group maps to one.
# Batch-selection contract: `POST /assistant/model` with `area="all"` configures all
# `NON_VISION_AREAS` (`assistant`, `planner`, `page`, `background`, `rsi`), and also sets
# `vision` when the selected model supports `vision=true` in `llm.catalog`.
Area = Literal["assistant", "planner", "page", "vision", "background", "rsi"]
AREAS: tuple[Area, ...] = ("assistant", "planner", "page", "vision", "background", "rsi")
NON_VISION_AREAS: tuple[Area, ...] = ("assistant", "planner", "page", "background", "rsi")
_DIRECT_AREAS = frozenset({"assistant", "planner", "page", "vision", "rsi"})


def area_of(group: PurposeGroup) -> Area:
    return group if group in _DIRECT_AREAS else "background"  # type: ignore[return-value]


class Account(BaseModel):
    model_config = ConfigDict(frozen=True)

    user_id: str = Field(min_length=1)
    group: PurposeGroup


class ModelUnavailableError(ValueError):
    """The user's chosen (or the default) model is not among the configured ones: removed, its
    provider's key missing or rejected so its models could not be listed, or no price. Retrying
    with the same model cannot help; the client offers 切换模型."""


class BudgetExceededError(RuntimeError):
    """Raised by `UsageMeter.check` before any provider call. Callers fail closed: no silent
    downgrade to a cheaper model, no partial retry."""

    def __init__(self, account: Account, period: Literal["day", "month", "page"], limit_usd: float,
                 resets: str = ""):
        self.account, self.period, self.limit_usd = account, period, limit_usd
        self.error_code = "budget_exceeded"
        self.public_message = {
            "day": "Today's spending reached the ${limit} limit. This action was not completed. You can raise the limit in settings.",
            "month": "This month's spending reached the ${limit} limit. This action was not completed. You can raise the limit in settings.",
            "page": "Spending on this page reached the ${limit} limit. This action was not completed. You can raise the limit in settings.",
        }[period]
        self.params = {"period": period, "limit": f"{limit_usd:.2f}"}
        self.resets = resets            # 「明日 0 点恢复」, in the user's time; the meter knows it
        super().__init__(self.line("这次没有完成"))

    def line(self, outcome: str) -> str:
        """What the learner reads: which limit, how much, what did not happen, how it recovers."""
        name = {"day": "今日", "month": "本月", "page": "本页"}[self.period]
        head = f"{name}花费已达上限 ${self.limit_usd:.2f}，{outcome}。"
        return f"{head}{self.resets}，也可在设置中调高上限。" if self.resets else f"{head}可在设置中调高上限。"


class BillingUsageRecord(BaseModel):
    model_config = ConfigDict(frozen=True)

    provider: str
    model: str
    input_tokens: int = Field(ge=0)     # billed at the full input rate (uncached remainder)
    output_tokens: int = Field(ge=0)
    cache_read_tokens: int = Field(default=0, ge=0)     # prompt-cache read
    cache_write_tokens: int = Field(default=0, ge=0)    # prompt-cache write (5-minute + 1-hour)
    cost_usd: float | None = None       # None when the price table has no entry
    call_id: str | None = None          # the llm_call it paid for (None: a failed call)


Usage = UsageRecord = BillingUsageRecord


class UsageMeter(Protocol):
    def check(self, account: Account) -> None: ...

    def record(self, account: Account, purpose: str, usage: Usage, *, replayed: bool) -> None: ...


class NullMeter:
    """Default: no budget, nothing recorded (tests, offline tools)."""

    def check(self, account: Account) -> None:
        return None

    def record(self, account: Account, purpose: str, usage: Usage, *, replayed: bool) -> None:
        return None
