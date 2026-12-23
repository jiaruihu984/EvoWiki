"""Single-flight asynchronous pre-compaction for assistant sessions.

Flow:
1. After a turn finishes (`Done`), if `history_tokens(state) >= policy.history_budget` (soft
   watermark, default 16k, scaled by model context window), `AsyncCompactor.maybe_schedule(...)`
   spawns at most ONE background pre-compaction worker per `(user_id, session_id)` on the
   `background` (`curator`) role. Foreground latency stays 0 ms while below `hard_cap`.
2. When the background summary completes, it verifies `forget_generation` has not moved and stores
   a `PreparedCompact` keyed by `(user_id, session_id, old_epoch, up_to_message_id, session_version,
   forget_generation)`. If forget/cancel/switch occurred, the stale result is discarded.
3. On the next turn, `try_apply_prepared(...)` validates every applicability invariant (user,
   session, epoch, forget_generation, no overlap with active `PendingAsk`/`PendingOp`, keeping the
   most recent `keep_turns=4` verbatim without splitting tool pairs) and commits atomically via
   `SessionStore.append_if_current(...)`.
4. Only when `history_tokens(state) >= policy.hard_cap` (default 30k) does `ensure_under_hard_cap`
   perform a bounded wait (`wait_timeout_s`) or fall back to synchronous `maintain(...)`, never
   hanging indefinitely.
"""

from __future__ import annotations

import hashlib
import json
import logging
import threading
from collections.abc import Callable
from concurrent.futures import CancelledError, Future, ThreadPoolExecutor
from datetime import UTC, datetime

from evowiki.agent.compact import ASYNC_DEFAULT_POLICY, CompactPolicy
from evowiki.assistant.compact import compact, effective_policy, history_tokens, plan_cut
from evowiki.contracts.memory import PreparedCompact
from evowiki.conversation.session import SessionState, SessionStore
from evowiki.goals.language import Language
from evowiki.llm.gateway import Gateway
from evowiki.llm.usage import Account
from evowiki.memory.files_store import MemoryFileStore

log = logging.getLogger(__name__)

_PREFIX_DIGEST_KEY = "_prefix_sha256"


def _prefix_digest(state: SessionState, up_to_idx: int) -> str:
    """Deterministic digest of the folded prefix `[state.first_kept .. up_to_idx]` plus prior
    summary so any rewrite, masking, deletion, or reorder of earlier turns invalidates a
    `PreparedCompact`, while appending new turns strictly after `up_to_idx` keeps it valid."""
    rows = [
        [t.message_id, t.user_text, t.answer, t.stopped, list(t.edits)]
        for t in state.turns[state.first_kept : up_to_idx + 1]
    ]
    blob = json.dumps(
        {"first_kept": state.first_kept, "summary": state.summary, "turns": rows},
        ensure_ascii=False,
        separators=(",", ":"),
    )
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def _protected_message_id(state: SessionState) -> str | None:
    """Earliest turn that MUST NOT be folded: an active `PendingAsk` or open `PendingOp` turn.
    `PendingOp` is only valid on the learner's very next message, so scanning backward stops at
    the latest answered turn (skipping trailing unanswered/in-flight user turns)."""
    if not state.turns:
        return None
    for t in reversed(state.turns):
        if t.paused is not None or t.pending_ops:
            return t.message_id
        if t.answer is not None:
            break
    return None


