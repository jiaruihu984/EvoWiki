"""Usage accounting and failure handling for LLM calls."""

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from threading import Lock

from pydantic import BaseModel

from evowiki.contracts.intake import IntakeError
from evowiki.llm.budget import JobBudget
from evowiki.llm.chat import ChatRequest, ChatTurn
from evowiki.llm.gateway import (
    Gateway,
    LLMParseError,
    MissingRecordingError,
    ProviderOutputError,
    ProviderUnavailableError,
)
from evowiki.llm.models import LLMCall, LLMRequest, Role
from evowiki.llm.providers.base import ProviderRejectedError
from evowiki.llm.usage import Account, Area, BudgetExceededError, PurposeGroup, area_of
from evowiki.runtime.deadline import DeadlineExceeded


class LLMUnavailable(RuntimeError):
    """No Gateway is configured (503 「请切换模型重试」)."""


class LLMFailed(RuntimeError):
    """An LLM call was made but failed (502 「模型调用失败」): bad output, no recording, deadline,
    an intake the model got wrong. Raised by the routes, never inside CountingGateway (the
    organizer's retry loop catches LLMParseError itself)."""


LLM_FAILED_DETAIL = "模型调用失败"
LLM_FAILURES: tuple[type[BaseException], ...] = (
    LLMParseError, ProviderOutputError, MissingRecordingError, DeadlineExceeded, IntakeError)
# A provider that rejected the request (HTTP 401/402/403: bad key, insufficient balance) is
# "unavailable" too, but never retryable.
LLM_UNAVAILABLE: tuple[type[BaseException], ...] = (ProviderUnavailableError,
                                                    ProviderRejectedError)
PROVIDER_REJECTED_DETAIL = "模型服务拒绝了请求（例如余额不足或配置无效）"


def retryable(exc: BaseException) -> bool:
    """Whether the user can usefully retry a failure shown as `llm_unavailable`."""
    return not isinstance(exc, ProviderRejectedError)
# The user's spending limit is reached (checked before any provider call): 429 / SSE
# `budget_exceeded`, not retryable; a call that hits it fails like any LLM failure.
LLM_BUDGET: tuple[type[BaseException], ...] = (BudgetExceededError,)


PURPOSE_GROUPS: dict[str, PurposeGroup] = {
    # Planner (path planning, intake/decompose, reading units, page fit, graph grouping, disambig)
    "goals.intake": "planner",
    "goals.enter": "planner",
    "goals.path": "planner",
    "goals.disambiguate": "planner",
    "goals.reading.unit": "planner",
    "goals.page_fit": "planner",
    "goals.page_fit.coarse": "planner",
    "goals.page_fit.prefetch": "planner",
    "graph.group_naming": "planner",
    # Vision (explicit image viewing & OCR)
    "source.vision": "vision",
    # Page writing & visual generation
    "deep.compose": "page",
    "deep.write": "page",
    "deep.scene": "page",
    "deep.visual": "page",
    "deep.visual.recheck": "page",
    "wiki.feedback_understand": "page",
    # Assistant conversation
    "assistant.turn": "assistant",
    # Background: curation / memory / compaction
    "assistant.compact": "curator",
    "reading.lecture": "page",
    "reading.keys": "curator",
    "goals.page_fit.backfill": "curator",
    # Background: diagnostic & repair
    "goals.reading.repair": "diagnostic",
    "goals.rough_typed": "diagnostic",
    "goals.check_typed": "diagnostic",
    # Background: review
    "review.card_stale": "review",
    "review.followup_check": "review",
    # Background: materials & rule/profile judges
    "sources.toc": "other",
    "sources.summary": "other",
    "sources.match": "other",
    "sources.glossary": "other",
    "sources.exam": "other",
    "sources.exam_attach": "other",
    "teach.rule_conflict": "other",
    # RSI
    "rsi.experience.digest": "rsi",
}
# Exact-match overrides for hooks and staged G3/G4/G5 purposes (checked before prefix rules
# so e.g. deep.visual.look -> vision takes precedence over deep.* -> page).
_SYSTEM_PURPOSE_GROUPS: dict[str, PurposeGroup] = {
    "assistant.vision": "vision",
    "deep.visual.look": "vision",
    "memory.autodream": "curator",
    "hook.deep.before_write": "page",
    "hook.deep.after_write": "page",
    "hook.assistant.before_answer": "assistant",
}
RSI_H_PREFIX = "rsi.h."         # harness RSI: group "rsi"
PURPOSE_PREFIX_GROUPS: tuple[tuple[str, PurposeGroup], ...] = (
    (RSI_H_PREFIX, "rsi"),
    ("forge.", "rsi"),
    ("deep.", "page"),
)


