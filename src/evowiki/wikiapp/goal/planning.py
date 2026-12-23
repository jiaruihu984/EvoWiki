"""Enter a region, decompose it or open a point for learning."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from datetime import datetime
from typing import TYPE_CHECKING, Any, Protocol

from evowiki.belief.aspects import AspectKView
from evowiki.goals.contracts import cell_id
from evowiki.goals.intake import (
    IntakeConcept,
    IntakeResult,
    IntakeScope,
    NodeSectionLink,
    SourceToc,
    decompose_one_level,
)
from evowiki.goals.page_fit import (
    COARSE_PURPOSE,
    FitStage,
    PageCardCandidate,
    PageFit,
    PageText,
    backfill_page_card,
    coarse_screen_fit,
    format_page_card_summary,
    judge_fit,
)
from evowiki.goals.page_fit import (
    PURPOSE as PAGE_FIT_PURPOSE,
)
from evowiki.goals.path import LEARNED_BANDS
from evowiki.goals.regions import GoalMap, MapNode, ordered, region_order
from evowiki.llm.run_context import traced_entry
from evowiki.runtime.llm_calls import CountingGateway
from evowiki.wikiapp.events import GoalMapSaved, PageFitSaved, PageRecord
from evowiki.wikiapp.goal_nodes import entered_nodes
from evowiki.wikiapp.kwrite import Ids, define_events, existing_refs
from evowiki.wikiapp.llm import GatewayJsonLLM
from evowiki.wikiapp.node_state import child_nodes as node_children
from evowiki.wikiapp.node_state import (
    enter_kind,
    fit_current,
    fit_key,
    foreign_parts,
    graph_children,
    live_page,
    marked,
    node_definition,
    pages_elsewhere,
)
from evowiki.wikiapp.page_version import (
    backfill_page_summary,
    is_summary_card_valid,
    page_card_fields,
    page_text_fingerprint,
)
from evowiki.wikiapp.repo import Repo, Snapshot, WikiConflict
from evowiki.wikiapp.state import WikiState, apply_event

if TYPE_CHECKING:
    from evowiki.wikiapp.page_fit_prefetch import PageFitPrefetcher

from .common import (
    DraftResult,
    _annotations,
    _draft,
    _evidenced,
    _graph_relations,
    _has_evidence,
    _intake_events,
    _topics,
    _Work,
)
from .diagnosis import _decision_log, _log_lines, _opening, _probe, _save_map
from .helpers import _goal_graph, _open_draft
from .lifecycle import DIAGNOSIS_OPEN, NO_PROBE_LINE, _finish, _open_or_finish, _sinks

# --- entering a node (on-demand decomposition) ----------------------------

def _ancestry(m: GoalMap, node: MapNode) -> tuple[tuple[str, str], ...]:
    """(id, name) of the node's ancestors on the map, nearest first."""
    out: list[tuple[str, str]] = []
    cur = m.node(node.parent) if node.parent is not None else None
    while cur is not None and all(cur.id != i for i, _ in out) and cur.id != node.id:
        out.append((cur.id, cur.name))
        cur = m.node(cur.parent) if cur.parent is not None else None
    return tuple(out)


def _covers(state: WikiState, n: MapNode) -> str:
    """What a node covers as the split prompt shows it: a block's covers, else its definition."""
    rec = state.graph.node(n.id)
    return n.scope or (rec.definition if rec is not None else "")


def _scope_for(state: WikiState, m: GoalMap, node: MapNode) -> IntakeScope:
    """The one-level split of `node` (intake@v31): its own level as siblings (the goal's
    top-level blocks for a block), the blocks above it as ancestors."""
    level = ([n for n in region_order(m) if n.parent is None] if node.parent is None
             else ordered(m.children(node.parent)))
    return IntakeScope(goal=f"{m.goal} · {node.name}", region_id=node.id, region_name=node.name,
                       scope=_covers(state, node), parent_goal=m.goal,
                       siblings=tuple((n.name, _covers(state, n)) for n in level),
                       ancestors=_ancestry(m, node), foreign=_foreign(state, m))


def _foreign(state: WikiState, m: GoalMap) -> tuple[str, ...]:
    """Node ids on other goals' maps and not on `m` (IntakeScope.foreign)."""
    own = {n.id for n in m.nodes}
    return tuple(sorted({n.id for g in state.maps.values() if g is not m for n in g.nodes} - own))