def is_prepared_applicable(
    prepared: PreparedCompact,
    *,
    state: SessionState,
    user_id: str,
    session_id: str,
    current_epoch: int,
    current_forget_gen: int,
    current_version: int | None = None,
) -> bool:
    """Verify every precondition before applying a background `PreparedCompact`.

    Allows safe message appends strictly after `up_to_message_id` (`current_version >=
    prepared.session_version`) while rejecting prefix rewrites, deletions, epoch/user/session
    mismatches, forget_generation bumps, and folding across active `PendingAsk`/`PendingOp`.
    """
    if prepared.user_id != user_id or prepared.session_id != session_id:
        return False
    if prepared.old_epoch != current_epoch:
        return False
    if prepared.forget_generation != current_forget_gen:
        return False
    if current_version is not None and current_version < prepared.session_version:
        return False
    if not prepared.up_to_message_id:
        return False

    # Target cut message must still exist in the live session turns at or after current first_kept
    turn_ids = [t.message_id for t in state.turns]
    if prepared.up_to_message_id not in turn_ids:
        return False
    cut_idx = turn_ids.index(prepared.up_to_message_id)
    if cut_idx < state.first_kept:
        return False

    # Must not fold past or across an active PendingAsk / PendingOp turn
    protected = _protected_message_id(state)
    if protected is not None:
        prot_idx = turn_ids.index(protected)
        if cut_idx >= prot_idx:
            return False

    # Never fold a turn carrying an active paused run
    if any(t.paused is not None for t in state.turns[state.first_kept : cut_idx + 1]):
        return False

    # Boundary check: if `first_kept` is set, it must still sit immediately after `up_to_message_id`
    fk = prepared.payload.get("first_kept")
    if fk is not None:
        if not isinstance(fk, str) or fk not in turn_ids:
            return False
        if turn_ids.index(fk) != cut_idx + 1:
            return False

    # Verify earlier folded prefix was neither rewritten, masked, nor had turns deleted/inserted
    expected_digest = prepared.payload.get(_PREFIX_DIGEST_KEY)
    return not (
        isinstance(expected_digest, str)
        and _prefix_digest(state, cut_idx) != expected_digest
    )


