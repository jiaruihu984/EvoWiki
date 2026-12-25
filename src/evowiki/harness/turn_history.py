"""What happened around a traced run, for the improver (`read_trace`): the earlier turns of the same chat, the runs that
belong to it (its hooks, the pictures and rewrites it started) and the latest saves of its page. Facts from the stores,
no judgement; no text of a page or of a hidden run."""

import json
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime
from itertools import pairwise
from typing import Any

from evowiki.store.db import fetch_all, fetch_one

MAX_TURNS = 6
MAX_SAVES = 12
MAX_CHILDREN = 20
MAX_FIELDS = 12
# The runs the improver may open: what the product did for the learner. Its own rounds, the code writer's and the
# judges' runs carry prompts it must not see.
HIDDEN_AGENTS = ("improver", "forge")
WORK_MARKS = (":write:", ":hook:", ":practice:")


def earlier_turns(conn: Any, user_id: str, run: Mapping[str, Any]) -> list[str]:
    """The run ids of the chat's turns before this one, oldest first."""
    rows = fetch_all(conn, "select run_id from agent_run where user_id=%s and agent='assistant.turn' and subject=%s "
                           "and started_at < %s order by started_at desc limit %s",
                     (user_id, run["subject"], run["started_at"], MAX_TURNS))
    return [r["run_id"] for r in reversed(rows)]


def _prefixes(conn: Any, user_id: str, run: Mapping[str, Any]) -> list[str]:
    """What the ids of the run's own runs start with. By recorded ids only: a run that merely happened on the same page
    at the same time is not its."""
    run_id = run["run_id"]
    if run["agent"] != "assistant.turn":
        cut = min((run_id.find(m) for m in WORK_MARKS if m in run_id), default=-1)
        return [run_id[:cut] + m for m in WORK_MARKS] if cut > 0 else []
    turn = f"{run['subject']}:{(run['input'] or {}).get('message_id')}"
    out = [f"{run_id}:hook:", f"section-visual:assistant:turn:{turn}:"]
    rows = fetch_all(conn, "select content->>'run_id' as run_id from agent_action where user_id=%s "
                           "and content->>'run_id' <> '' and position(%s in idempotency_key) > 0",
                     (user_id, f"assistant:turn:{turn}:"))
    return out + [f"{r['run_id']}:" for r in rows]


def own_runs(conn: Any, user_id: str, run: Mapping[str, Any]) -> list[dict[str, Any]]:
    """The other runs of the same piece of work, in the order they started."""
    prefixes = _prefixes(conn, user_id, run)
    if not prefixes:
        return []
    return fetch_all(conn, "select run_id, agent, stop, error from agent_run where user_id=%s and run_id <> %s "
                           "and not agent = any(%s) and exists (select 1 from unnest(%s::text[]) p "
                           "where starts_with(run_id, p)) order by started_at, run_id limit %s",
                     (user_id, run["run_id"], list(HIDDEN_AGENTS), prefixes, MAX_CHILDREN))


def _changed(old: Mapping[str, Any], new: Mapping[str, Any]) -> tuple[list[str], list[str]]:
    """(sections whose text differs, other fields that differ) between two saved versions of a page."""
    a, b = old.get("page") or {}, new.get("page") or {}
    ta, tb = a.get("texts") or {}, b.get("texts") or {}
    body, texts = [], []
    for s in dict.fromkeys([*ta, *tb]):
        x, y = ta.get(s) or {}, tb.get(s) or {}
        mark = "（新增）" if s not in ta else "（删除）" if s not in tb else ""
        if mark or x.get("body") != y.get("body"):
            body.append(s + mark)
        if not mark:
            texts += [f"texts.{s}.{k}" for k in dict.fromkeys([*x, *y]) if k != "body" and x.get(k) != y.get(k)]
    top = [f"page.{k}" for k in dict.fromkeys([*a, *b]) if k != "texts" and a.get(k) != b.get(k)]
    rest = [k for k in dict.fromkeys([*old, *new]) if k != "page" and old.get(k) != new.get(k)]
    return body, [*top, *rest, *texts]