def _estimate_words(m: GoalMap, node: MapNode) -> tuple[str, ...]:
    """His own words S2 estimates from when it splits `node` (enter@v2): what he said about it
    (`said`), then what he said for the goal (`GoalMap.words`), each once. None — so nothing is
    estimated or asked — on a stated beginner's map (`beginner`) or when the node or a
    block above it is not to be diagnosed (`diagnose` False)."""
    if m.beginner or not node.diagnose or any(
            (n := m.node(i)) is not None and not n.diagnose for i, _ in _ancestry(m, node)):
        return ()
    return tuple(dict.fromkeys(x for x in (*node.said, *m.words) if x.strip()))


def _child_said(res: IntakeResult) -> dict[str, tuple[str, ...]]:
    """Per new part, his quotes the estimate kept on its cells (verbatim, in order): the part's
    `said`, so entering it later estimates its own parts from the same words."""
    out: dict[str, list[str]] = {}
    for o in res.observations:
        quotes = out.setdefault(o.cell.rpartition(".")[0], [])
        if o.quote and o.quote not in quotes:
            quotes.append(o.quote)
    return {c: tuple(q) for c, q in out.items()}


def _show_children(w: _Work, m: GoalMap, node: MapNode, ids: Sequence[str],
                   names: dict[str, str] | None = None,
                   said: dict[str, tuple[str, ...]] | None = None,
                   scopes: dict[str, str] | None = None) -> GoalMap:
    """The node entered on this map with these children under it (those not on it yet; `said`:
    his quotes per new child; `scopes`: what a reused child is about in this goal)."""
    kids, log = node_children(w.state, m, node, ids, names, said=said, scopes=scopes)
    after = m.replace(node.model_copy(update={"state": "expanded"}), *kids)
    return _save_map(w, m, _log_lines(after, log), "expanded")


def _point_prereqs(w: _Work, node_id: str) -> list[str]:
    """What a point needs first that K does not show learned: the graph's prerequisite edges
    into it (part_of and recommended do not count)."""
    kv = w.kview()
    out = []
    for p in dict.fromkeys(r.src for r in w.state.graph.relations
                           if r.kind == "prerequisite" and r.dst == node_id and r.src != node_id):
        cells = [cell_id(p, a) for a in kv.aspects(p)]
        if not cells or not all(kv.cell(c).band in LEARNED_BANDS for c in cells):
            out.append(p)
    return out


def _point_concept(w: _Work, m: GoalMap, cid: str, *, target: bool) -> IntakeConcept:
    rec = w.state.graph.node(cid)
    here = m.node(cid)
    scope = here.scope if here is not None and here.parent is not None else ""
    name = w.state.names[cid].name if cid in w.state.names else rec.name if rec else cid
    return IntakeConcept(
        id=cid, name=name, aspects=w.k.aspects(cid) if cid in w.k.concept_ids() else (),
        prereqs=w.k.prereqs(cid) if cid in w.k.concept_ids() else (),
        subitems=w.state.names[cid].subitems if cid in w.state.names else (),
        definition=scope or (rec.definition if rec is not None else ""), target=target, reused=True)


def _page_text(rec: PageRecord) -> PageText:
    """What the page says, for a judgement (the page has its body)."""
    page = rec.page
    assert page is not None
    o = page.outline
    return PageText(title=rec.title, profile=o.profile, sections=tuple(
        (s.heading, page.texts[s.id].body if s.id in page.texts else "") for s in o.sections))


def _written_for(state: WikiState, rec: PageRecord) -> str:
    """The goal a page was written for: its map's title, else the goal it was made with."""
    pid = rec.page_id
    for m in state.maps.values():
        if any(n.page_id == pid and pid not in _fit_pages(state, m)
               or (n.path_id in state.paths and pid in state.paths[n.path_id].page_ids) for n in m.nodes):
            return m.title or m.goal
    return rec.goal.split(" · ")[0]


def _fit_pages(state: WikiState, m: GoalMap) -> set[str]:
    """The pages this map only reuses."""
    return {f.page_id for f in state.page_fits.values() if f.map_id == m.map_id and f.verdict != "none"}


