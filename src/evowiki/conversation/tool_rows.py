"""The assistant's tool rows, the way Codex and Claude Code show an agent turn: each read or
network call is one quiet plain-Chinese row. While it runs the row says what is being done (the
status line, `status_line`); once done it says what was done and how much came back
(「已搜索 Wiki：协方差 · 5 页」, 「已读取《基因配对》第 2 节」, 「已联网搜索：… · 3 条」), and a read
that came back with nothing usable says so (「未能读取《基因配对》」). The results
are behind a click, as titles only (`items`): page titles, web page titles, material names —
never ids, a section's aspect / depth names or a content-library segment label.

Consecutive calls of one `group` fold into one row (Codex's exploring cell, Claude Code's
「Read 3 files」): `group_label` with `{n}` = how many calls, `{k}` = how many different items
(「已读取 {k} 页」). `refs`: the sources the answer can cite (the pages, materials and web pages that
were actually read), listed under the answer like ChatGPT's sources; search hits are not."""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from evowiki.agent.tools import Source, ToolResult
from evowiki.conversation.status_line import (
    FALLBACK,
    StatusNames,
    english_operation,
    status_line,
    unwrap_call_tool,
)

SECTION_SEP = " › "           # read_page / search_wiki write 「页 › 节」 into a source title
# action tools shown as a quiet row like a read (no card): what they did is one line
# internal steps never shown in the chat, live or restored (no "loading skill" lines; # call_tool: valid calls pre-resolve to their target tool before ToolStarted, so only a raw
# pre-parse / resolution failure reaches tool rows as "call_tool" — hide it rather than exposing
# a generic meta-tool error row)
# record_evidence: what it changed shows as the turn's one `observed` line, never as a tool row
HIDDEN_ROWS = frozenset({"load_skill", "read_ref", "call_tool", "offer", "record_evidence"})
QUIET_ROWS: dict[str, str] = {"report_problem": "已记录该问题",
                               "remember_about_me": "已记入档案「我」",
                               "add_source": "已收录资料",
                               "open_review": "已打开复习"}


@dataclass(frozen=True)
class DoneRow:
    label: str
    group: str = ""
    group_label: str = ""
    items: tuple[str, ...] = ()
    refs: tuple[Source, ...] = ()


def _page_title(src: Source, names: StatusNames) -> str:
    """A page source's own title: the page's name as the turn knows it, else the source title
    without its 「› 节」 part."""
    known = names.pages.get(src.page_id or "")
    return known or src.title.split(SECTION_SEP, 1)[0].strip()


def _pages(sources: Sequence[Source], names: StatusNames) -> tuple[list[str], list[Source]]:
    """The distinct pages among `sources` (titles, and one clean source each), in order."""
    titles: list[str] = []
    refs: list[Source] = []
    seen: set[str] = set()
    for s in sources:
        if not s.page_id or s.page_id in seen:
            continue
        seen.add(s.page_id)
        title = _page_title(s, names)
        if title:
            titles.append(title)
            refs.append(Source(title=title, page_id=s.page_id))
    return titles, refs


def _web(sources: Sequence[Source]) -> list[Source]:
    out: list[Source] = []
    seen: set[str] = set()
    for s in sources:
        if s.url and s.url not in seen:
            seen.add(s.url)
            out.append(s)
    return out


def _done(running: str) -> str:
    """The done form of a running line: 「正在查看资料」 → 「已查看资料」 (every shown row's running line
    is 「正在」 + its verb, status_line.LINES)."""
    return "已" + running[2:] if running.startswith("正在") and running != FALLBACK else "已处理"


def _missed(running: str) -> str:
    """A read that came back with nothing it could use (the model goes on without it; the answer says
    what it did): 「正在读取页面」 → 「未能读取页面」."""
    return "未能" + running[2:] if running.startswith("正在") and running != FALLBACK else "未能完成"


def _count(n: int, unit: str) -> str:
    return f" · {n} {unit}" if n else " · 无结果"


def done_row(name: str, args: Mapping[str, Any], r: ToolResult,
             names: StatusNames) -> DoneRow:
    """The row of a finished read / network call. Never raises."""
    safe_args = args if isinstance(args, Mapping) else {}
    if name == "call_tool":
        target, inner = unwrap_call_tool(safe_args)
        if target is not None:
            name, safe_args = target, inner
    if names.language == "en":
        return _english_done_row(name, safe_args, r, names)
    try:
        return _done_row(name, safe_args, r, names)
    except Exception:  # noqa: BLE001 - a row's wording never fails a turn
        return DoneRow(label=_done(status_line(name, {}, names)))


