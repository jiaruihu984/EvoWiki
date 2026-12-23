"""Action executors of the Bot ledger (RSI patches and methods, preferences, prompt overrides). The reading assistant's page-edit executor lives with the assistant
(`assistant.edit_executor`)."""

import logging
from collections.abc import Callable
from dataclasses import replace
from datetime import datetime
from typing import Any

from pydantic import ValidationError

from evowiki.actions.ledger import ActionRefused, ActionRow
from evowiki.contracts.h1_rules import H1RuleError, parse_h1_value
from evowiki.contracts.harness_keys import h1_key
from evowiki.contracts.prompt_steps import STEP_BY_KEY
from evowiki.store import bot as store
from evowiki.store import pinned
from evowiki.store import prompts as prompt_store
from evowiki.teach.approval import PendingGone, PendingStale
from evowiki.teach.change_source import source_for

log = logging.getLogger(__name__)

class RsiMirrorExecutor:
    """`rsi_patch` / `rsi_method` rows only mirror the RSI tables; their native rows are undone in
    the RSI list."""

    def execute(self, user_id: str, action: ActionRow, effect: Callable[[Any], None]) -> dict:
        raise ActionRefused("该调整已自动生效")

    def rejected(self, user_id: str, action: ActionRow) -> None:
        return None

    def undo(self, conn, user_id: str, action: ActionRow) -> dict:
        raise ActionRefused(UNDO_REFUSED)


GONE_DETAIL = "该改动已无需确认"
UNDO_REFUSED = "该调整当前无法撤销"
UNDO_GONE = "该调整已不存在"


class RsiExecutor(RsiMirrorExecutor):
    """`rsi_patch` / `rsi_method` rows. An executed row mirrors a native change and undo restores it; a
    `proposed` row is a change the RSI cycle left waiting for the user (their teaching_params /
    rsi level was ask, `teach.approval`): approve applies it through `RsiCycle.approve_pending`
    with the ledger's effect inside the transaction that commits it (`store.pinned`: the RSI
    stores and the ledger share the pool, so the effect joins that transaction), under the user's
    RSI cycle lock; reject closes it through `RsiCycle.reject_pending`.

    `cycle_for(user_id, lock)` is a context manager yielding the user's `RsiCycle` (service glue,
    `service.rsi_runs.rsi_decider`); with `lock` it holds the user's cycle lock and raises
    CycleBusy (409, the row stays `approved`: approve again) when a cycle runs. Reject takes no
    lock (a cycle never decides a waiting change, and the ledger serializes approve against
    reject); if closing the record fails, the next cycle closes it from the ledger's rejected
    row (`RsiCycle._close_rejected`)."""

    def __init__(self, pool, cycle_for: Callable[[str, bool], Any], clock: Callable[[], datetime]):
        self._pool, self._cycle_for, self._clock = pool, cycle_for, clock

    def undo(self, conn, user_id: str, action: ActionRow) -> dict:
        """The native RSI stores join the ledger transaction through the pool pin."""
        ref = self._ref(action)
        try:
            with self._cycle_for(user_id, True) as cycle:
                source = source_for(cycle.sources, ref)
                if source is not None:
                    source.undo(user_id, ref, now=self._clock())
                elif action.kind == "rsi_method":
                    cycle.undo_method(user_id, ref, now=self._clock())
                else:
                    cycle.undo(user_id, ref, now=self._clock())
        except LookupError as exc:
            raise ActionRefused(UNDO_GONE) from exc
        except ValueError as exc:
            raise ActionRefused(str(exc),
                                public_message=getattr(exc, "public_message", None),
                                code=getattr(exc, "error_code", None) or "undo_unavailable",
                                params=getattr(exc, "params", None)) from exc
        return {"undone": ref}

    @staticmethod
    def _ref(action: ActionRow) -> str:
        ref = action.content.get("patch_id") or action.content.get("change_id")
        if not ref:
            raise ActionRefused(GONE_DETAIL)
        return ref

    def execute(self, user_id: str, action: ActionRow, effect: Callable[[Any], None]) -> dict:
        ref = self._ref(action)

        def on_accept() -> None:        # inside the RSI commit: atomic with it, or not at all
            if not pinned.is_pinned(self._pool):
                raise RuntimeError("the approval effect must run inside the RSI transaction")
            with pinned.connection(self._pool) as conn:
                effect(conn)
        try:
            with self._cycle_for(user_id, True) as cycle:
                cycle.approve_pending(user_id, ref, now=self._clock(), on_accept=on_accept)
        except PendingStale as exc:
            raise ActionRefused(str(exc), commit_failure=True) from exc
        except PendingGone as exc:
            raise ActionRefused(GONE_DETAIL) from exc
        return {"applied": ref}

    def rejected(self, user_id: str, action: ActionRow) -> None:
        ref = action.content.get("patch_id") or action.content.get("change_id")
        if not ref:
            return
        try:
            with self._cycle_for(user_id, False) as cycle:
                cycle.reject_pending(user_id, ref, now=self._clock())
        except PendingGone:
            log.debug("rsi change %s was not waiting any more", ref)