def _coarse_llm(llm_fn: Any) -> Any:
    """Normalize `role="planner"` -> `"generator"` on real `GatewayJsonLLM` (6-role routing uses
    `purpose_group(purpose) == "planner"` while `GatewayConfig.ref` selects generator vs verifier)."""
    if isinstance(llm_fn, GatewayJsonLLM):
        def _call(role: Any, purpose: str, prompt: str, schema: Any, **kw: Any) -> Any:
            mapped = "generator" if role == "planner" else role
            return llm_fn(mapped, purpose, prompt, schema, **kw)
        return _call
    return llm_fn


def _join_prefetched(
    repo: Repo,
    snap: Snapshot,
    user_id: str,
    m: GoalMap,
    node: MapNode,
    prefetcher: PageFitPrefetcher | None,
    account_gen_fn: Callable[[], int] | None,
) -> tuple[Snapshot, GoalMap, MapNode]:
    """Coalesce with an in-flight background prefetch for `(user_id, m, node)` if one is running.

    If a matching background evaluation is still in progress when the bounded wait expires, raises
    `PrefetchInProgress` (a recoverable `WikiConflict`) instead of launching a duplicate model call.
    """
    if prefetcher is None or not prefetcher.enabled:
        return snap, m, node
    from evowiki.wikiapp.page_fit_prefetch import PrefetchInProgress, prefetch_key

    pkey = prefetch_key(user_id, snap.state, m, node)
    if pkey is None:
        return snap, m, node
    expected_gen = account_gen_fn() if account_gen_fn is not None else None
    outcome = prefetcher.join_if_inflight(pkey, expected_gen=expected_gen)
    should_reload = False
    if outcome is not None:
        if outcome.in_progress:
            raise PrefetchInProgress(
                f"page_fit prefetch still in progress for {m.map_id}:{node.id}"
            )
        should_reload = bool(outcome.committed_pages) or outcome.discarded_reason == "already_cached"
    elif prefetcher.recently_committed(pkey, expected_gen=expected_gen):
        should_reload = True
    if should_reload:
        fresh = repo.load(user_id)
        fresh_m = fresh.state.maps.get(m.map_id)
        fresh_node = fresh_m.node(node.id) if fresh_m is not None else None
        if fresh_m is not None and fresh_node is not None:
            if (
                node.page_id is None
                and fresh_node.page_id is not None
                and live_page(fresh.state, fresh_m, fresh_node) is None
            ):
                fresh_node = fresh_node.model_copy(update={"page_id": None})
                fresh_m = fresh_m.replace(fresh_node)
            return fresh, fresh_m, fresh_node
    return snap, m, node


