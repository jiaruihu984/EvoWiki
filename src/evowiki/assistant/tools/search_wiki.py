"""search_wiki: what THIS user's Wiki says. Returns numbered snippets with sources (Claude Code
`Grep`: hits and where, not whole files — the model reads a section with read_page if it needs
more). User pages are matched by words (they are not embedded)."""

import re
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from evowiki.agent.tool_helpers import (
    SEARCH_CHARS,
    SNIPPET_CHARS,
    TITLE_CHARS,
    clip,
    run_guarded,
    spec,
)
from evowiki.agent.tools import Source, ToolContext, ToolResult
from evowiki.goals.contracts import OutlineSection
from evowiki.goals.page_reader import PageStore, WikiPage

DESCRIPTION = ("在用户自己的 Wiki 页面里找相关内容。用户问「我之前学过的…」、"
               "或回答前想先看他的 Wiki 里怎么讲时用。返回编号片段和出处（页面段），"
               "要看全文再用 read_page。它只搜页面正文：知识图谱里一个点的上级、子点、前置，用 read_graph（先 read_ref edit-wiki/graph），不要从正文猜。最多 8 条，结果最多 4000 字。")

_LATIN = re.compile(r"[a-z0-9]+")
_HAN = re.compile(r"[\u4e00-\u9fff]+")


def _terms(query: str) -> list[str]:
    q = query.lower()
    terms = list(_LATIN.findall(q))
    for run in _HAN.findall(q):
        terms += [run] if len(run) == 1 else [run[i:i + 2] for i in range(len(run) - 1)]
    return list(dict.fromkeys(terms))


def _find(term: str, low: str) -> int:
    """Position of `term` in lowercased `low`, or -1. A single Latin letter/digit only counts as
    a whole word (not inside another Latin word), so "z" finds "z-score" / "z分数", not "zebra"."""
    if len(term) == 1 and _LATIN.fullmatch(term):
        m = re.search(rf"(?<![a-z0-9]){re.escape(term)}(?![a-z0-9])", low)
        return m.start() if m else -1
    return low.find(term)


def score_text(query: str, text: str) -> int:
    t = text.lower()
    return sum(1 for w in _terms(query) if _find(w, t) >= 0)


def snippet(query: str, text: str, limit: int = SNIPPET_CHARS) -> str:
    flat = " ".join(text.split())
    if len(flat) <= limit:
        return flat
    low = flat.lower()
    pos = min((p for p in (_find(w, low) for w in _terms(query)) if p >= 0), default=0)
    start = max(0, min(pos - limit // 3, len(flat) - limit + 2))
    body = flat[start:start + limit - 2]
    return ("…" if start > 0 else "") + body + "…"


class Args(BaseModel):
    model_config = ConfigDict(extra="forbid")

    query: str = Field(min_length=1, max_length=200, description="要找的词，几个词用空格隔开，如「磨豆机 粗细」")
    limit: int = Field(default=5, ge=1, le=8, description="最多返回几条，1–8")


class SearchWikiTool:
    def __init__(self, pages: PageStore):
        self._pages = pages
        self.spec = spec("search_wiki", DESCRIPTION, Args, "read")

    def run(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        return run_guarded(Args, args, lambda a: self._run(a, ctx))

    def _run(self, a: Args, ctx: ToolContext) -> ToolResult:
        # (score, page, section — None for a page-level hit, text to take the snippet from)
        scored: list[tuple[int, WikiPage, OutlineSection | None, str]] = []
        for wp in self._pages.all(ctx.user_id):
            title_score = score_text(a.query, wp.title)
            bonus = 1 if title_score else 0
            section_hit = False
            for s in wp.page.outline.sections:
                text = wp.page.texts.get(s.id)
                if text is None:
                    continue
                score = 2 * score_text(a.query, s.heading) + score_text(a.query, text.body)
                if score:
                    section_hit = True
                    scored.append((score + bonus, wp, s, text.body))
            if title_score and not section_hit:   # the page is about it, no section says so
                headings = "；".join(s.heading for s in wp.page.outline.sections)
                scored.append((title_score, wp, None, headings))
        scored.sort(key=lambda x: -x[0])
        if not scored:
            return ToolResult(content="没有找到相关内容")
        blocks: list[str] = []
        sources: list[Source] = []
        used = 0
        for _, wp, sec, body in scored[:a.limit]:
            name = wp.display_title if sec is None else f"{wp.display_title} › {sec.heading}"
            title = clip(name, TITLE_CHARS)
            where = f"page_id={wp.page_id}" + ("" if sec is None else f"，section_id={sec.id}")
            block = f"[W{len(blocks) + 1}] 《{title}》（{where}）\n{snippet(a.query, body)}"
            # whole blocks only, and a source only for a block the model actually sees
            cost = len(block) + (2 if blocks else 0)
            if used + cost > SEARCH_CHARS:
                if blocks:
                    break
                block, cost = clip(block, SEARCH_CHARS), SEARCH_CHARS   # pathological ids: its head
            blocks.append(block)
            sources.append(Source(title=title, page_id=wp.page_id))
            used += cost
        return ToolResult(content="\n\n".join(blocks), sources=tuple(sources))