class PreferenceExecutor:
    """`preference` rows (a 不感兴趣 / 减少提醒 click) are written already executed; the only
    operation is undo: the card's not-interested counter goes back by one (floor 0; the time is
    cleared at 0) and the card, if there is one, is `shown` again unless it has expired. A 减少提醒
    row also carries the click time before it (`previous_at`: undoing the newest click gives the
    earlier cooldown back) and the accepted count at the click (a review started since has reset
    the counter this click added: nothing to take back). Counter, card and ledger status move in
    one transaction."""

    def __init__(self, clock: Callable[[], datetime]):
        self._clock = clock

    def execute(self, user_id: str, action: ActionRow, effect: Callable[[Any], None]) -> dict:
        raise ActionRefused("该偏好已记录")

    def rejected(self, user_id: str, action: ActionRow) -> None:
        return None

    def undo(self, conn, user_id: str, action: ActionRow) -> dict:
        now = self._clock()
        key = action.content["dedup_key"]
        sid = action.content.get("suggestion_id")
        restored = sid is not None and store.restore_shown(conn, sid, now)
        c = store.lock_counters(conn, user_id, key)
        n = c.not_interested
        if action.content.get("accepted", c.accepted) == c.accepted:
            n = max(0, n - 1)
            last = c.last_not_interested_at if n else None
            previous = action.content.get("previous_at")
            if n and previous and last == action.created_at:
                last = datetime.fromisoformat(previous)
            store.put_counters(conn, user_id, key, replace(
                c, not_interested=n, last_not_interested_at=last))
        return {"counter": n, "card_restored": restored}


PROMPT_CHANGED = "「{name}」的写法此后已有修改，请先撤销后续修改"
PROMPT_BROKEN = "该修改记录不完整，无法撤销"
PROMPT_RETIRED = "「{name}」的输出格式已变更，该旧写法已归档清理，无法撤销"


def _valid_prompt_value(step: str, value: Any) -> bool:
    if value is None or isinstance(value, str):
        return True
    if not isinstance(value, list) or not all(isinstance(it, dict) for it in value):
        return False
    try:
        parse_h1_value(h1_key(step), value)
    except (H1RuleError, ValidationError, ValueError):
        return False
    return True


class PromptOverrideExecutor:
    """`prompt_override` rows (Prompt 设置, `bot.prompts`) are written already executed; undo puts
    back the text from before the change (or removes the override when there was none). Refused
    when the step's wording changed again since: undo the later change first. Override and ledger
    status move in one transaction."""

    def __init__(self, clock: Callable[[], datetime]):
        self._clock = clock

    def execute(self, user_id: str, action: ActionRow, effect: Callable[[Any], None]) -> dict:
        raise ActionRefused("该修改已生效")

    def rejected(self, user_id: str, action: ActionRow) -> None:
        return None

    def undo(self, conn, user_id: str, action: ActionRow) -> dict:
        content = action.content if isinstance(action.content, dict) else {}
        key, before, after = content.get("step"), content.get("before"), content.get("after")
        if (not isinstance(key, str) or key not in STEP_BY_KEY or "before" not in content
                or "after" not in content
                or not all(_valid_prompt_value(key, v) for v in (before, after))):
            raise ActionRefused(PROMPT_BROKEN, public_message=PROMPT_BROKEN, code="prompt_record_incomplete")          # a malformed row: 409, never a crash
        name = STEP_BY_KEY[key].name
        now = self._clock()
        prompt_store.lock_step(conn, user_id, key)
        # a later change of the same step (even one that came back to this text: A→B→A) must
        # be undone first; the text check also covers anything written outside the ledger
        if prompt_store.newer_change(conn, user_id, key, action.created_at,
                                     action.action_id):
            raise ActionRefused(PROMPT_CHANGED.format(name=name), public_message=PROMPT_CHANGED,
                                code="prompt_changed", params={"name": name})
        if prompt_store.get_override(conn, user_id, key) != after:
            # the old-format cleanup (item 1) is no ledger row to undo
            message = PROMPT_RETIRED if prompt_store.retired(conn, user_id, key) else PROMPT_CHANGED
            raise ActionRefused(message.format(name=name), public_message=message,
                                code="prompt_retired" if message == PROMPT_RETIRED else "prompt_changed",
                                params={"name": name})
        prompt_store.set_override(conn, user_id, key, before, now, source=prompt_store.source_before(
            conn, user_id, key, before, action.created_at))
        store.set_action_status(conn, action.action_id, status="undone", at=now,
                                from_statuses=("executed",))
        return {"step": key, "restored": before}