def _reused_page(w: _Work, m: GoalMap, node: MapNode, *,
                 judge_purpose: str = PAGE_FIT_PURPOSE,
                 coarse_purpose: str = COARSE_PURPOSE,
                 allow_secondary: bool = True,
                 repo: Repo | None = None) -> str | None:
    """An existing page that fits this goal's point, newest first (3-tier funnel + B7 +):
    1. Cached current `PageFit` entries are checked first (0 LLM calls):
       - Any live positive (`full`/`partial`) hit returns immediately with 0 LLM calls.
       - Settled negatives (`stage` in `full_text`, `coarse_rejected`) are skipped with 0 calls.
       - `coarse_unselected` entries (other candidates from a round whose top-1 pick later failed
         full-text verification) are NOT permanently poisoned and remain eligible for bounded
         secondary re-checking (`allow_secondary=True`) when no positive hit exists.
    2. When 1 candidate remains -> at most 1 full-text `judge_fit` call.
    3. When >= 2 candidates remain -> if `repo` is provided, lazily backfill missing/stale
       `PageSummaryCard`s ONCE via `backfill_page_summary`, then run 1 Listwise `coarse_screen_fit`
       call over 5-field Page Cards; if `best_page_id is None`, mark all as `coarse_rejected` and
       return None with 0 full-text calls; else mark others as `coarse_unselected` and judge ONLY
       `best_page_id` (<= 2 fit calls per invocation).
    Pages on this map, reading pages, unwritten or trashed ones are not candidates. No K evidence moves."""
    s = w.state
    candidates = pages_elsewhere(s, m, node.id)
    if not candidates:
        return None
    definition = node_definition(s, node.id)
    goal_label = m.title or m.goal
    ctx_key = fit_key(m, node, s)

    # Tier 1 / Tier 2 cache hit check first (0 LLM calls)
    uncached: list[str] = []
    secondary: list[str] = []
    for pid in candidates:
        fit = s.page_fits.get(f"{m.map_id}:{node.id}:{pid}")
        if fit is not None and fit_current(s, m, node, fit):
            if fit.verdict != "none":
                return pid
            if fit.stage == "coarse_unselected":
                secondary.append(pid)
        else:
            uncached.append(pid)

    pool = uncached if uncached else (secondary if allow_secondary else [])
    if not pool:
        return None

    def _run_judge(pid: str) -> PageFit:
        page = s.pages[pid]
        written_for = _written_for(s, page)
        extra = {"purpose": judge_purpose} if judge_purpose != PAGE_FIT_PURPOSE else {}
        verdict, why, note = judge_fit(
            w.llm(), goal=goal_label, point=node.name, definition=definition,
            scope=node.scope, page=_page_text(page), written_for=written_for,
            language=s.language, **extra,
        )
        fit = PageFit(map_id=m.map_id, node_id=node.id, page_id=pid,
                      page_version=page_text_fingerprint(page), context=ctx_key,
                      verdict=verdict, why=why, note=note, written_for=written_for,
                      stage="full_text")
        w.add(PageFitSaved(record=fit))
        return fit

    # Single candidate: direct full-text judge (<= 1 call)
    if len(pool) == 1:
        fit = _run_judge(pool[0])
        return pool[0] if fit.verdict != "none" else None

    # Lazily backfill missing/stale PageCards ONCE on legacy pages when `repo` is available
    if repo is not None:
        backfilled_any = False
        for pid in pool:
            rec = s.pages[pid]
            if is_summary_card_valid(rec, trashed=pid in s.trashed_pages):
                continue
            written_for = _written_for(s, rec)

            def _summarize(page_rec: PageRecord, _wf: str = written_for) -> str:
                out = backfill_page_card(
                    _coarse_llm(w.llm()),
                    page=_page_text(page_rec),
                    written_for=_wf,
                    language=s.language,
                )
                return format_page_card_summary(
                    written_for=out.written_for,
                    generality=out.generality,
                    bound_object=out.bound_object,
                    core_question=out.core_question,
                    headings=out.headings,
                )

            card = backfill_page_summary(
                repo, w.user_id, pid, _summarize,
                now=lambda: w.now, new_id=w.new_id,
            )
            if card is not None:
                backfilled_any = True
        if backfilled_any:
            fresh_snap = repo.load(w.user_id)
            w.snap = fresh_snap
            rebuilt = fresh_snap.state
            for ev in w.wiki:
                rebuilt = apply_event(rebuilt, ev)
            w.state = rebuilt
            s = w.state

    # Tier 3: >= 2 candidates -> 1 Listwise coarse screen over 5-field Page Cards + <= 1 full-text judge
    cards = tuple(
        PageCardCandidate(
            page_id=pid,
            title=s.pages[pid].title,
            **page_card_fields(
                s.pages[pid],
                written_for=_written_for(s, s.pages[pid]),
                trashed=pid in s.trashed_pages,
            ),
        )
        for pid in pool
    )
    coarse_extra = {"purpose": coarse_purpose} if coarse_purpose != COARSE_PURPOSE else {}
    coarse = coarse_screen_fit(
        _coarse_llm(w.llm()), goal=goal_label, point=node.name, definition=definition,
        scope=node.scope, candidates=cards, language=s.language, **coarse_extra,
    )
    chosen = coarse.best_page_id if coarse.best_page_id in pool else None
    reject_stage: FitStage = "coarse_unselected" if chosen is not None else "coarse_rejected"

    for pid in pool:
        if pid == chosen:
            continue
        page = s.pages[pid]
        rejected = PageFit(
            map_id=m.map_id, node_id=node.id, page_id=pid,
            page_version=page_text_fingerprint(page), context=ctx_key,
            verdict="none",
            why=coarse.reason or ("coarse_screen_not_selected" if chosen else "coarse_screen_rejected"),
            note="",
            written_for=_written_for(s, page),
            stage=reject_stage,
        )
        w.add(PageFitSaved(record=rejected))

    if chosen is None:
        return None
    final_fit = _run_judge(chosen)
    return chosen if final_fit.verdict != "none" else None