class AsyncCompactor:
    """Manages at most ONE in-flight background pre-compaction per `(user_id, session_id)`."""

    def __init__(self, *, max_workers: int = 2) -> None:
        self._lock = threading.Lock()
        self._inflight: dict[tuple[str, str], Future[PreparedCompact | None]] = {}
        # Fixed stripes keep lock storage bounded even for sessions with no prepared summary.
        # Contenders for the same session always share a lock, including existing waiters.
        self._apply_locks = tuple(threading.Lock() for _ in range(64))
        self._pool = ThreadPoolExecutor(max_workers=max_workers, thread_name_prefix="async-compact")
        self._closed = False

    def _session_apply_lock(self, user_id: str, session_id: str) -> threading.Lock:
        return self._apply_locks[hash((user_id, session_id)) % len(self._apply_locks)]

    def maybe_schedule(
        self,
        state: SessionState,
        *,
        gateway: Gateway,
        files_store: MemoryFileStore,
        user_id: str,
        session_id: str,
        session_version: int,
        old_epoch: int,
        snapshot_gen: int | None = None,
        policy: CompactPolicy = ASYNC_DEFAULT_POLICY,
        language: Language = "zh",
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
        cancel: threading.Event | None = None,
        context_window: int | None = None,
    ) -> bool:
        """Schedule a single-flight pre-compaction when `history_tokens >= policy.history_budget`.
        Returns True if a new background job was started, False if skipped or already running."""
        if self._closed or (cancel is not None and cancel.is_set()):
            return False
        policy = effective_policy(
            policy, gateway, user_id=user_id, context_window=context_window,
        )
        if history_tokens(state) < policy.history_budget:
            return False
        keep = _protected_message_id(state)
        cut = plan_cut(state, policy)
        if cut is not None and keep is not None:
            ids = [t.message_id for t in state.turns]
            if keep in ids:
                cut = min(cut, ids.index(keep))
        if cut is None or cut <= state.first_kept:
            return False

        key = (user_id, session_id)
        with self._lock:
            if self._closed:
                return False
            existing = self._inflight.get(key)
            if existing is not None and not existing.done():
                return False
            forget_gen = files_store.forget_generation(user_id) if snapshot_gen is None else snapshot_gen
            prefix_sha = _prefix_digest(state, cut - 1)

            def _run() -> PreparedCompact | None:
                try:
                    if self._closed or (cancel is not None and cancel.is_set()):
                        return None
                    if not files_store.can_prepare_compact(user_id, session_id, forget_gen):
                        return None
                    acct = (
                        Account(user_id=user_id, group="curator")
                        if getattr(gateway, "metered", False)
                        else None
                    )
                    payload, _call = compact(state, gateway, acct, cut=cut, policy=policy, language=language)
                    if self._closed or (cancel is not None and cancel.is_set()):
                        return None
                    # Re-check forget generation after LLM call returns: discard if user forgot anything
                    if files_store.forget_generation(user_id) != forget_gen:
                        log.info("discarding pre-compaction for %s/%s: forget_generation moved", user_id, session_id)
                        return None
                    up_to = state.turns[cut - 1].message_id
                    prepared = PreparedCompact(
                        user_id=user_id,
                        session_id=session_id,
                        old_epoch=old_epoch,
                        up_to_message_id=up_to,
                        session_version=session_version,
                        forget_generation=forget_gen,
                        payload={**payload, _PREFIX_DIGEST_KEY: prefix_sha},
                        active_skills=state.skills,
                        created_at=clock(),
                    )
                    files_store.save_prepared_compact(prepared)
                    return prepared
                except Exception:
                    log.warning("async pre-compaction failed for %s/%s", user_id, session_id, exc_info=True)
                    return None
                finally:
                    with self._lock:
                        if self._inflight.get(key) is fut:
                            self._inflight.pop(key, None)

            fut = self._pool.submit(_run)
            self._inflight[key] = fut
            return True

    def wait_if_running(self, user_id: str, session_id: str, *, timeout_s: float) -> bool:
        """Bounded wait for an in-flight pre-compaction. Returns True if finished within timeout."""
        with self._lock:
            fut = self._inflight.get((user_id, session_id))
        if fut is None:
            return True
        try:
            fut.result(timeout=max(0.0, timeout_s))
            return True
        except (TimeoutError, CancelledError, RuntimeError):
            return False

    def try_apply_prepared(
        self,
        *,
        state: SessionState,
        store: SessionStore,
        files_store: MemoryFileStore,
        user_id: str,
        session_id: str,
        current_epoch: int,
        current_version: int,
        new_id: Callable[[str], str],
        now: datetime,
    ) -> bool:
        """Atomically apply a valid `PreparedCompact` via `append_if_current`, or discard if stale."""
        with self._session_apply_lock(user_id, session_id):
            prepared = files_store.get_prepared_compact(session_id)
            if prepared is None:
                return False
            if hasattr(store, "entries"):
                live_epoch = sum(1 for e in store.entries(session_id) if e.type == "compaction")
                if live_epoch != current_epoch:
                    files_store.delete_prepared_compact(session_id)
                    return False
            cur_gen = files_store.forget_generation(user_id)
            if not is_prepared_applicable(
                prepared,
                state=state,
                user_id=user_id,
                session_id=session_id,
                current_epoch=current_epoch,
                current_forget_gen=cur_gen,
                current_version=current_version,
            ):
                files_store.delete_prepared_compact(session_id)
                return False

            clean_payload = {k: v for k, v in prepared.payload.items() if k != _PREFIX_DIGEST_KEY}
            if clean_payload.get("first_kept") is None:
                turn_ids = [t.message_id for t in state.turns]
                cut_idx = turn_ids.index(prepared.up_to_message_id)
                if cut_idx + 1 < len(turn_ids):
                    # Preserve tail turns appended strictly after `up_to_message_id`
                    clean_payload["first_kept"] = turn_ids[cut_idx + 1]

            append_if_current = getattr(store, "append_if_current", None)
            if append_if_current is None and hasattr(store, "_inner"):
                append_if_current = getattr(store._inner, "append_if_current", None)
            if append_if_current is None:
                return False

            # Re-check version (including compaction seq) & hidden/paused atomically inside `append_if_current`
            applied = append_if_current(
                session_id,
                new_id("ent"),
                "compaction",
                clean_payload,
                now,
                version=current_version,
            )
            files_store.delete_prepared_compact(session_id)
            return bool(applied)

    def shutdown(self, *, wait: bool = False) -> None:
        with self._lock:
            self._closed = True
            pending = list(self._inflight.values())
        for fut in pending:
            fut.cancel()
        self._pool.shutdown(wait=wait, cancel_futures=True)
