"""The ids behind what a tool's argument names (`agent.refs`), over the user's snapshot: pages, goals,
paths, sections, cards, cells, materials. An argument left out is filled here when only one thing
fits (the open page, the only goal); otherwise the refusal lists what there is."""

from collections.abc import Sequence
from typing import Any

from evowiki.agent.read_page import section_ref as section_id
from evowiki.agent.refs import Named, NotNamed, find, only
from evowiki.sources.agent_tools import source_ref as source_id
from evowiki.wikiapp.path_edits import map_paths
from evowiki.wikiapp.review import card_id
from evowiki.wikiapp.review_cards import find_card
from evowiki.wikiapp.state import WikiState

__all__ = ["cards", "cells", "goal_id", "goals", "maps", "page_id", "pages", "path_id", "section_id", "source_id"]


def pages(state: WikiState) -> list[Named]:
    return [Named(p, (r.title,)) for p, r in state.pages.items() if p not in state.trashed_pages]


def page_id(state: WikiState, ref: str | None, current: str | None) -> str:
    """The page `ref` names; left out: the page he has open."""
    if ref is None:
        if current is None:
            raise NotNamed("他现在没有打开的页面，要说明是哪一页（写标题就行）；不知道就先用 search_wiki 查。")
        return current
    return find(ref, pages(state), "页面")


def maps(state: WikiState) -> list[Named]:
    return [Named(i, tuple(dict.fromkeys(x for x in (m.title, m.goal) if x))) for i, m in state.maps.items()]


def goals(state: WikiState) -> list[Named]:
    """The goals as he knows them: the big goals, and the paths that belong to none of them."""
    of_maps = {p for m in state.maps for p in map_paths(state, m)}
    return maps(state) + [Named(i, (r.path.goal,)) for i, r in state.paths.items()
                          if i not in state.maps and i not in of_maps]


def goal_id(state: WikiState, ref: str | None, *, big: bool = False) -> str:
    """The goal `ref` names; left out: the only one. `big`: a goal with blocks (a map) only."""
    items = maps(state) if big else goals(state)
    if ref is None:
        return only(items, "目标", "goal_id")
    if not big and ref in state.paths:
        return ref
    return find(ref, items, "目标")


def path_id(state: WikiState, ref: str) -> str:
    """The path `ref` names: its id, its goal, or a big goal that has one path."""
    if ref in state.paths:
        return ref
    items = [Named(i, (r.path.goal,)) for i, r in state.paths.items()]
    try:
        return find(ref, items, "学习路径")
    except NotNamed:
        try:
            own = map_paths(state, find(ref, maps(state), "目标"))
        except NotNamed:
            own = []
        if len(own) != 1:
            raise
        return own[0]


def cards(state: WikiState) -> list[Named]:
    """Every review card that can come up, by its question, its section and its page."""
    out = []
    for pid in state.page_order:
        rec = state.pages[pid]
        if rec.page is None or pid in state.trashed_pages:
            continue
        for s in rec.page.outline.sections:
            for mode in ("cue", "check"):
                card = find_card(state, card_id(pid, s.id, mode))
                if card is not None:
                    asks = rec.page.texts[s.id].cue if mode == "cue" else s.check.stem  # type: ignore[union-attr]
                    out.append(Named(card_id(pid, s.id, mode), (asks, s.heading, rec.title)))
    return out


def cells(state: WikiState, k: Any, refs: Sequence[str]) -> list[str]:
    """The cells `refs` name: a cell id, or a point (id or name) for all of its cells."""
    known = {c: [f"{c}.{getattr(x, 'value', x)}" for x in k.aspects(c)] for c in k.concept_ids()}
    every = {x for xs in known.values() for x in xs}
    points = [Named(c, (state.names[c].name,) if c in state.names else ()) for c in known]
    out: list[str] = []
    for ref in refs:
        out += [ref] if ref in every else known[find(ref, points, "知识点")]
    return list(dict.fromkeys(out))