def _open_point(repo: Repo, snap: Snapshot, gw: CountingGateway, user_id: str, m: GoalMap,
                node: MapNode, *, now: datetime, new_id: Ids,
                prefetcher: PageFitPrefetcher | None = None,
                account_gen_fn: Callable[[], int] | None = None) -> DraftResult:
    """Open a point to learn (atomic, or not judged and with no parts: learned as one, never
    written back as atomic). Its path on this map → that path (0 calls). A page another goal wrote
    on it that fits → that page, no write (`_reused_page`; its page_id on this map node). Otherwise a draft over
    the point and the prerequisites K does not show learned (`_point_prereqs`): when K has
    evidence on every one of them no diagnosis runs and its pages are planned at once; else one
    probe round over them only (possibly no questions). The path hangs on this map node."""
    if node.path_id is not None and node.path_id in snap.state.paths:
        return DraftResult(draft=None, page_id=None, calls=0, path_id=node.path_id)
    if node.page_id is not None and node.page_id in snap.state.pages:
        if live_page(snap.state, m, node) is not None:
            return DraftResult(draft=None, page_id=node.page_id, calls=0)
        node = node.model_copy(update={"page_id": None})     # the page or the goal changed: judge again
        m = m.replace(node)
    snap, m, node = _join_prefetched(repo, snap, user_id, m, node, prefetcher, account_gen_fn)
    w = _Work(snap, gw, user_id, now=now, new_id=new_id)
    reused = _reused_page(w, m, node, repo=repo)
    if reused is not None:
        _save_map(w, m, m.replace(node.model_copy(update={"state": "expanded", "page_id": reused})),
                  "page_created")
        w.commit(repo)
        return DraftResult(draft=None, page_id=reused, calls=w.calls)
    kv_before = w.kview()
    ids = [node.id, *_point_prereqs(w, node.id)]
    concepts = tuple(_point_concept(w, m, c, target=c == node.id) for c in ids)
    missing = [c for c in concepts if c.id not in w.k.concept_ids()]
    if missing:
        w.add_aspect(define_events(missing, ts=now, new_id=new_id))
    goal = f"{m.goal} · {node.name}"
    res = IntakeResult(goal=goal, title=node.name, concepts=concepts, targets=(node.id,),
                       observations=(), dropped=(), resolutions=())
    opening = _opening(snap.state, m)
    levels = tuple(lv for lv in (opening.levels if opening is not None else ()) if lv.node in ids)
    draft = _draft(new_id("dr"), goal, res, map_id=m.map_id, region_id=node.id,
                   evidenced=_evidenced(kv_before, ids), levels=levels, sources=m.sources)
    entered = _save_map(w, m, m.replace(node.model_copy(update={"state": "expanded"})),
                        "expanded")
    if NO_PROBE_LINE in m.log or all(_has_evidence(kv_before, c) for c in ids if kv_before.aspects(c)):
        out = _finish(w, draft, entered, stored=False)        # K is enough, or he said no 摸底: no diagnosis
    else:
        r = _probe(w, draft, entered, ())
        entered = _save_map(w, entered, _decision_log(entered, r), "diagnosed")
        out = _open_or_finish(w, draft, entered, r)
    w.commit(repo)
    return out


def _member_concepts(w: _Work, region: MapNode) -> tuple[IntakeConcept, ...]:
    """A region's members as the draft's concepts (names, aspects and prerequisites from the
    wiki and K)."""
    out = []
    for c in region.members:
        out.append(IntakeConcept(
            id=c, name=w.state.names[c].name if c in w.state.names else c,
            aspects=w.k.aspects(c) if c in w.k.concept_ids() else (),
            prereqs=w.k.prereqs(c) if c in w.k.concept_ids() else (),
            subitems=w.state.names[c].subitems if c in w.state.names else (), reused=True))
    return tuple(out)


