"""Anti-Clippy signal classification, quiet RSI inbox delivery, 7-day badge cooldown, and
permanent per-`failure_class` mute."""

from __future__ import annotations

from datetime import date, datetime, timedelta
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from evowiki.store.harness_rsi_ledger import (
    DEFAULT_COOLDOWN_DAYS,
    HarnessRsiStore,
    InboxPref,
    WeakSignalKind,
    WeakSignalRecord,
)

StrongSignalKind = Literal[
    "explicit_correction",
    "thumbs_down_with_reason",
    "rejected_pending_op_with_reason",
]
InboxAction = Literal["approve", "reject", "mute_class"]


class StrongSignal(BaseModel):
    """Explicit learner feedback eligible to trigger slow-track RSI analysis."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    signal_id: str = Field(min_length=1, max_length=80)
    user_id: str = Field(min_length=1, max_length=80)
    failure_class: str = Field(min_length=1, max_length=120)
    kind: StrongSignalKind
    reason: str = Field(min_length=1, max_length=400)
    created_at: datetime


class WeakImplicitSignal(BaseModel):
    """Implicit friction signal (interrupt / skip / immediate rewrite): recorded silently, NEVER
    pops up or creates a standalone proposal; only corroborates when repeated across >= 2 local
    days AND >= 3 distinct sessions."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    signal_id: str = Field(min_length=1, max_length=80)
    user_id: str = Field(min_length=1, max_length=80)
    failure_class: str = Field(min_length=1, max_length=120)
    kind: WeakSignalKind
    session_id: str = Field(min_length=1, max_length=80)
    local_day: date
    summary: str = Field(default="", max_length=240)
    created_at: datetime


class WeakCorroboration(BaseModel):
    model_config = ConfigDict(frozen=True)

    failure_class: str
    total_events: int
    distinct_days: int
    distinct_sessions: int
    corroborated: bool
    popup_allowed: bool = False  # Weak signals NEVER trigger a popup


class L2ProposalCard(BaseModel):
    """Human-readable L2 inbox proposal awaiting learner approval (never auto-applied)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    proposal_id: str
    failure_class: str
    scope: str
    title: str
    summary: str
    trigger_cases: tuple[str, ...]
    l1_summary: str
    estimated_cost_delta: str
    trial_scope: str | None = None
    actions: tuple[InboxAction, ...] = ("approve", "reject", "mute_class")


class InboxDeliveryDecision(BaseModel):
    model_config = ConfigDict(frozen=True)

    deliver_to_inbox: bool
    show_badge_notification: bool
    popup_interrupt: bool = False  # Quiet inbox invariant: NEVER interrupts reading/chat stream
    reason: str = ""


def record_and_check_weak_signal(
    store: HarnessRsiStore,
    sig: WeakImplicitSignal,
    *,
    min_distinct_days: int = 2,
    min_distinct_sessions: int = 3,
    window_days: int = 30,
) -> WeakCorroboration:
    """Silently persist a `WeakImplicitSignal` and check multi-day + multi-session corroboration."""
    store.record_weak_signal(
        WeakSignalRecord(
            signal_id=sig.signal_id,
            user_id=sig.user_id,
            failure_class=sig.failure_class,
            kind=sig.kind,
            session_id=sig.session_id,
            local_day=sig.local_day,
            summary=sig.summary,
            created_at=sig.created_at,
        )
    )
    since = sig.local_day - timedelta(days=max(1, window_days))
    history = store.list_weak_signals(
        sig.user_id, failure_class=sig.failure_class, since_day=since,
    )
    days = {w.local_day for w in history}
    sessions = {w.session_id for w in history}
    corroborated = len(days) >= min_distinct_days and len(sessions) >= min_distinct_sessions
    return WeakCorroboration(
        failure_class=sig.failure_class,
        total_events=len(history),
        distinct_days=len(days),
        distinct_sessions=len(sessions),
        corroborated=corroborated,
        popup_allowed=False,
    )


def aggregate_weak_signals(
    store: HarnessRsiStore,
    user_id: str,
    *,
    today: date,
    min_distinct_days: int = 2,
    min_distinct_sessions: int = 3,
    window_days: int = 30,
) -> list[WeakCorroboration]:
    """Aggregate recent silent implicit signals per `failure_class` for low-weight corroboration.

    Weak signals NEVER trigger a popup (`popup_allowed=False`) and NEVER create standalone
    proposals; only classes spanning `>= min_distinct_days` AND `>= min_distinct_sessions` are
    marked `corroborated=True`.
    """
    since = today - timedelta(days=max(1, window_days))
    rows = store.list_weak_signals(user_id, since_day=since)
    by_class: dict[str, list[WeakSignalRecord]] = {}
    for rec in rows:
        by_class.setdefault(rec.failure_class, []).append(rec)
    out: list[WeakCorroboration] = []
    for fc, events in by_class.items():
        days = {w.local_day for w in events}
        sessions = {w.session_id for w in events}
        out.append(
            WeakCorroboration(
                failure_class=fc,
                total_events=len(events),
                distinct_days=len(days),
                distinct_sessions=len(sessions),
                corroborated=(len(days) >= min_distinct_days and len(sessions) >= min_distinct_sessions),
                popup_allowed=False,
            )
        )
    out.sort(key=lambda item: (not item.corroborated, -item.total_events, item.failure_class))
    return out


def corroborated_weak_classes(
    store: HarnessRsiStore,
    user_id: str,
    *,
    today: date,
    min_distinct_days: int = 2,
    min_distinct_sessions: int = 3,
    window_days: int = 30,
) -> tuple[str, ...]:
    """Return failure classes corroborated across multiple days and sessions."""
    return tuple(
        item.failure_class
        for item in aggregate_weak_signals(
            store,
            user_id,
            today=today,
            min_distinct_days=min_distinct_days,
            min_distinct_sessions=min_distinct_sessions,
            window_days=window_days,
        )
        if item.corroborated
    )


def evaluate_inbox_delivery(
    store: HarnessRsiStore,
    user_id: str,
    failure_class: str,
    *,
    now: datetime,
) -> InboxDeliveryDecision:
    """Decide whether a slow-track L2 proposal enters the quiet inbox and whether the badge may
    notify (enforcing permanent mute per `failure_class` and global 7-day cooldown)."""
    pref = store.get_inbox_pref(user_id)
    if failure_class in pref.muted_classes:
        return InboxDeliveryDecision(
            deliver_to_inbox=False,
            show_badge_notification=False,
            popup_interrupt=False,
            reason="muted_failure_class",
        )
    cooldown = timedelta(days=max(1, pref.cooldown_days or DEFAULT_COOLDOWN_DAYS))
    if pref.last_notified_at is None or (now - pref.last_notified_at) >= cooldown:
        return InboxDeliveryDecision(
            deliver_to_inbox=True,
            show_badge_notification=True,
            popup_interrupt=False,
            reason="delivered_with_badge",
        )
    return InboxDeliveryDecision(
        deliver_to_inbox=True,
        show_badge_notification=False,
        popup_interrupt=False,
        reason="delivered_silently_in_cooldown",
    )


def mute_failure_class(
    store: HarnessRsiStore,
    user_id: str,
    failure_class: str,
    *,
    now: datetime,
) -> InboxPref:
    return store.mute_failure_class(user_id, failure_class, now=now)


def mark_inbox_notified(
    store: HarnessRsiStore,
    user_id: str,
    *,
    now: datetime,
) -> InboxPref:
    return store.record_notification(user_id, now=now)