def _names(names: Sequence[str]) -> str:
    more = len(names) - MAX_FIELDS
    return "、".join(names[:MAX_FIELDS]) + (f" 等，另有 {more} 项" if more > 0 else "")


def page_saves(conn: Any, user_id: str, page_id: str, until: datetime, cutoff: datetime | None) -> list[str]:
    """A line for each of the page's latest saves up to `until`. A save the round's snapshot does not cover (`cutoff`, by
    the time the database got it) is left out, and so is a difference across it."""
    rows = fetch_all(conn, "select seq, occurred_at, ingested_at, payload->'record' as record, payload->>'action' as action "
                           "from wiki_event where user_id=%s and type='page_saved' and payload->'record'->>'page_id'=%s "
                           "and occurred_at <= %s order by seq desc limit %s", (user_id, page_id, until, MAX_SAVES + 1))
    rows.reverse()
    out = []
    for before, now in pairwise(rows):
        if cutoff is not None and max(before["ingested_at"], now["ingested_at"]) > cutoff:
            continue
        body, other = _changed(before["record"], now["record"])
        out.append(f"- {now['occurred_at']:%m-%d %H:%M:%S} 保存（来源 {now['action']}）："
                   f"{'正文改了 ' + _names(body) if body else '各节正文没变'}"
                   f"{'；变了的其他字段：' + _names(other) if other else ''}")
    if out and len(rows) > MAX_SAVES:
        out.append(f"（只列最近 {MAX_SAVES} 次）")
    return out


def _page_of(run: Mapping[str, Any]) -> str | None:
    return (run["input"] or {}).get("page_id") or (run["subject"] if run["agent"] == "deep.write" else None)


def _saved_until(conn: Any, user_id: str, run: Mapping[str, Any], page_id: str) -> datetime:
    """When to stop: the end of the run, or for a page write the first save after it (its own result)."""
    end = run["finished_at"] or run["started_at"]
    if run["agent"] != "deep.write":
        return end
    row = fetch_one(conn, "select min(occurred_at) as at from wiki_event where user_id=%s and type='page_saved' "
                          "and payload->'record'->>'page_id'=%s and occurred_at > %s", (user_id, page_id, end))
    return row["at"] if row and row["at"] else end


def lines(conn: Any, user_id: str, run: Mapping[str, Any], readable: Callable[[str], bool],
          told: Callable[[str], tuple[str, str]], cutoff: datetime | None = None) -> list[str]:
    """`readable`: whether the improver may read that run; `told`: its (question, answer); `cutoff`: the round's
    snapshot."""
    out = []
    if run["agent"] == "assistant.turn" and (ids := [i for i in earlier_turns(conn, user_id, run) if readable(i)]):
        out.append("这次对话里更早的几轮（要看细节用 read_trace 读它的 trace）：")
        for i in ids:
            said, answer = told(i)
            out.append(f"- trace:{i}｜学习者说：{json.dumps(said, ensure_ascii=False)}｜助手答：{json.dumps(answer, ensure_ascii=False)}")
    if own := [r for r in own_runs(conn, user_id, run) if readable(r["run_id"])]:
        out.append("同一件事里的其他执行记录（准备、自查、配图、重写；用 read_trace 读）：")
        out += [f"- trace:{r['run_id']}｜{r['agent']}｜结束：{r['stop'] or '未结束'}{'，出错：' + r['error'] if r['error'] else ''}" for r in own]
    page_id = _page_of(run)
    if page_id and (saves := page_saves(conn, user_id, page_id, _saved_until(conn, user_id, run, page_id), cutoff)):
        out += [f"这一页最近的保存记录（这次执行 {run['started_at']:%m-%d %H:%M:%S} 开始）：", *saves]
    return out
