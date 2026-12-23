"""Persistence stores (Postgres + InMemory) for G7 RSI hardening tables (migration 0132):
- `harness_failed_mutation` (redacted-only + TTL + forget scrubbing)
- `rsi_inbox_pref` (muted failure classes + quiet inbox 7-day cooldown)
- `rsi_weak_signal` (silent implicit friction signals)
"""

from __future__ import annotations

import json
import re
import threading
from collections.abc import Collection
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Any, Literal, Protocol

from evowiki.contracts.h1_rules import FailedMutation

WeakSignalKind = Literal[
    "interrupted_generation",
    "skipped_section",
    "immediate_rewrite",
    "other_implicit",
]

DEFAULT_MUTATION_TTL_DAYS = 90
DEFAULT_COOLDOWN_DAYS = 7
_QUOTE_STRIP_RE = re.compile(r"[「『\"].{20,}?[」』\"]")


def redact_mutation_text(text: str, *, max_len: int) -> str:
    """Strip long verbatim user quotes before persisting into `harness_failed_mutation`."""
    cleaned = _QUOTE_STRIP_RE.sub("[redacted]", " ".join((text or "").split()))
    return cleaned.strip()[:max_len]


@dataclass(frozen=True)
class InboxPref:
    user_id: str
    muted_classes: tuple[str, ...] = ()
    last_notified_at: datetime | None = None
    cooldown_days: int = DEFAULT_COOLDOWN_DAYS


@dataclass(frozen=True)
class WeakSignalRecord:
    signal_id: str
    user_id: str
    failure_class: str
    kind: WeakSignalKind
    session_id: str
    local_day: date
    summary: str
    created_at: datetime


class HarnessRsiStore(Protocol):
    def record_failed_mutation(
        self, user_id: str, mutation: FailedMutation, *, ttl_days: int = DEFAULT_MUTATION_TTL_DAYS,
    ) -> FailedMutation: ...

    def list_failed_mutations(
        self, user_id: str, *, scope: str | None = None, now: datetime | None = None, limit: int = 20,
    ) -> list[FailedMutation]: ...

    def scrub_for_forget(self, user_id: str, *, terms: Collection[str]) -> int: ...

    def get_inbox_pref(self, user_id: str) -> InboxPref: ...

    def mute_failure_class(self, user_id: str, failure_class: str, *, now: datetime) -> InboxPref: ...

    def unmute_failure_class(self, user_id: str, failure_class: str, *, now: datetime) -> InboxPref: ...

    def record_notification(self, user_id: str, *, now: datetime) -> InboxPref: ...

    def record_weak_signal(self, rec: WeakSignalRecord) -> None: ...

    def list_weak_signals(
        self, user_id: str, *, failure_class: str | None = None, since_day: date | None = None,
    ) -> list[WeakSignalRecord]: ...


def _matches_any_term(text: str, terms: Collection[str]) -> bool:
    low = text.casefold()
    for t in terms:
        tok = t.strip().casefold()
        if len(tok) >= 2 and tok in low:
            return True
    return False