def _done_row(name: str, args: Mapping[str, Any], r: ToolResult,
              names: StatusNames) -> DoneRow:
    ok = r.error is None
    running = status_line(name, args, names)
    if not ok:
        if name == "open_review":
            return DoneRow(label="当前页面复习卡不足" if args.get("page") or args.get("this_page")
                           else "当前暂无到期复习卡")
        return DoneRow(label=_missed(running))
    if name == "open_review" and r.sources:      # the plugin opens this page's round (refs)
        titles, refs = _pages(r.sources, names)
        return DoneRow(label=f"已打开《{titles[0]}》的复习卡" if titles else QUIET_ROWS[name], refs=tuple(refs))
    if name in QUIET_ROWS:
        if name == "remember_about_me" and r.action is None:      # applies=this_task
            return DoneRow(label="仅本次生效，未记入档案")
        if r.action is not None and r.action.status == "proposed":  # waits for his yes (a card)
            return DoneRow(label="待确认是否记入档案")
        return DoneRow(label=QUIET_ROWS[name])
    if name == "search_wiki":
        titles, _ = _pages(r.sources, names)
        return DoneRow(label=_done(running) + _count(len(titles), "页"), group=name,
                       group_label="已搜索 Wiki {n} 次", items=tuple(titles))
    if name == "read_page":
        titles, refs = _pages(r.sources, names)
        label = _done(running) if running != "正在读取页面" or not titles else f"已读取《{titles[0]}》"
        return DoneRow(label=label, group=name, group_label="已读取 {k} 页",
                       items=tuple(titles), refs=tuple(refs))
    if name == "web_search":
        hits = _web(r.sources)
        return DoneRow(label=_done(running) + _count(len(hits), "条"), group=name,
                       group_label="已联网搜索 {n} 次", items=tuple(h.title for h in hits))
    if name == "fetch_url":
        pages = _web(r.sources)
        return DoneRow(label=_done(running), group=name, group_label="已读取 {k} 个网页",
                       items=tuple(p.title for p in pages), refs=tuple(pages))
    if name == "read_source":
        return DoneRow(label=_done(running), group=name, group_label="已读取 {n} 处资料")
    if name == "search_source":
        return DoneRow(label=_done(running), group=name, group_label="已搜索资料 {n} 次")
    return DoneRow(label=_done(running))


def _english_done_row(name: str, args: Mapping[str, Any], r: ToolResult,
                      names: StatusNames) -> DoneRow:
    """Presentation from stable tool identity and results, including restored historical rows."""
    if r.error is not None:
        label = ("Not enough review cards on this page" if args.get("page") or args.get("this_page")
                 else "No review cards due") if name == "open_review" else "Could not complete this operation"
        return DoneRow(label=label)
    if name == "remember_about_me":
        if r.action is None:
            return DoneRow(label="Used for this task; not saved to your background")
        if r.action.status == "proposed":
            return DoneRow(label="Waiting for confirmation to save to your background")
    label = english_operation(name, args, names, done=True)
    titles, refs = _pages(r.sources, names)
    if name == "search_wiki":
        return DoneRow(label=f"{label} · {len(titles)} pages", group=name,
                       group_label="Searched your Wiki {n} times", items=tuple(titles))
    if name in ("read_page", "open_review"):
        if titles:
            label = f"Read {titles[0]}" if name == "read_page" else f"Opened review: {titles[0]}"
        return DoneRow(label=label, group=name, group_label="Read {k} pages",
                       items=tuple(titles), refs=tuple(refs))
    if name in ("web_search", "fetch_url"):
        web = _web(r.sources)
        return DoneRow(label=f"{label} · {len(web)} results", group=name,
                       group_label="Searched the web {n} times" if name == "web_search" else "Opened {k} web pages",
                       items=tuple(s.title for s in web), refs=tuple(web) if name == "fetch_url" else ())
    if name in ("read_source", "search_source"):
        return DoneRow(label=label, group=name, group_label="Read {n} material sections" if name == "read_source"
                       else "Searched material {n} times")
    return DoneRow(label=label)
