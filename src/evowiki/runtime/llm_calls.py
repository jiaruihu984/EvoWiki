"""Usage accounting and failure handling for LLM calls."""

from collections.abc import Iterator
from contextlib import contextmanager
from threading import Lock

from pydantic import BaseModel

from evowiki.contracts.intake import IntakeError
from evowiki.llm.budget import JobBudget
from evowiki.llm.gateway import (
    Gateway,
    LLMParseError,
    MissingRecordingError,
    ProviderOutputError,
    ProviderUnavailableError,
)
from evowiki.llm.models import LLMCall, LLMRequest, Role
from evowiki.llm.providers import ProviderRejectedError
from evowiki.llm.usage import Account, BudgetExceededError, PurposeGroup
from evowiki.runtime.deadline import DeadlineExceeded


class LLMUnavailable(RuntimeError):
    """No Gateway is configured (D16: 503 「请切换模型重试」)."""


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
    "goals.path": "page", "wiki.feedback_understand": "page", "reading.keys": "page",
    "graph.group_naming": "curator",
    "goals.intake": "diagnostic", "goals.enter": "diagnostic",
    "goals.reading.unit": "diagnostic", "goals.reading.repair": "diagnostic",
    "goals.page_fit": "diagnostic", "goals.rough_typed": "diagnostic", "review.card_stale": "review",
    "review.card_rewrite": "review", "review.followup_check": "review",
    "sources.toc": "other", "sources.summary": "other", "sources.match": "other",
    "sources.glossary": "other", "sources.exam": "other",
    "sources.exam_attach": "other", "profile.fact_judge": "other"}
RSI_H_PREFIX = "rsi.h."         # harness RSI (design 2026-10-21 §13): group "rsi"


def purpose_group(purpose: str) -> PurposeGroup:
    """Usage group of a wiki call's purpose; anything unlisted is "other". The harness round's
    own calls (`rsi.h.*`: the improver, the judge) are "rsi"."""
    if purpose.startswith(RSI_H_PREFIX):
        return "rsi"
    return PURPOSE_GROUPS.get(purpose, "other")


class CountingGateway:
    """Wraps a Gateway; counts logical calls (D4). Passed wherever goals/wiki take a Gateway.
    A call answered from the Gateway's log still counts; a section-cache hit never reaches it.

    When the Gateway has usage control, every call carries Account(user_id, group of the
    purpose), so it is metered and routed to its tier; a metered Gateway without a user_id
    fails closed (ValueError) rather than running unmetered. Without usage control no account
    is passed and nothing changes."""

    def __init__(self, gateway: Gateway, user_id: str | None = None):
        self.inner = gateway
        self.user_id = user_id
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
        inner = self.inner
        self.inner = inner.with_budget(budget)
        try:
            yield self
        finally:
            self.inner = inner

    def _spent(self, out: tuple) -> tuple:
        with self._lock:
            self.cost += out[1].cost or 0.0
        return out

    def refuse(self, call: LLMCall) -> None:
        self.inner.refuse(call)

    def call[T: BaseModel](self, role: Role, request: LLMRequest,
                           schema: type[T]) -> tuple[T, LLMCall]:
        if not self.inner.metered:
            self._count()
            return self._spent(self.inner.call(role, request, schema))
        if not self.user_id:
            raise ValueError(f"metered gateway but no user for {request.purpose}; "
                             "pass user_id to CountingGateway")
        account = Account(user_id=self.user_id, group=purpose_group(request.purpose))
        self._count()
        return self._spent(self.inner.call(role, request, schema, account=account))
