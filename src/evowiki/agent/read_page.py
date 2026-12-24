"""read_page: the current page's outline, or one section in full (Claude Code `Read`'s two steps:
see the structure, then read one unit)."""

import re
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from evowiki.agent.refs import Named, NotNamed, find
from evowiki.agent.text_visuals import closes_fence
from evowiki.agent.tool_helpers import (
    PAGE_OUTLINE_CHARS,
    SECTION_CHARS,
    TITLE_CHARS,
    clip,
    fail,
    run_guarded,
    spec,
)
from evowiki.agent.tools import Source, ToolContext, ToolResult
from evowiki.goals.page_reader import (
    READ_SCOPE,
    PageStore,
    UnwrittenPage,
    WikiPage,
    check_status_lines,
)

NOT_WRITTEN = "这一页还没写，还没有大纲；要拆它或改它的计划，按标题和它要讲的点来定。"
WRITING = "这一页正在写或没写完：下面是它计划的大纲，标「未写」的段还没有正文。"

DESCRIPTION = ("读用户的一页 Wiki。不给 section_id 返回大纲（概念 id；每段 id、标题、是否折叠、回想提示、格子 id）；"
               "给 section_id 返回那一段全文（最多 6000 字），确认题返回题干、选项和作答状态。"
               "拆页、合并、调顺序看大纲就够；问到某一段或要引用原文才读全文。"
               "他自己写的笔记这里看不到，看不到不代表没有。")


# 「手改内容和那一段直接不改」: the writer keeps a pinned section by code (goals.fold.keep_locked); a
# draft here he confirms himself, so the model has to know which sections those are
PINNED = "他亲手改过或锁定了，整页重写时不动这一节，他点名要改才改"


_FENCE = re.compile(r"\s*(```+|~~~+|\$\$)")


def paragraph_spans(text: str) -> list[tuple[int, int]]:
    """The natural paragraphs of `text`: runs of lines between blank lines; a blank line inside a code
    block or a display formula divides nothing."""
    spans: list[tuple[int, int]] = []
    start = None
    at = 0
    fenced = ""
    for line in text.splitlines(keepends=True):
        fence = _FENCE.match(line)
        if not line.strip() and not fenced:
            if start is not None:
                spans.append((start, at))
                start = None
        elif start is None:
            start = at
        if fenced:
            if closes_fence(line, fenced) or (fenced == "$$" and line.rstrip().endswith("$$")):
                fenced = ""
        elif fence and (fence[1] != "$$" or line.count("$$") % 2):
            fenced = fence[1]
        at += len(line)
    if start is not None:
        spans.append((start, at))
    return [(a, a + len(text[a:b].rstrip())) for a, b in spans]


class Args(BaseModel):
    model_config = ConfigDict(extra="forbid")

    page_id: str | None = Field(default=None, min_length=1, max_length=200,
                                description="哪一页（标题或 id），省略=他现在打开的页")
    section_id: str | None = Field(default=None, min_length=1, max_length=200,
                                   description="哪一段（小节标题或大纲里的段 id），省略=返回大纲")


def _unwritten(up: UnwrittenPage) -> str:
    lines = [f"《{up.title or up.page_id}》 page_id={up.page_id}", READ_SCOPE, NOT_WRITTEN]
    if up.goal:
        lines.append(f"要讲的：{up.goal}")
    if up.points:
        lines.append(f"讲的点：{'、'.join(up.points)}")
    return clip("\n".join(lines), PAGE_OUTLINE_CHARS)


def _outline(wp: WikiPage) -> str:
    p = wp.page
    lines = [f"《{wp.display_title}》 page_id={wp.page_id}", READ_SCOPE,
             *([WRITING] if wp.writing else []),
             f"概念：{', '.join(p.outline.concepts)}"]
    checks = check_status_lines(p, wp.check_answers)
    for n, s in enumerate(p.outline.sections, 1):
        if s.id in checks:
            lines.append(checks[s.id])
            continue
        state = p.state(s.id)
        text = p.texts.get(s.id)
        flags = ([s.role.value] + (["已折叠"] if state.folded else []) + ([] if text else ["未写"])
                 + ([PINNED] if state.pinned else []))
        line = f"- {s.id} · {s.heading}（第 {n} 节，{'，'.join(flags)}）"
        if text and text.cue:
            line += f" 回想提示：{text.cue}" + (f" 答案：{text.answer}" if text.answer else "")
        if s.cells:
            line += f" 格子：{', '.join(s.cells)}"
        lines.append(line)
    return clip("\n".join(lines), PAGE_OUTLINE_CHARS)