def scrub_for_forget_in(
    conn: Any,
    user_id: str,
    *,
    session_id: str | None = None,
    terms: Collection[str] = (),
) -> dict[str, int]:
    """Transaction-scoped forget cleanup for `harness_failed_mutation` and `rsi_weak_signal`.

    Strictly scoped to `user_id` so other users' records (even with the same `session_id` or text)
    are never modified. Never commits; runs inside the caller's forget transaction.
    """
    from evowiki.store.db import fetch_all, fetch_one

    clean_terms = list(dict.fromkeys(t.strip() for t in terms if t and t.strip()))
    counts: dict[str, int] = {}

    has_mut = fetch_one(conn, "select to_regclass('public.harness_failed_mutation') is not null as ok")
    if has_mut and has_mut["ok"]:
        m_terms = list(clean_terms)
        if session_id and session_id not in m_terms:
            m_terms.append(session_id)
        if m_terms:
            m_rows = fetch_all(
                conn,
                "SELECT mutation_id, scope, summary, why FROM harness_failed_mutation WHERE user_id = %s",
                (user_id,),
            )
            del_m = [
                r["mutation_id"]
                for r in m_rows
                if _matches_any_term(f"{r['scope']} {r['summary']} {r['why']}", m_terms)
            ]
            if del_m:
                n_m = conn.execute(
                    "DELETE FROM harness_failed_mutation WHERE user_id = %s AND mutation_id = ANY(%s)",
                    (user_id, del_m),
                ).rowcount
                if n_m:
                    counts["harness_failed_mutation"] = n_m

    has_weak = fetch_one(conn, "select to_regclass('public.rsi_weak_signal') is not null as ok")
    if has_weak and has_weak["ok"]:
        removed_w = 0
        if session_id:
            removed_w += conn.execute(
                "DELETE FROM rsi_weak_signal WHERE user_id = %s AND session_id = %s",
                (user_id, session_id),
            ).rowcount
        if clean_terms:
            w_rows = fetch_all(
                conn,
                "SELECT signal_id, failure_class, summary FROM rsi_weak_signal WHERE user_id = %s",
                (user_id,),
            )
            del_w = [
                r["signal_id"]
                for r in w_rows
                if _matches_any_term(f"{r['failure_class']} {r['summary']}", clean_terms)
            ]
            if del_w:
                removed_w += conn.execute(
                    "DELETE FROM rsi_weak_signal WHERE user_id = %s AND signal_id = ANY(%s)",
                    (user_id, del_w),
                ).rowcount
        if removed_w:
            counts["rsi_weak_signal"] = removed_w

    return counts