def purpose_group(purpose: str) -> PurposeGroup:
    """Usage group of an LLM call's purpose: exact matches take precedence over prefix rules;
    anything unlisted falls back to "other"."""
    exact = _SYSTEM_PURPOSE_GROUPS.get(purpose) or PURPOSE_GROUPS.get(purpose)
    if exact is not None:
        return exact
    for prefix, grp in PURPOSE_PREFIX_GROUPS:
        if purpose.startswith(prefix):
            return grp
    return "other"


def purpose_area(purpose: str) -> Area:
    """Effective 6-role Area for `purpose`."""
    return area_of(purpose_group(purpose))


class CountingGateway:
    """Wraps a Gateway; counts logical calls. Passed wherever goals/wiki take a Gateway.
    A call answered from the Gateway's log still counts; a section-cache hit never reaches it.

    When the Gateway has usage control, every call carries Account(user_id, group of the
    purpose), so it is metered and routed to its tier; a metered Gateway without a user_id
    fails closed (ValueError) rather than running unmetered. Without usage control no account
    is passed and nothing changes."""

    def __init__(self, gateway: Gateway, user_id: str | None = None):
        self.inner = gateway
        self.user_id = user_id
        self._scope = ContextVar("budgeted_gateway", default=None)
        self.calls = 0
        self.cost = 0.0          # what the calls through here cost (the organizer, the domain pick, ...)
        self._lock = Lock()      # sections are written concurrently

    def _count(self) -> None:
        with self._lock:
            self.calls += 1

    @property
    def config(self):
        return self.inner.config

    @contextmanager
    def budgeted(self, budget: JobBudget) -> Iterator["CountingGateway"]:
        """Within the block the calls through here are metered by the job's budget too
        (`Gateway.with_budget`); the counters go on as before. One job's gateway: a run makes
        its own (`require`)."""
        child = CountingGateway(self.inner.with_budget(budget), self.user_id)
        # Older callers enter the context and keep calling the parent in this context.
        token = self._scope.set(child)
        try:
            yield child
        finally:
            self._scope.reset(token)
            with self._lock:
                self.calls += child.calls
                self.cost += child.cost

    def _spent(self, out: tuple) -> tuple:
        with self._lock:
            self.cost += out[1].cost or 0.0
        return out

    def refuse(self, call: LLMCall) -> None:
        self.inner.refuse(call)

    def call[T: BaseModel](self, role: Role, request: LLMRequest,
                           schema: type[T]) -> tuple[T, LLMCall]:
        if (child := self._scope.get()) is not None:
            return child.call(role, request, schema)
        metered = self._metered(request)
        self._count()
        return self._spent(self.inner.call(role, request, schema, **metered))

    def converse(self, role: Role, request: ChatRequest) -> tuple[ChatTurn, LLMCall]:
        """One tool-calling turn, counted and metered as `call` is."""
        if (child := self._scope.get()) is not None:
            return child.converse(role, request)
        metered = self._metered(request)
        self._count()
        return self._spent(self.inner.converse(role, request, **metered))

    def _metered(self, request: LLMRequest | ChatRequest) -> dict[str, Account]:
        if not self.inner.metered:
            return {}
        if not self.user_id:
            raise ValueError(f"metered gateway but no user for {request.purpose}; "
                             "pass user_id to CountingGateway")
        return {"account": Account(user_id=self.user_id, group=purpose_group(request.purpose))}
