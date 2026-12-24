"""Reading assistant tools (lane F2). Each tool answers one thing the model
cannot do alone"""

from __future__ import annotations

import os
from collections.abc import Mapping, Sequence
from typing import TYPE_CHECKING

from evowiki.agent.read_k import ReadKTool
from evowiki.agent.read_page import ReadPageTool
from evowiki.agent.tools import Tool
from evowiki.assistant.tools.grounding import Grounded
from evowiki.assistant.tools.memory import (
    ReadMemoryTool,
    ReadPastTurnTool,
    RememberTool,
    SearchMemoryTool,
)
from evowiki.assistant.tools.propose import ProposePageEditTool
from evowiki.assistant.tools.run_python import RunPythonTool
from evowiki.assistant.tools.search_wiki import SearchWikiTool
from evowiki.assistant.tools.visual import ShowVisualTool, default_visual_checker
from evowiki.assistant.tools.web_search import (
    TAVILY_ENV,
    SearchProvider,
    TavilyProvider,
    WebSearchTool,
)
from evowiki.deep.contracts import BlockChecker
from evowiki.goals.contracts import KView
from evowiki.goals.page_reader import PageStore
from evowiki.memory.ports import MemoryPorts
from evowiki.sources.agent_tools import ListSourcesTool, ReadSourceTool, SearchSourceTool
from evowiki.sources.fetch_url import Fetcher, FetchUrlTool
from evowiki.sources.reader import SourceReader

if TYPE_CHECKING:
    from evowiki.forge.sandbox import Sandbox

__all__ = [
    "build_tools",
]


def build_tools(*, pages: PageStore, kview: KView,
                search: SearchProvider | None = None, fetcher: Fetcher | None = None,
                names: Mapping[str, str] | None = None,
                more: Sequence[Tool] = (),
                sources: SourceReader | None = None,
                sandbox: Sandbox | None = None,
                memory: MemoryPorts | None = None,
                visual_checker: BlockChecker | None = None) -> dict[str, Tool]:
    """The tools for ONE turn of ONE user, keyed by name, plus `more` (the read and
    action tools of `WikiTools`: `tools.read_more`, `tools.actions`); with `sources`
    (the user's materials) also list_sources / read_source / search_source; with `sandbox` also
    run_python; with `memory` (cross-session memory) also search_memory / read_past_turn.

    Build once per turn for `ctx.user_id`: `kview` must be that user's K at the turn's as_of, and
    the result must never be cached across users or turns (read_k would show stale or another
    user's K). `pages` is scoped by `ctx.user_id` at call time.

    What F1 still supplies: `search` — omitted
    means Tavily from TAVILY_API_KEY (unset → omit web_search); `fetcher` —
    omitted means the guarded UrlFetcher; `names` — concept id → display name for read_k. Network
    control (confirming calls that carry page text, a per-turn network cap) is also F1's."""
    tools: list[Tool] = [
        SearchWikiTool(pages),
        ReadPageTool(pages),
        ReadKTool(kview, names, spoken=True),
    ]
    if search is not None or os.environ.get(TAVILY_ENV, "").strip():
        tools.append(WebSearchTool(search if search is not None else TavilyProvider.from_env()))
    tools += [
        FetchUrlTool(fetcher),
        ProposePageEditTool(pages),
        ShowVisualTool(checker=visual_checker or default_visual_checker()),
        *more,
    ]
    if sources is not None:
        tools += [ListSourcesTool(sources), ReadSourceTool(sources, image_pages=True),
                  SearchSourceTool(sources)]
    if sandbox is not None:
        tools.append(RunPythonTool(sandbox))
    if memory is not None:
        tools += [SearchMemoryTool(memory), ReadPastTurnTool(memory)]
        if memory.files is not None:
            tools += [ReadMemoryTool(memory), Grounded(RememberTool(memory))]
    return {t.spec.name: t for t in tools}