class InMemoryHarnessRsiStore:
    """Deterministic in-memory implementation sharing exact semantics with `PgHarnessRsiStore`."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._mutations: dict[str, list[tuple[FailedMutation, datetime]]] = {}
        self._prefs: dict[str, InboxPref] = {}
        self._weak: dict[str, list[WeakSignalRecord]] = {}

    def record_failed_mutation(
        self, user_id: str, mutation: FailedMutation, *, ttl_days: int = DEFAULT_MUTATION_TTL_DAYS,
    ) -> FailedMutation:
        redacted = mutation.model_copy(update={
            "summary": redact_mutation_text(mutation.summary, max_len=240) or "failed_mutation",
            "why": redact_mutation_text(mutation.why, max_len=400) or "failed",
        })
        expires = redacted.created_at + timedelta(days=max(1, ttl_days))
        with self._lock:
            existing = self._mutations.setdefault(user_id, [])
            if any(m.mutation_id == redacted.mutation_id for m, _ in existing):
                return redacted
            existing.append((redacted, expires))
        return redacted

    def list_failed_mutations(
        self, user_id: str, *, scope: str | None = None, now: datetime | None = None, limit: int = 20,
    ) -> list[FailedMutation]:
        ref_now = now or datetime.now(UTC)
        rows = [
            m for m, exp in self._mutations.get(user_id, ())
            if exp > ref_now and (scope is None or m.scope == scope)
        ]
        rows.sort(key=lambda m: m.created_at, reverse=True)
        return rows[:limit]

    def scrub_for_forget(self, user_id: str, *, terms: Collection[str]) -> int:
        clean_terms = [t.strip() for t in terms if t and t.strip()]
        if not clean_terms:
            return 0
        removed = 0
        cur_m = self._mutations.get(user_id, [])
        kept_m = []
        for m, exp in cur_m:
            if _matches_any_term(f"{m.scope} {m.summary} {m.why}", clean_terms):
                removed += 1
            else:
                kept_m.append((m, exp))
        self._mutations[user_id] = kept_m

        cur_w = self._weak.get(user_id, [])
        kept_w = []
        for w in cur_w:
            if _matches_any_term(f"{w.failure_class} {w.summary}", clean_terms):
                removed += 1
            else:
                kept_w.append(w)
        self._weak[user_id] = kept_w
        return removed

    def get_inbox_pref(self, user_id: str) -> InboxPref:
        with self._lock:
            return self._prefs.get(user_id, InboxPref(user_id=user_id))

    def mute_failure_class(self, user_id: str, failure_class: str, *, now: datetime) -> InboxPref:
        fc = failure_class.strip()
        with self._lock:
            cur = self._prefs.get(user_id, InboxPref(user_id=user_id))
            muted = tuple(dict.fromkeys((*cur.muted_classes, fc))) if fc else cur.muted_classes
            updated = InboxPref(
                user_id=user_id,
                muted_classes=muted,
                last_notified_at=cur.last_notified_at,
                cooldown_days=cur.cooldown_days,
            )
            self._prefs[user_id] = updated
            return updated

    def unmute_failure_class(self, user_id: str, failure_class: str, *, now: datetime) -> InboxPref:
        fc = failure_class.strip()
        with self._lock:
            cur = self._prefs.get(user_id, InboxPref(user_id=user_id))
            if not fc or fc not in cur.muted_classes:
                return cur
            updated = InboxPref(
                user_id=user_id,
                muted_classes=tuple(c for c in cur.muted_classes if c != fc),
                last_notified_at=cur.last_notified_at,
                cooldown_days=cur.cooldown_days,
            )
            self._prefs[user_id] = updated
            return updated

    def record_notification(self, user_id: str, *, now: datetime) -> InboxPref:
        with self._lock:
            cur = self._prefs.get(user_id, InboxPref(user_id=user_id))
            eff_ts = now if cur.last_notified_at is None else max(cur.last_notified_at, now)
            updated = InboxPref(
                user_id=user_id,
                muted_classes=cur.muted_classes,
                last_notified_at=eff_ts,
                cooldown_days=cur.cooldown_days,
            )
            self._prefs[user_id] = updated
            return updated

    def record_weak_signal(self, rec: WeakSignalRecord) -> None:
        self._weak.setdefault(rec.user_id, []).append(rec)

    def list_weak_signals(
        self, user_id: str, *, failure_class: str | None = None, since_day: date | None = None,
    ) -> list[WeakSignalRecord]:
        return [
            w for w in self._weak.get(user_id, ())
            if (failure_class is None or w.failure_class == failure_class)
            and (since_day is None or w.local_day >= since_day)
        ]


class PgHarnessRsiStore:
    """PostgreSQL implementation backed by migration `0132_g7_rsi_hardening.sql`."""

    def __init__(self, pool: Any) -> None:
        self._pool = pool

    def record_failed_mutation(
        self, user_id: str, mutation: FailedMutation, *, ttl_days: int = DEFAULT_MUTATION_TTL_DAYS,
    ) -> FailedMutation:
        redacted = mutation.model_copy(update={
            "summary": redact_mutation_text(mutation.summary, max_len=240) or "failed_mutation",
            "why": redact_mutation_text(mutation.why, max_len=400) or "failed",
        })
        expires = redacted.created_at + timedelta(days=max(1, ttl_days))
        with self._pool.connection() as conn:
            conn.execute(
                """
                INSERT INTO harness_failed_mutation
                    (mutation_id, user_id, scope, summary, failed_stage, why, created_at, expires_at)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (mutation_id) DO NOTHING
                """,
                (
                    redacted.mutation_id, user_id, redacted.scope, redacted.summary,
                    redacted.failed_stage, redacted.why, redacted.created_at, expires,
                ),
            )
            conn.commit()
        return redacted

    def list_failed_mutations(
        self, user_id: str, *, scope: str | None = None, now: datetime | None = None, limit: int = 20,
    ) -> list[FailedMutation]:
        from evowiki.store.db import fetch_all

        ref_now = now or datetime.now(UTC)
        with self._pool.connection() as conn:
            if scope is not None:
                rows = fetch_all(
                    conn,
                    """
                    SELECT mutation_id, scope, summary, failed_stage, why, created_at
                    FROM harness_failed_mutation
                    WHERE user_id = %s AND scope = %s AND expires_at > %s
                    ORDER BY created_at DESC LIMIT %s
                    """,
                    (user_id, scope, ref_now, limit),
                )
            else:
                rows = fetch_all(
                    conn,
                    """
                    SELECT mutation_id, scope, summary, failed_stage, why, created_at
                    FROM harness_failed_mutation
                    WHERE user_id = %s AND expires_at > %s
                    ORDER BY created_at DESC LIMIT %s
                    """,
                    (user_id, ref_now, limit),
                )
        return [FailedMutation.model_validate(r) for r in rows]

    def scrub_for_forget(self, user_id: str, *, terms: Collection[str]) -> int:
        with self._pool.connection() as conn, conn.transaction():
            counts = scrub_for_forget_in(conn, user_id, terms=terms)
        return sum(counts.values())

    def get_inbox_pref(self, user_id: str) -> InboxPref:
        from evowiki.store.db import fetch_one

        with self._pool.connection() as conn:
            row = fetch_one(
                conn,
                "SELECT muted_classes, last_notified_at, cooldown_days FROM rsi_inbox_pref WHERE user_id = %s",
                (user_id,),
            )
        if row is None:
            return InboxPref(user_id=user_id)
        muted = row["muted_classes"]
        if isinstance(muted, str):
            muted = json.loads(muted)
        return InboxPref(
            user_id=user_id,
            muted_classes=tuple(str(x) for x in (muted or ())),
            last_notified_at=row["last_notified_at"],
            cooldown_days=int(row["cooldown_days"]),
        )

    def mute_failure_class(self, user_id: str, failure_class: str, *, now: datetime) -> InboxPref:
        from evowiki.store.db import fetch_one

        cur = self.get_inbox_pref(user_id)
        fc = failure_class.strip()
        added = [fc] if fc else []
        with self._pool.connection() as conn, conn.transaction():
            row = fetch_one(
                conn,
                """
                INSERT INTO rsi_inbox_pref (user_id, muted_classes, last_notified_at, cooldown_days, updated_at)
                VALUES (%s, %s::jsonb, NULL, %s, %s)
                ON CONFLICT (user_id) DO UPDATE
                SET muted_classes = (
                        SELECT COALESCE(jsonb_agg(elem ORDER BY first_ord), '[]'::jsonb)
                        FROM (
                            SELECT elem, MIN(ord) AS first_ord
                            FROM jsonb_array_elements_text(
                                COALESCE(rsi_inbox_pref.muted_classes, '[]'::jsonb) || EXCLUDED.muted_classes
                            ) WITH ORDINALITY AS t(elem, ord)
                            GROUP BY elem
                        ) dedup
                    ),
                    updated_at = GREATEST(rsi_inbox_pref.updated_at, EXCLUDED.updated_at)
                RETURNING muted_classes, last_notified_at, cooldown_days
                """,
                (user_id, json.dumps(added, ensure_ascii=False), cur.cooldown_days, now),
            )
        assert row is not None
        muted = row["muted_classes"]
        if isinstance(muted, str):
            muted = json.loads(muted)
        return InboxPref(
            user_id=user_id,
            muted_classes=tuple(str(x) for x in (muted or ())),
            last_notified_at=row["last_notified_at"],
            cooldown_days=int(row["cooldown_days"]),
        )

    def unmute_failure_class(self, user_id: str, failure_class: str, *, now: datetime) -> InboxPref:
        from evowiki.store.db import fetch_one

        fc = failure_class.strip()
        if not fc:
            return self.get_inbox_pref(user_id)
        with self._pool.connection() as conn, conn.transaction():
            row = fetch_one(
                conn,
                """
                UPDATE rsi_inbox_pref
                SET muted_classes = (
                        SELECT COALESCE(jsonb_agg(elem ORDER BY ord), '[]'::jsonb)
                        FROM jsonb_array_elements_text(
                            COALESCE(rsi_inbox_pref.muted_classes, '[]'::jsonb)
                        ) WITH ORDINALITY AS t(elem, ord)
                        WHERE elem <> %s
                    ),
                    updated_at = GREATEST(rsi_inbox_pref.updated_at, %s)
                WHERE user_id = %s
                RETURNING muted_classes, last_notified_at, cooldown_days
                """,
                (fc, now, user_id),
            )
        if row is None:
            return InboxPref(user_id=user_id)
        muted = row["muted_classes"]
        if isinstance(muted, str):
            muted = json.loads(muted)
        return InboxPref(
            user_id=user_id,
            muted_classes=tuple(str(x) for x in (muted or ())),
            last_notified_at=row["last_notified_at"],
            cooldown_days=int(row["cooldown_days"]),
        )

    def record_notification(self, user_id: str, *, now: datetime) -> InboxPref:
        from evowiki.store.db import fetch_one

        with self._pool.connection() as conn, conn.transaction():
            row = fetch_one(
                conn,
                """
                INSERT INTO rsi_inbox_pref (user_id, muted_classes, last_notified_at, cooldown_days, updated_at)
                VALUES (%s, '[]'::jsonb, %s, %s, %s)
                ON CONFLICT (user_id) DO UPDATE
                SET last_notified_at = GREATEST(rsi_inbox_pref.last_notified_at, EXCLUDED.last_notified_at),
                    updated_at = GREATEST(rsi_inbox_pref.updated_at, EXCLUDED.updated_at)
                RETURNING muted_classes, last_notified_at, cooldown_days
                """,
                (user_id, now, DEFAULT_COOLDOWN_DAYS, now),
            )
        assert row is not None
        muted = row["muted_classes"]
        if isinstance(muted, str):
            muted = json.loads(muted)
        return InboxPref(
            user_id=user_id,
            muted_classes=tuple(str(x) for x in (muted or ())),
            last_notified_at=row["last_notified_at"],
            cooldown_days=int(row["cooldown_days"]),
        )

    def record_weak_signal(self, rec: WeakSignalRecord) -> None:
        with self._pool.connection() as conn, conn.transaction():
            conn.execute(
                """
                INSERT INTO rsi_weak_signal
                    (signal_id, user_id, failure_class, kind, session_id, local_day, summary, created_at)
                SELECT %s, %s, %s, %s, %s, %s, %s, %s
                WHERE NOT EXISTS (
                    SELECT 1 FROM forgotten_session
                    WHERE user_id = %s AND session_id = %s
                )
                  AND NOT EXISTS (
                    SELECT 1 FROM forget_request
                    WHERE user_id = %s AND session_id = %s AND state <> 'committed'
                )
                ON CONFLICT (signal_id) DO NOTHING
                """,
                (
                    rec.signal_id, rec.user_id, rec.failure_class, rec.kind,
                    rec.session_id, rec.local_day, redact_mutation_text(rec.summary, max_len=240),
                    rec.created_at,
                    rec.user_id, rec.session_id,
                    rec.user_id, rec.session_id,
                ),
            )

    def list_weak_signals(
        self, user_id: str, *, failure_class: str | None = None, since_day: date | None = None,
    ) -> list[WeakSignalRecord]:
        from evowiki.store.db import fetch_all

        clauses = ["user_id = %s"]
        params: list[Any] = [user_id]
        if failure_class is not None:
            clauses.append("failure_class = %s")
            params.append(failure_class)
        if since_day is not None:
            clauses.append("local_day >= %s")
            params.append(since_day)
        sql = (
            "SELECT signal_id, user_id, failure_class, kind, session_id, local_day, summary, created_at "
            f"FROM rsi_weak_signal WHERE {' AND '.join(clauses)} ORDER BY created_at ASC"
        )
        with self._pool.connection() as conn:
            rows = fetch_all(conn, sql, tuple(params))
        return [
            WeakSignalRecord(
                signal_id=r["signal_id"],
                user_id=r["user_id"],
                failure_class=r["failure_class"],
                kind=r["kind"],
                session_id=r["session_id"],
                local_day=r["local_day"],
                summary=r["summary"],
                created_at=r["created_at"],
            )
            for r in rows
        ]
