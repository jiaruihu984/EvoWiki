"""Tier-2 bounded, single-flight coalesced background `page_fit` prefetch coordinator.

Guarantees:
1. Bounded concurrency: hard ceiling `1 <= max_workers <= 3`.
2. Single-flight coalescing keyed by `(user_id, map_id, node_id, context_hash, candidate_versions)`:
   concurrent background or foreground requests for the same key share ONE flight (no duplicate
   LLM calls or duplicate billing).
3. Config toggle (`enabled=False`): schedules zero work; foreground `_reused_page` falls back
   seamlessly to on-demand 3-tier evaluation.
4. Late-result, account-generation, cancellation & mutation safety:
   - Captures `expected_gen = account_gen_fn()` at schedule time.
   - Re-checks cancellation + account generation BEFORE running LLM and AGAIN BEFORE commit.
   - Reloads fresh `Snapshot` before committing `PageFitSaved` and re-verifies that:
     * the goal still exists and is not archived,
     * the node still exists on the map with the same `fit_key`,
     * every candidate page is still live (not trashed, `has_body`) with the exact same
       `page_text_fingerprint`.
   - Any stale/trashed/re-edited/switched-account result is silently discarded without error.
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable, Sequence
from concurrent.futures import CancelledError, Future, ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime
from threading import Condition, Event, Lock

from evowiki.goals.page_fit import COARSE_PURPOSE, PREFETCH_PURPOSE, PageFit
from evowiki.goals.regions import GoalMap, MapNode
from evowiki.llm.usage import BudgetExceededError
from evowiki.runtime.llm_calls import CountingGateway
from evowiki.wikiapp.events import PageFitSaved, WikiEvent
from evowiki.wikiapp.goal.common import _Work
from evowiki.wikiapp.goal.planning import _reused_page
from evowiki.wikiapp.kwrite import Ids
from evowiki.wikiapp.node_state import fit_current, fit_key, pages_elsewhere
from evowiki.wikiapp.page_version import page_text_fingerprint
from evowiki.wikiapp.repo import Commit, Repo, WikiConflict
from evowiki.wikiapp.state import WikiState

log = logging.getLogger(__name__)

MAX_PREFETCH_WORKERS = 3
DEFAULT_JOIN_TIMEOUT = 30.0
_RECENT_COMMIT_MAX = 128
_RECENT_COMMIT_TTL_S = 60.0
PrefetchKey = tuple[str, str, str, str, tuple[tuple[str, str], ...]]
_InflightKey = tuple[PrefetchKey, int | None]


class PrefetchInProgress(WikiConflict):
    """Recoverable conflict raised when a matching page-fit prefetch is still running after a
    bounded foreground wait, preventing duplicate concurrent model evaluations."""

    def __init__(self, message: str = "page_fit prefetch still in progress") -> None:
        super().__init__(
            message,
            public_message="Page evaluation is still in progress. Try again shortly.",
            code="prefetch_in_progress",
        )


@dataclass(frozen=True)
class PrefetchOutcome:
    """Result of one prefetched `(user_id, map_id, node_id)` flight."""

    key: PrefetchKey
    committed_pages: tuple[str, ...] = ()
    reused_page_id: str | None = None
    discarded_reason: str = ""
    in_progress: bool = False


@dataclass(frozen=True)
class _Flight:
    """One in-flight prefetch bound to its generation & cancellation signals."""

    future: Future[PrefetchOutcome]
    expected_gen: int | None
    account_gen_fn: Callable[[], int] | None
    user_ev: Event
    cancelled_fn: Callable[[], bool] | None
    flight_epoch: int

    def is_reusable(self, current_epoch: int, *, closed: bool = False) -> bool:
        if closed or self.flight_epoch != current_epoch:
            return False
        if self.future.done() or self.future.cancelled():
            return False
        if self.user_ev.is_set():
            return False
        if self.cancelled_fn is not None and self.cancelled_fn():
            return False
        return not (
            self.expected_gen is not None
            and self.account_gen_fn is not None
            and self.account_gen_fn() != self.expected_gen
        )


def _is_goal_archived(state: WikiState, m: GoalMap) -> bool:
    if getattr(m, "archived", False):
        return True
    gs = state.goal_settings.get(m.map_id)
    return gs is not None and gs.archived


def prefetch_key(user_id: str, state: WikiState, m: GoalMap, node: MapNode) -> PrefetchKey | None:
    """Deterministic single-flight key for uncached candidates of `(user_id, m, node)`.

    Returns None when the goal is archived or there are no candidates needing evaluation."""
    if _is_goal_archived(state, m):
        return None
    candidates = pages_elsewhere(state, m, node.id)
    if not candidates:
        return None
    uncached_versions: list[tuple[str, str]] = []
    for pid in candidates:
        fit = state.page_fits.get(f"{m.map_id}:{node.id}:{pid}")
        if fit is not None and fit_current(state, m, node, fit):
            if fit.verdict != "none":
                return None  # already has a live positive cache hit
            if fit.stage != "coarse_unselected":
                continue
        uncached_versions.append((pid, page_text_fingerprint(state.pages[pid])))
    if not uncached_versions:
        return None
    return (user_id, m.map_id, node.id, fit_key(m, node, state), tuple(uncached_versions))


class PageFitPrefetcher:
    """Bounded worker pool + single-flight coalescing registry for background `page_fit` prefetch."""

    def __init__(
        self,
        *,
        max_workers: int = MAX_PREFETCH_WORKERS,
        enabled: bool = True,
        join_timeout: float = DEFAULT_JOIN_TIMEOUT,
    ) -> None:
        self.max_workers = max(1, min(MAX_PREFETCH_WORKERS, int(max_workers)))
        self.enabled = enabled
        self.join_timeout = max(0.0, float(join_timeout))
        self._lock = Lock()
        self._cond = Condition(self._lock)
        self._pool: ThreadPoolExecutor | None = (
            ThreadPoolExecutor(max_workers=self.max_workers, thread_name_prefix="page-fit-prefetch")
            if enabled else None
        )
        self._inflight: dict[_InflightKey, _Flight] = {}
        self._user_cancels: dict[str, Event] = {}
        self._recent_committed: dict[_InflightKey, float] = {}
        self._cancel_epoch = 0
        self._active_commits = 0
        self._active_commits_by_user: dict[str, int] = {}
        self._active_commit_threads: dict[int, int] = {}
        self._active_user_commit_threads: dict[tuple[str, int], int] = {}
        self._cancelling_all = 0
        self._cancelling_users: dict[str, int] = {}
        self._closed = False

    def _cancel_event_locked(self, user_id: str) -> Event:
        ev = self._user_cancels.get(user_id)
        if ev is None:
            ev = Event()
            self._user_cancels[user_id] = ev
        return ev

    def _record_recent_commit_locked(self, flight_key: _InflightKey) -> None:
        now = time.monotonic()
        self._recent_committed[flight_key] = now
        if len(self._recent_committed) > _RECENT_COMMIT_MAX:
            cutoff = now - _RECENT_COMMIT_TTL_S
            self._recent_committed = {
                fk: ts for fk, ts in self._recent_committed.items() if ts >= cutoff
            }
            while len(self._recent_committed) > _RECENT_COMMIT_MAX:
                self._recent_committed.pop(next(iter(self._recent_committed)))

    def recently_committed(self, key: PrefetchKey, *, expected_gen: int | None = None) -> bool:
        """True if `(key, expected_gen)` committed very recently (closes the snap-vs-cleanup race)."""
        now = time.monotonic()
        cutoff = now - _RECENT_COMMIT_TTL_S
        with self._cond:
            ts = self._recent_committed.get((key, expected_gen))
            if ts is None and expected_gen is None:
                ts = next(
                    (t for (k, _g), t in self._recent_committed.items() if k == key),
                    None,
                )
            return ts is not None and ts >= cutoff

    def cancel_user(self, user_id: str) -> None:
        """Signal all in-flight prefetches for `user_id` to abort and wait for any already-active
        commit for `user_id` to finish so no older-generation commit can start after return."""
        with self._cond:
            ev = self._user_cancels.get(user_id)
            if ev is not None:
                ev.set()
            # Replace with a fresh event for future sessions of this user
            self._user_cancels[user_id] = Event()
            self._recent_committed = {
                fk: ts for fk, ts in self._recent_committed.items() if fk[0][0] != user_id
            }
            self._cancelling_users[user_id] = self._cancelling_users.get(user_id, 0) + 1
            self._cond.notify_all()
            tid = threading.get_ident()
            try:
                while (
                    self._active_commits_by_user.get(user_id, 0)
                    > self._active_user_commit_threads.get((user_id, tid), 0)
                ):
                    self._cond.wait()
            finally:
                rem = self._cancelling_users.get(user_id, 1) - 1
                if rem <= 0:
                    self._cancelling_users.pop(user_id, None)
                else:
                    self._cancelling_users[user_id] = rem
                self._cond.notify_all()

    def cancel_all(self) -> None:
        """Signal every user's in-flight prefetches to abort (e.g. on model hot-reload) and wait
        for any already-active commit to finish so no older-generation commit can start or retry
        after this call returns."""
        with self._cond:
            self._cancel_epoch += 1
            for uid, ev in list(self._user_cancels.items()):
                ev.set()
                self._user_cancels[uid] = Event()
            self._recent_committed.clear()
            self._cancelling_all += 1
            self._cond.notify_all()
            tid = threading.get_ident()
            try:
                while self._active_commits > self._active_commit_threads.get(tid, 0):
                    self._cond.wait()
            finally:
                self._cancelling_all -= 1
                self._cond.notify_all()

    def inflight_count(self) -> int:
        with self._cond:
            return len(self._inflight)

    def schedule_for_nodes(
        self,
        repo: Repo,
        gw: CountingGateway,
        user_id: str,
        map_id: str,
        node_ids: Sequence[str],
        *,
        now_fn: Callable[[], datetime],
        new_id: Ids,
        account_gen_fn: Callable[[], int] | None = None,
        cancelled_fn: Callable[[], bool] | None = None,
        on_start: Callable[[], None] | None = None,
    ) -> list[Future[PrefetchOutcome]]:
        """Schedule bounded, single-flight coalesced prefetches for expanded child `node_ids`.

        Returns the list of Futures (reusing existing in-flight Futures when keys coalesce).
        When `self.enabled` is False, returns `[]` immediately with 0 work scheduled.
        """
        if not self.enabled:
            return []
        with self._cond:
            if self._closed or self._pool is None:
                return []
            initial_epoch = self._cancel_epoch
            user_ev = self._cancel_event_locked(user_id)

        snap = repo.load(user_id)
        m = snap.state.maps.get(map_id)
        if m is None or _is_goal_archived(snap.state, m):
            return []

        expected_gen = account_gen_fn() if account_gen_fn is not None else None
        futures: list[Future[PrefetchOutcome]] = []

        for nid in dict.fromkeys(node_ids):
            node = m.node(nid)
            if node is None or node.page_id is not None or node.path_id is not None:
                continue
            key = prefetch_key(user_id, snap.state, m, node)
            if key is None:
                continue
            flight_key: _InflightKey = (key, expected_gen)

            with self._cond:
                if (
                    self._closed
                    or self._pool is None
                    or self._cancel_epoch != initial_epoch
                    or user_ev.is_set()
                    or (cancelled_fn is not None and cancelled_fn())
                ):
                    break
                existing = self._inflight.get(flight_key)
                if existing is not None and existing.is_reusable(self._cancel_epoch, closed=self._closed):
                    futures.append(existing.future)
                    continue
                fut = self._pool.submit(
                    self._run_one,
                    key,
                    repo,
                    gw,
                    user_id,
                    map_id,
                    nid,
                    now_fn,
                    new_id,
                    expected_gen,
                    account_gen_fn,
                    cancelled_fn,
                    user_ev,
                    initial_epoch,
                    on_start,
                )
                self._inflight[flight_key] = _Flight(
                    future=fut,
                    expected_gen=expected_gen,
                    account_gen_fn=account_gen_fn,
                    user_ev=user_ev,
                    cancelled_fn=cancelled_fn,
                    flight_epoch=initial_epoch,
                )
                futures.append(fut)
            # Register done callback OUTSIDE self._cond so synchronous completion cannot deadlock
            fut.add_done_callback(lambda _f, fk=flight_key: self._cleanup(fk, _f))
        return futures

    def _cleanup(self, flight_key: _InflightKey, fut: Future[PrefetchOutcome]) -> None:
        with self._cond:
            cur = self._inflight.get(flight_key)
            if cur is not None and cur.future is fut:
                del self._inflight[flight_key]
            self._cond.notify_all()

    def _find_reusable_flight_locked(
        self,
        key: PrefetchKey,
        expected_gen: int | None,
    ) -> _Flight | None:
        flight = self._inflight.get((key, expected_gen))
        if flight is not None and flight.is_reusable(self._cancel_epoch, closed=self._closed):
            return flight
        if expected_gen is None:
            return next(
                (
                    fl
                    for (k, _g), fl in self._inflight.items()
                    if k == key and fl.is_reusable(self._cancel_epoch, closed=self._closed)
                ),
                None,
            )
        return None

    def join_if_inflight(
        self,
        key: PrefetchKey,
        *,
        timeout: float | None = None,
        expected_gen: int | None = None,
    ) -> PrefetchOutcome | None:
        """If a live background prefetch for `(key, expected_gen)` is currently running, wait up
        to `timeout` (default `self.join_timeout`) for it.

        Returns:
        - `None` when no matching reusable flight is running (or if the future failed unexpectedly).
        - `PrefetchOutcome(..., in_progress=True)` when the bounded wait expires while the flight
          is still active and uncancelled, so foreground does NOT launch a duplicate model call.
        - `PrefetchOutcome(..., discarded_reason="cancelled"|"account_switched")` immediately if
          the flight is cancelled or invalidated while foreground is waiting.
        - The flight's `PrefetchOutcome` once it finishes.
        """
        wait_timeout = self.join_timeout if timeout is None else max(0.0, float(timeout))
        deadline = time.monotonic() + wait_timeout
        with self._cond:
            flight = self._find_reusable_flight_locked(key, expected_gen)
            if flight is None:
                return None
            poll_external = flight.cancelled_fn is not None or flight.account_gen_fn is not None
            while True:
                if flight.future.done():
                    break
                if (
                    self._closed
                    or flight.flight_epoch != self._cancel_epoch
                    or flight.user_ev.is_set()
                    or (flight.cancelled_fn is not None and flight.cancelled_fn())
                ):
                    return PrefetchOutcome(key=key, discarded_reason="cancelled")
                if (
                    flight.expected_gen is not None
                    and flight.account_gen_fn is not None
                    and flight.account_gen_fn() != flight.expected_gen
                ):
                    return PrefetchOutcome(key=key, discarded_reason="account_switched")
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return PrefetchOutcome(key=key, discarded_reason="in_progress", in_progress=True)
                slice_wait = min(remaining, 0.05) if poll_external else remaining
                self._cond.wait(timeout=slice_wait)
        try:
            return flight.future.result(timeout=0)
        except CancelledError:
            return PrefetchOutcome(key=key, discarded_reason="cancelled")
        except Exception:  # noqa: BLE001 - foreground falls back cleanly
            return None

    def _is_stale_or_cancelled_locked(
        self,
        expected_gen: int | None,
        account_gen_fn: Callable[[], int] | None,
        cancelled_fn: Callable[[], bool] | None,
        user_ev: Event,
        flight_epoch: int,
    ) -> str:
        if (
            self._closed
            or flight_epoch != self._cancel_epoch
            or user_ev.is_set()
            or (cancelled_fn is not None and cancelled_fn())
        ):
            return "cancelled"
        if expected_gen is not None and account_gen_fn is not None and account_gen_fn() != expected_gen:
            return "account_switched"
        return ""

    def _is_stale_or_cancelled(
        self,
        expected_gen: int | None,
        account_gen_fn: Callable[[], int] | None,
        cancelled_fn: Callable[[], bool] | None,
        user_ev: Event,
        flight_epoch: int,
    ) -> str:
        with self._cond:
            return self._is_stale_or_cancelled_locked(
                expected_gen, account_gen_fn, cancelled_fn, user_ev, flight_epoch
            )

    def _run_one(
        self,
        key: PrefetchKey,
        repo: Repo,
        gw: CountingGateway,
        user_id: str,
        map_id: str,
        node_id: str,
        now_fn: Callable[[], datetime],
        new_id: Ids,
        expected_gen: int | None,
        account_gen_fn: Callable[[], int] | None,
        cancelled_fn: Callable[[], bool] | None,
        user_ev: Event,
        flight_epoch: int,
        on_start: Callable[[], None] | None,
    ) -> PrefetchOutcome:
        if on_start is not None:
            on_start()

        reason = self._is_stale_or_cancelled(
            expected_gen, account_gen_fn, cancelled_fn, user_ev, flight_epoch
        )
        if reason:
            return PrefetchOutcome(key=key, discarded_reason=reason)

        snap = repo.load(user_id)
        m = snap.state.maps.get(map_id)
        node = m.node(node_id) if m is not None else None
        if m is None or node is None or _is_goal_archived(snap.state, m):
            return PrefetchOutcome(key=key, discarded_reason="goal_or_node_gone")

        expected_ctx = key[3]
        expected_versions = dict(key[4])
        if fit_key(m, node, snap.state) != expected_ctx:
            return PrefetchOutcome(key=key, discarded_reason="context_changed_before_run")

        # Execute the 3-tier funnel into an isolated `_Work` buffer (zero DB writes yet)
        work = _Work(snap, gw, user_id, now=now_fn(), new_id=new_id)
        try:
            reused = _reused_page(
                work, m, node,
                judge_purpose=PREFETCH_PURPOSE,
                coarse_purpose=COARSE_PURPOSE,
            )
        except BudgetExceededError:
            return PrefetchOutcome(key=key, discarded_reason="budget_exceeded")
        except Exception as exc:  # noqa: BLE001 - background prefetch never crashes caller
            log.debug("page_fit prefetch failed for %s:%s:%s: %s", user_id, map_id, node_id, exc)
            return PrefetchOutcome(key=key, discarded_reason=f"error:{type(exc).__name__}")

        # Collect generated PageFit records before re-verifying against live state
        produced: list[PageFit] = [
            ev.body.record for ev in work.wiki if isinstance(ev.body, PageFitSaved)
        ]
        if not produced:
            return PrefetchOutcome(key=key, reused_page_id=reused, discarded_reason="already_cached")

        # Re-load, re-verify, and commit with bounded optimistic-concurrency retry (up to 3 tries)
        # so concurrent prefetches on sibling nodes do not lose commits on benign WikiConflict.
        for _attempt in range(3):
            reason = self._is_stale_or_cancelled(
                expected_gen, account_gen_fn, cancelled_fn, user_ev, flight_epoch
            )
            if reason:
                return PrefetchOutcome(key=key, discarded_reason=f"{reason}_before_commit")

            cur_snap = repo.load(user_id)
            cur_m = cur_snap.state.maps.get(map_id)
            cur_node = cur_m.node(node_id) if cur_m is not None else None
            if cur_m is None or cur_node is None or _is_goal_archived(cur_snap.state, cur_m):
                return PrefetchOutcome(key=key, discarded_reason="goal_or_node_gone_before_commit")
            if fit_key(cur_m, cur_node, cur_snap.state) != expected_ctx:
                return PrefetchOutcome(key=key, discarded_reason="context_changed_before_commit")

            # Filter to ONLY pages that are still live, non-trashed, and unchanged since snapshot
            ts = now_fn()
            valid_events: list[WikiEvent] = []
            committed_pids: list[str] = []
            for pf in produced:
                if pf.page_id in cur_snap.state.trashed_pages:
                    continue
                cur_page = cur_snap.state.pages.get(pf.page_id)
                if cur_page is None or not cur_page.has_body:
                    continue
                cur_ver = page_text_fingerprint(cur_page)
                if cur_ver != pf.page_version:
                    continue
                if pf.page_id in expected_versions and expected_versions[pf.page_id] != cur_ver:
                    continue
                valid_events.append(WikiEvent(event_id=new_id("wev"), ts=ts, body=PageFitSaved(record=pf)))
                committed_pids.append(pf.page_id)

            if not valid_events:
                return PrefetchOutcome(key=key, discarded_reason="all_candidates_stale_or_trashed")

            # Coordinate commit admission with cancel_all / cancel_user / shutdown so once cancel
            # completes, NO older-generation task can start or retry a repo.commit().
            tid = threading.get_ident()
            with self._cond:
                while self._cancelling_all > 0 or self._cancelling_users.get(user_id, 0) > 0:
                    self._cond.wait()
                reason = self._is_stale_or_cancelled_locked(
                    expected_gen, account_gen_fn, cancelled_fn, user_ev, flight_epoch
                )
                if reason:
                    return PrefetchOutcome(key=key, discarded_reason=f"{reason}_before_commit")
                self._active_commits += 1
                self._active_commits_by_user[user_id] = self._active_commits_by_user.get(user_id, 0) + 1
                self._active_commit_threads[tid] = self._active_commit_threads.get(tid, 0) + 1
                self._active_user_commit_threads[(user_id, tid)] = (
                    self._active_user_commit_threads.get((user_id, tid), 0) + 1
                )

            committed = False
            try:
                repo.commit(cur_snap, Commit(wiki=valid_events))
                committed = True
            except WikiConflict:
                continue
            finally:
                with self._cond:
                    self._active_commits -= 1
                    rem_u = self._active_commits_by_user.get(user_id, 1) - 1
                    if rem_u <= 0:
                        self._active_commits_by_user.pop(user_id, None)
                    else:
                        self._active_commits_by_user[user_id] = rem_u
                    rem_t = self._active_commit_threads.get(tid, 1) - 1
                    if rem_t <= 0:
                        self._active_commit_threads.pop(tid, None)
                    else:
                        self._active_commit_threads[tid] = rem_t
                    rem_ut = self._active_user_commit_threads.get((user_id, tid), 1) - 1
                    if rem_ut <= 0:
                        self._active_user_commit_threads.pop((user_id, tid), None)
                    else:
                        self._active_user_commit_threads[(user_id, tid)] = rem_ut
                    if (
                        committed
                        and not self._closed
                        and flight_epoch == self._cancel_epoch
                        and not user_ev.is_set()
                    ):
                        self._record_recent_commit_locked((key, expected_gen))
                    if self._active_commits == 0 or rem_u <= 0:
                        self._cond.notify_all()

            final_reused = reused if reused in committed_pids else None
            return PrefetchOutcome(
                key=key,
                committed_pages=tuple(committed_pids),
                reused_page_id=final_reused,
            )

        return PrefetchOutcome(key=key, discarded_reason="wiki_conflict")

    def shutdown(self, *, wait: bool = True) -> None:
        with self._cond:
            self._closed = True
            self._cancel_epoch += 1
            for ev in self._user_cancels.values():
                ev.set()
            self._recent_committed.clear()
            pool = self._pool
            self._pool = None
            self._cond.notify_all()
        if pool is not None:
            pool.shutdown(wait=wait, cancel_futures=True)