_NODE = re.compile(r"^(c\d+|n_[0-9a-f]+)$")


def page_ref(pages: PageStore, user_id: str, ref: str) -> str:
    """The page `ref` names, by id or title, a page not written yet included."""
    unwritten = getattr(pages, "unwritten", None)
    if pages.get(user_id, ref) is not None or (unwritten is not None and unwritten(user_id, ref) is not None):
        return ref
    titles = getattr(pages, "titles", None)
    have = (titles(user_id) if titles is not None else
            {p.page_id: p.display_title for p in pages.all(user_id)})
    try:
        return find(ref, [Named(i, (t,)) for i, t in have.items()], "页面")
    except NotNamed as e:
        if _NODE.match(ref):
            # the turn's context lists the points by id: one that a page is named after means that page
            point = getattr(pages, "point_name", None)
            name = point(user_id, ref) if point is not None else None
            if name and len(same := [i for i, t in have.items() if t.strip() == name.strip()]) == 1:
                return same[0]
            raise NotNamed(f"{ref} 是知识图谱里的点，不是页面。看这个点用 read_graph，改它用 split_node 这些（先 read_ref 读 edit-wiki/graph）。") from e
        raise


def section_ref(page: Any, ref: str) -> str:
    """The section `ref` names, by id or heading."""
    return find(ref.lstrip("#").strip(), [Named(s.id, (s.heading,)) for s in page.outline.sections], "小节")


class ReadPageTool:
    def __init__(self, pages: PageStore):
        self._pages = pages
        self.spec = spec("read_page", DESCRIPTION, Args, "read")

    def run(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        return run_guarded(Args, args, lambda a: self._run(a, ctx))

    def _run(self, a: Args, ctx: ToolContext) -> ToolResult:
        if a.page_id is None and ctx.page_id is None:
            return fail("他现在没有打开的页面，要用 page_id 说明是哪一页（写标题就行）；不知道就先用 search_wiki 查")
        pid = page_ref(self._pages, ctx.user_id, a.page_id) if a.page_id else ctx.page_id
        assert pid is not None
        wp = self._pages.get(ctx.user_id, pid)
        if wp is None:
            unwritten = getattr(self._pages, "unwritten", None)
            up = unwritten(ctx.user_id, pid) if unwritten is not None else None
            if up is None:
                return fail(f"找不到页面 {pid}")
            if a.section_id is not None:
                return fail(f"段 {a.section_id} 还没写：{NOT_WRITTEN}")
            return ToolResult(content=_unwritten(up), sources=(
                Source(title=clip(up.title or up.page_id, TITLE_CHARS), page_id=up.page_id),))
        title = clip(wp.display_title, TITLE_CHARS)
        if a.section_id is None:
            return ToolResult(content=_outline(wp),
                              sources=(Source(title=title, page_id=wp.page_id),))
        sid = section_ref(wp.page, a.section_id)
        sec = next(s for s in wp.page.outline.sections if s.id == sid)
        if sec.id in (checks := check_status_lines(wp.page, wp.check_answers)):
            content = f"{READ_SCOPE}\n{checks[sec.id]}"
            if sec.check is not None and sec.check.verified:
                content += f"\n题目：{sec.check.stem}\n选项：\n" + "\n".join(
                    f"- {option}" for option in sec.check.options)
            return ToolResult(content=content, sources=(
                Source(title=clip(f"{wp.display_title} › {sec.heading}", TITLE_CHARS), page_id=wp.page_id),))
        text = wp.page.texts.get(sec.id)
        if text is None:
            return fail(f"段 {a.section_id} 还没写")
        count = len(paragraph_spans(text.body))
        body = clip(f"{READ_SCOPE}\n## {sec.heading}（《{title}》的一节，{count} 个自然段）\n{text.body}", SECTION_CHARS)
        return ToolResult(content=body, sources=(
            Source(title=clip(f"{wp.display_title} › {sec.heading}", TITLE_CHARS), page_id=wp.page_id),))