def _enter_members(repo: Repo, snap: Snapshot, gw: CountingGateway, user_id: str, m: GoalMap,
                   region: MapNode, *, now: datetime, new_id: Ids) -> DraftResult:
    """A region of an old goal's map (the all-at-once route, and S1's reading block before the
    reading mode: its members fixed when the goal was made; both routes are gone, their maps
    stay usable — reading-mode spec Q6): its members without evidence are probed, then its pages
    are planned over them. WikiConflict: its pages are planned."""
    if region.path_id is not None or region.page_id is not None:
        raise WikiConflict("这个区域已经排好页了")
    w = _Work(snap, gw, user_id, now=now, new_id=new_id)
    kv_before = w.kview()
    draft_id = new_id("dr")
    expanded = m.replace(region.model_copy(update={"state": "expanded"}))
    concepts = _member_concepts(w, region)
    res = IntakeResult(goal=f"{m.goal} · {region.name}", title=region.name, concepts=concepts,
                       targets=_sinks(concepts), observations=(), dropped=(), resolutions=())
    w.add(GoalMapSaved(record=expanded, action="expanded"))
    opening = _opening(snap.state, m)                  # its levels for these members
    ids = {c.id for c in res.concepts}
    levels = tuple(lv for lv in (opening.levels if opening is not None else ()) if lv.node in ids)
    draft = _draft(draft_id, res.goal, res, map_id=m.map_id, region_id=region.id,
                   evidenced=_evidenced(kv_before, [region.id, *ids]), levels=levels,
                   sources=m.sources)
    r = _probe(w, draft, expanded, ())
    expanded = _save_map(w, expanded, _decision_log(expanded, r), "diagnosed")
    out = _open_or_finish(w, draft, expanded, r)
    w.commit(repo)
    return out


class EnterSources(Protocol):
    """The materials an entered block is split with (the DB one is
    goal_sources.PooledEnterSources)."""

    def block_tocs(self, user_id: str, source_ids: Sequence[str],
                   node_ids: Sequence[str]) -> list[SourceToc]:
        """The goal's materials' TOCs trimmed to the sections linked to the first of `node_ids`
        that has links (the node, then its ancestors), with their subsections; [] when none
        has any."""
        ...

    def write_links(self, conn: Any, user_id: str, links: Sequence[NodeSectionLink],
                    now: datetime) -> None:
        """Writes the parts' links inside the split's commit."""
        ...


