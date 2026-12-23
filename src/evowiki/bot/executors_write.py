"""The Bot's idle page writes in the action ledger.

`bot_write` rows are of two shapes:
- a page the Bot wrote (recorded `executed` by `wikiapp.write_queue.WriteQueue.after_write`, scope
  `new_page`, `auto_undo`, `result` = {cost_usd, calls}, `undo` = {page_id}). `undo` puts the page back
  to unwritten: it goes to the trash, and a trashed page is never picked by the idle Bot again
  (`no_auto`); the learner's 「重新写」 (a write request) writes it again and takes it out of the trash;
- a proposal 「要写 N 页」 (the learner's level for new pages is `ask`): `content["picks"]` are the
  pages; one approval creates and queues them all as idle writes."""

import logging
from collections.abc import Callable, Sequence
from datetime import datetime
from typing import Any

from evowiki.actions.ledger import ActionRefused, ActionRow
from evowiki.store import bot as store
from evowiki.store.db import fetch_one
from evowiki.wikiapp.events import PagesTrashed, UsageAdded, UsageRecord, WikiEvent
from evowiki.wikiapp.page_version import same_page
from evowiki.wikiapp.repo import Commit, PgRepo, Repo
from evowiki.wikiapp.write_queue import eligible_batch_picks

log = logging.getLogger(__name__)

KIND = "bot_write"
WriteBatch = Callable[[str, list[dict[str, Any]]], list[str]]
Cancel = Callable[[str, list[str]], Any]


class BotWriteExecutor:
    def __init__(self, repo: Repo, clock: Callable[[], datetime], new_id: Callable[[str], str],
                 write_batch: WriteBatch, cancel: Cancel,
                 forget: Callable[[str, str], Any] = lambda _u, _p: None,
                 merged_by: Callable[[str, str], bool] = lambda _u, _p: False):
        self._merged_by = merged_by
        self._repo, self._clock, self._new_id = repo, clock, new_id
        self._write_batch, self._cancel, self._forget = write_batch, cancel, forget

    def _wev(self, body) -> WikiEvent:
        return WikiEvent(event_id=self._new_id("wev"), ts=self._clock(), body=body)

    def execute(self, user_id: str, action: ActionRow, effect: Callable[[Any], None]) -> dict:
        picks = action.content.get("picks")
        if not isinstance(picks, list) or not picks or not all(isinstance(p, dict) for p in picks):
            raise ActionRefused("该记录不是待生成的页面批次")
        snap = self._repo.load(user_id)
        eligible, saw_archived = eligible_batch_picks(snap.state, picks)
        if not eligible:
            if saw_archived:
                raise ActionRefused("目标已归档，该待生成批次已失效", code="goal_archived")
            raise ActionRefused("该待生成批次已失效，没有需要生成的页面", code="batch_expired")
        # the approval itself: one marker event carries the ledger's effect (the pages follow)
        self._repo.commit(snap, Commit(wiki=[self._wev(UsageAdded(record=UsageRecord(
            action="bot_write_batch", text=action.action_id)))], extra=[effect]))
        try:
            run_ids = self._write_batch(user_id, eligible)
        except Exception as exc:        # the approval stands; the pages' own runs show the problem
            log.exception("bot_write batch %s for %s failed", action.action_id, user_id)
            return {"run_ids": [], "write_error": f"{type(exc).__name__}: {exc}"[:300]}
        return {"run_ids": run_ids, "requested": len(run_ids)}

    def rejected(self, user_id: str, action: ActionRow) -> None:
        return None

    def _run_conflict(self, conn, user_id: str, page_id: str, expected_run: str | None) -> str | None:
        owner = getattr(self._cancel, "__self__", None)
        if owner is not None:
            has_live = getattr(owner, "has_live_run", None)
            if has_live is not None and has_live(user_id, page_id):
                return "该页面正在重新生成，无法撤销旧版本"
            has_newer = getattr(owner, "has_newer_run", None)
            if expected_run is not None and has_newer is not None and has_newer(user_id, page_id, expected_run):
                return "该页面此后已重新生成，无法撤销旧版本"

        def _query(c) -> str | None:
            live = fetch_one(
                c,
                "select run_id from page_run where user_id = %s and page_id = %s "
                "and status = 'writing' and discarded_at is null limit 1",
                (user_id, page_id),
            )
            if live is not None and live["run_id"] != expected_run:
                return "该页面正在重新生成，无法撤销旧版本"
            if expected_run is not None:
                cur = fetch_one(
                    c, "select n from page_run where run_id = %s", (expected_run,))
                if cur is not None:
                    newer = fetch_one(
                        c,
                        "select run_id from page_run where user_id = %s and page_id = %s "
                        "and kind = 'organize' and status = 'done' and discarded_at is null "
                        "and n > %s limit 1",
                        (user_id, page_id, cur["n"]),
                    )
                    if newer is not None:
                        return "该页面此后已重新生成，无法撤销旧版本"
            return None

        if conn is not None:
            return _query(conn)
        if isinstance(self._repo, PgRepo):
            with self._repo.pool.connection() as c:
                return _query(c)
        return None

    def _undo_block_reason(self, snap, user_id: str, action: ActionRow, *, conn=None) -> str | None:
        undo_data = action.undo or {}
        page_id = undo_data.get("page_id")
        if not isinstance(page_id, str):
            return "该记录未保存撤销数据，无法撤销"
        rec = snap.state.pages.get(page_id)
        if rec is None:
            return "该页面已不存在"
        if rec.done:
            return f"「{rec.title}」已学完，无法撤销"
        if self._merged_by(user_id, page_id):
            # its undo is the merge's own (the originals come back with it), which the chat can
            # undo as well: the reason names that change, never another panel
            return f"「{rec.title}」是合并生成的页面，需撤销对应的合并操作，原页面将一并恢复"
        expected_run = undo_data.get("run_id") or getattr(action, "run_id", None)
        expected_written = undo_data.get("written_job_id") or expected_run
        after_version = undo_data.get("after_version")
        if rec.written is not None and expected_written is not None and rec.written.job_id != expected_written:
            return "该页面此后已重新生成或修改，无法撤销旧版本"
        if after_version is not None and not same_page(rec, after_version):
            return "该页面此后已有修改，无法撤销"
        return self._run_conflict(conn, user_id, page_id, expected_run)

    def superseded(self, user_id: str, rows: Sequence[ActionRow]) -> set[str]:
        if not rows:
            return set()
        snap = self._repo.load(user_id)
        return {
            r.action_id for r in rows
            if r.undo and self._undo_block_reason(snap, user_id, r) is not None
        }

    def undo(self, conn, user_id: str, action: ActionRow) -> dict:
        snap = self._repo.load(user_id)
        reason = self._undo_block_reason(snap, user_id, action, conn=conn)
        if reason is not None:
            raise ActionRefused(reason)
        page_id = (action.undo or {})["page_id"]

        def mark(conn) -> None:
            store.set_action_status(conn, action.action_id, status="undone", at=self._clock(),
                                    from_statuses=("executed",))
        wiki = ([] if page_id in snap.state.trashed_pages else
                [self._wev(PagesTrashed(page_ids=(page_id,), trashed=True))])
        if wiki:
            self._repo.commit(snap, Commit(wiki=wiki, extra=[mark]))
        self._forget(user_id, page_id)       # opening the trashed page must not replay the old run
        return {"trashed": page_id}
