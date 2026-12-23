"""The publication barrier for interactive evidence and progress."""
import time
from typing import Any

from evowiki.store import dreaming
from evowiki.store.db import fetch_one
from evowiki.store.locks import try_xact_lock
from evowiki.wikiapp.lineage import asset_artifact
from evowiki.wikiapp.repo import WikiConflict


def _check_pause(conn: Any, user_id: str, message: str) -> None:
    if dreaming.paused(conn, user_id):
        raise WikiConflict(message, public_message=message, code="forget_busy")


def guard_asset_read(conn: Any, user_id: str, asset_id: str) -> None:
    if conn is not None:
        _check_pause(conn, user_id, "正在处理遗忘请求，请稍后重试")
        _visible(conn, user_id, asset_id)


def guard_asset_write(conn: Any, user_id: str, asset_id: str) -> None:
    if conn is None:
        return
    # Wiki commits may already hold the writer lock. Never queue in reverse order.
    deadline = time.monotonic() + 2
    busy = "正在处理遗忘请求，请稍后重试交互结果"
    while True:
        _check_pause(conn, user_id, busy)
        if try_xact_lock(conn, "memory:user:" + user_id):
            break
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            message = "系统繁忙，请稍候重试"
            raise WikiConflict(message, public_message=message, code="system_busy")
        time.sleep(min(0.05, remaining))
    _check_pause(conn, user_id, busy)
    _visible(conn, user_id, asset_id)


def _visible(conn: Any, user_id: str, asset_id: str) -> None:
    if not dreaming.sources_visible(conn, user_id, [asset_artifact(user_id, asset_id)]):
        raise LookupError(f"这个交互的来源已删除：{asset_id}")
    row = fetch_one(conn, "select a.page_id,s.state from wiki_asset a left join wiki_snapshot s "
                         "using(user_id) where a.user_id=%s and a.asset_id=%s", (user_id, asset_id))
    if row is None or (row["state"] is not None and (
            row["page_id"] in row["state"].get("trashed_pages", [])
            or row["page_id"] not in row["state"].get("pages", {}))):
        raise LookupError(f"没有这个交互：{asset_id}")