@traced_entry("decompose", subject="region_id", input=lambda a: {"map_id": a["map_id"]})
def enter_region(repo: Repo, gw: CountingGateway, user_id: str, map_id: str, region_id: str, *,
                 now: datetime, new_id: Ids, sources: EnterSources | None = None,
                 prefetcher: PageFitPrefetcher | None = None,
                 account_gen_fn: Callable[[], int] | None = None,
                 cancelled_fn: Callable[[], bool] | None = None,
                 ) -> DraftResult:
    """Enter any node of a goal map (what it does is
    `node_state.enter_kind`, never the map node's kind):
    - not atomic, not expanded → ONE call (S2, goals.enter, enter@v2: the block's own level and
      the blocks above it; an invalid split is asked once more, then IntakeError and nothing is
      written) splits it one level and estimates from his own words (`_estimate_words`) which
      cells of the parts he knows (verbatim quotes only, K self-reports; each part keeps its
      quotes as `said`), the parts with the model's `atomic` go into the graph under it and
      onto this map (not entered yet), the node is marked not atomic; nothing is diagnosed or
      planned: the result is the map (`map_id`), its parts wait for the learner to pick one.
      With `sources` and a goal made from materials, the split sees the sections linked to the
      node (else its nearest linked ancestor; `GoalMap.material_use` reference: only linked,
      else followed) and the parts' section links are written in the same commit (by "enter");
    - expanded (the graph has its parts) → its parts are put on this map when missing, 0 calls,
      the map; parts only another goal's split made do not come over: this goal's first entry
      splits the node itself, one call (`node_state.foreign_parts`);
    - a point (atomic, or not judged with no parts) → `_open_point`.
    When `prefetcher` is provided and enabled, expanding a region schedules bounded Tier-2
    `page_fit` prefetch for the revealed children, and opening a point coalesces with any
    matching in-flight prefetch.
    A diagnosis of the node still open is returned as it is (0 calls). LookupError: no such map
    or node. A node K shows known can be entered like any other (known is a state, not a lock;
    entering writes nothing to K): the goal's own next step skips it, the learner may not."""
    snap = repo.load(user_id)
    m = snap.state.maps.get(map_id)
    node = m.node(region_id) if m is not None else None
    if m is None or node is None:
        raise LookupError(f"没有这个区域：{map_id} / {region_id}")
    open_ = _open_draft(snap.state, map_id, region_id)
    if open_ is not None:
        return DraftResult(draft=open_, page_id=None, calls=0, open=True)
    if _open_draft(snap.state, map_id, None) is not None:
        raise WikiConflict(DIAGNOSIS_OPEN)
    if node.kind == "region" and node.members:
        return _enter_members(repo, snap, gw, user_id, m, node, now=now, new_id=new_id)
    case = enter_kind(snap.state, m, node)
    if case == "learn":
        return _open_point(repo, snap, gw, user_id, m, node, now=now, new_id=new_id,
                           prefetcher=prefetcher, account_gen_fn=account_gen_fn)
    # another goal has a page on this point: whether this goal's split calls it atomic does not decide reuse, the page is judged first
    if node.state != "expanded" and pages_elsewhere(snap.state, m, node.id):
        snap, m, node = _join_prefetched(repo, snap, user_id, m, node, prefetcher, account_gen_fn)
        w = _Work(snap, gw, user_id, now=now, new_id=new_id)
        reused = _reused_page(w, m, node, repo=repo)
        if reused is not None:
            _save_map(w, m, m.replace(node.model_copy(update={"state": "expanded", "page_id": reused})), "page_created")
            w.commit(repo)
            return DraftResult(draft=None, page_id=reused, calls=w.calls)
    else:
        w = _Work(snap, gw, user_id, now=now, new_id=new_id)
    foreign = foreign_parts(snap.state, m, node)
    if case == "children" and (node.state == "expanded" or not foreign):
        shown_kids = [c for c in graph_children(snap.state, node.id) if c not in foreign]
        _show_children(w, m, node, shown_kids)
        w.commit(repo)
        if prefetcher is not None and shown_kids:
            prefetcher.schedule_for_nodes(
                repo, gw, user_id, map_id, shown_kids,
                now_fn=lambda: now, new_id=new_id, account_gen_fn=account_gen_fn,
                cancelled_fn=cancelled_fn,
            )
        return DraftResult(draft=None, page_id=None, calls=0, map_id=map_id)
    scope = _scope_for(snap.state, m, node)
    # S2 (one call): his conditions for the goal shape the split; his own words are what the
    # same call estimates from (`_estimate_words`: none for a block not to diagnose); the
    # block's linked sections, when the goal has materials
    tocs: list[SourceToc] = []
    if sources is not None and m.sources:
        g = snap.state.graph
        chain = [node.id, *(g.ancestors(node.id) if g.node(node.id) is not None else ())]
        tocs = sources.block_tocs(user_id, m.sources, chain)
    llm = w.llm("enter", goal=scope.goal, sources=tocs)
    above = {node.id, *(i for i, _ in scope.ancestors), *scope.blocked}
    res = decompose_one_level(llm, scope.goal, _estimate_words(m, node),
                 existing_refs(snap.state, snap.k), evidence_ref=f"goal:{map_id}:{node.id}",
                 language=snap.state.language, scope=scope, limits=m.limits,
                 annotations=_annotations(snap.state, AspectKView(snap.k, now)),
                 topics=_topics(snap.state), graph_relations=_graph_relations(snap.state),
                 sources=tocs, mode="reference" if m.material_use == "reference" else "follow",
                 shown=entered_nodes(snap.state, m, node.id, scope),
                 resolve=lambda points: llm.resolve(points, exclude=above))
    _intake_events(w, res)
    flag = marked(w.state, {node.id: False}, {node.id: node.name})
    if flag is not None:
        w.add(flag)
    kids, child_log = node_children(
        w.state, m, node, [c.id for c in res.concepts], {c.id: c.name for c in res.concepts},
        said=_child_said(res), scopes={c.id: c.in_goal for c in res.concepts if c.in_goal})
    expanded = _log_lines(m.replace(node.model_copy(update={"state": "expanded"}), *kids), child_log)
    _goal_graph(w, res.model_copy(update={"regions": ()}), {}, parent=(node.id, node.name),
                layout_map=expanded)
    _save_map(w, m, expanded, "expanded")
    links = res.links
    w.commit(repo, [lambda conn: sources.write_links(conn, user_id, links, now)]
             if sources is not None and links else ())
    if prefetcher is not None and kids:
        prefetcher.schedule_for_nodes(
            repo, gw, user_id, map_id, [k.id for k in kids],
            now_fn=lambda: now, new_id=new_id, account_gen_fn=account_gen_fn,
            cancelled_fn=cancelled_fn,
        )
    return DraftResult(draft=None, page_id=None, calls=w.calls, map_id=map_id, links=links)
