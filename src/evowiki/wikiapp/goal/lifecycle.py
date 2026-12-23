"""Finish, resume, answer or stop a draft and save its path."""

from collections.abc import Mapping, Sequence
from datetime import UTC, datetime

from evowiki.belief.aspects import AspectKView
from evowiki.goals.contracts import Observation
from evowiki.goals.diagnostic import IDK
from evowiki.goals.intake import IntakeConcept, IntakeRelation, IntakeResult
from evowiki.goals.path import (
    LearningPath,
    goal_key,
    plan_path,
)
from evowiki.goals.probe import (
    ProbeQuestion,
    ProbeRound,
    answer_text,
    check_answers,
    probe_observations,
)
from evowiki.goals.regions import GoalMap, MapNode, covered
from evowiki.goals.selfreport import MEANS_CLAIM
from evowiki.goals.selfreport import self_observations as self_report_observations
from evowiki.runtime.llm_calls import (
    LLM_BUDGET,
    LLM_FAILURES,
    LLM_UNAVAILABLE,
    CountingGateway,
    LLMFailed,
    LLMUnavailable,
)
from evowiki.wikiapp.events import (
    Draft,
    DraftClosed,
    DraftCreated,
    PathRecord,
    PathSaved,
    ProbeAnswered,
    RoughMarked,
)
from evowiki.wikiapp.kwrite import IDK_LABEL, Ids, answer_label, observation_events
from evowiki.wikiapp.path_trace import traced_plan
from evowiki.wikiapp.repo import Repo, Snapshot, WikiConflict, WikiInvalid
from evowiki.wikiapp.state import WikiState

from .common import OLD_DRAFT, DraftResult, _existing_lines, _has_evidence, _taught, _Work
from .diagnosis import (
    _decision_log,
    _draft_region,
    _log_lines,
    _node_cells,
    _probe,
    _probe_nodes,
    _round_log,
    _save_map,
)

# --- finish ----------------------------------------------------------------------------------

def _sinks(concepts: Sequence[IntakeConcept]) -> tuple[str, ...]:
    """Concepts nothing else among `concepts` builds on (the fallback targets)."""
    ids = {c.id for c in concepts}
    used = {p for c in concepts for p in c.prereqs if p in ids}
    return tuple(c.id for c in concepts if c.id not in used) or (concepts[-1].id,)


def order_relations(state: WikiState, ids) -> tuple[IntakeRelation, ...]:
    """The graph's prerequisite and recommended relations among `ids`, with `verified`: the
    path's ordering edges (goals.path: hard only when a verified prerequisite, else soft)."""
    ids = set(ids)
    return tuple(IntakeRelation(kind=r.kind, src=r.src, dst=r.dst, phrase=r.phrase,
                                verified=r.verified)
                 for r in state.graph.relations
                 if r.kind in ("prerequisite", "recommended") and r.src in ids and r.dst in ids)


def _path_for(w: _Work, draft: Draft, concepts: Sequence[IntakeConcept],
              targets: Sequence[str]) -> tuple[str, LearningPath | None]:
    """The path id, and a freshly planned path (None: a path with this goal key is stored). The
    path model sees the user's existing pages and paths; the order sees the graph's prerequisite
    and recommended edges among the concepts (`order_relations`)."""
    res = IntakeResult(goal=draft.goal, title=draft.title, concepts=tuple(concepts),
                       targets=tuple(targets), observations=(), dropped=(), resolutions=(),
                       relations=order_relations(w.state, (c.id for c in concepts)))
    key_id = f"path-{goal_key(draft.goal, res.targets)}"
    if key_id in w.state.paths:
        return key_id, None
    return key_id, traced_plan(w.user_id, key_id, w.llm(goal=draft.goal), lambda llm: plan_path(
        res, w.kview(), llm, language=w.state.language, existing=_existing_lines(w.state),
        taught=_taught(w.state)))


def _save_path(w: _Work, draft: Draft, path: LearningPath) -> None:
    w.add(PathSaved(record=PathRecord(path=path,
                                      page_ids=(None,) * len(path.pages), created_at=w.now,
                                      sources=draft.sources),
                    action="planned"))


def _finish(w: _Work, draft: Draft, m: GoalMap | None, *, stored: bool,
            outcome: str = "answered") -> DraftResult:
    """The draft's outcome (module doc); `stored`: the draft is in the log and gets closed."""
    path_id = map_id = None
    if m is not None and draft.region_id is None:
        map_id = m.map_id
    elif m is not None:
        region = _draft_region(m, draft)
        subs = {n.id for n in m.children(region.id) if n.kind == "region"}
        concepts = [c for c in draft.concepts if c.id not in subs]
        if concepts:
            ids = {c.id for c in concepts}
            targets = [t for t in draft.targets if t in ids] or list(_sinks(concepts))
            path_id, path = _path_for(w, draft, concepts, targets)
            if path is not None:
                _save_path(w, draft, path)
            _save_map(w, m, m.replace(region.model_copy(update={"path_id": path_id})),
                      "path_planned")
        else:
            map_id = m.map_id                     # only sub-regions: those are entered next
    else:                                         # a draft with no map: refused at load
        raise WikiConflict(OLD_DRAFT)
    if stored:
        w.add(DraftClosed(draft_id=draft.draft_id, outcome=outcome, path_id=path_id,
                          map_id=map_id))
    return DraftResult(draft=draft, page_id=None, calls=w.calls, path_id=path_id, map_id=map_id)


MODEL_FAILED = (LLMFailed, LLMUnavailable, *LLM_FAILURES, *LLM_UNAVAILABLE, *LLM_BUDGET)


def _finish_answered(w: _Work, repo: Repo, draft: Draft, m: GoalMap | None) -> DraftResult:
    """The end after his last answer or mark. When the path cannot be planned now, what he answered is
    saved all the same: the same call again (or a skip) finishes the draft without asking anew."""
    try:
        return _finish(w, draft, m, stored=True)
    except MODEL_FAILED:
        if w.wiki or w.aspect:                # planning comes before any record of the finish
            w.commit(repo)
        raise


def _finish_now(repo: Repo, gw: CountingGateway | None, user_id: str, draft: Draft, snap: Snapshot, *,
                now: datetime, new_id: Ids) -> DraftResult:
    """A draft whose last round is over but which could not be finished then."""
    w = _Work(snap, gw, user_id, now=now, new_id=new_id)
    out = _finish(w, draft, w.state.maps.get(draft.map_id) if draft.map_id else None, stored=True)
    w.commit(repo)
    return out


def _open_or_finish(w: _Work, draft: Draft, m: GoalMap | None, r: ProbeRound) -> DraftResult:
    """A first round with a pick stores the draft; a done one finishes at once."""
    draft = draft.model_copy(update={"rounds": (r,)})
    if not r.done:
        w.add(DraftCreated(draft=draft))
        return DraftResult(draft=draft, page_id=None, calls=w.calls, open=True)
    return _finish(w, draft, m, stored=False)


def draft_status(repo: Repo, user_id: str, draft_id: str) -> DraftResult:
    """GET /wiki/goals/{draft_id} (the learn view after the assistant created the goal): an open
    draft with its current round, or what it finished as — read back from what the state keeps
    (the closed draft's outcome is not stored on its own): a map draft → its map; a region draft
    → the region's path or page on the map (only sub-regions left → the map). 0 LLM calls.
    LookupError: no such draft; WikiConflict: a draft from before S1 (OLD_DRAFT), or a result the
    state no longer has (fail closed: never a guessed answer)."""
    st = repo.load(user_id).state
    draft = st.drafts.get(draft_id)
    if draft is None:
        raise LookupError(f"没有这个草稿：{draft_id}")
    if not draft.rounds or draft.map_id is None:
        raise WikiConflict(OLD_DRAFT)
    if draft_id not in st.closed_drafts:
        return DraftResult(draft=draft, page_id=None, calls=0, open=True)
    m = st.maps.get(draft.map_id)
    if m is not None and draft.region_id is None:
        return DraftResult(draft=draft, page_id=None, calls=0, map_id=m.map_id)
    if m is not None:
        region = m.node(draft.region_id or "")
        if region is not None and (region.path_id or region.page_id):
            return DraftResult(draft=draft, page_id=None if region.path_id else region.page_id,
                               calls=0, path_id=region.path_id)
        if region is not None:
            return DraftResult(draft=draft, page_id=None, calls=0, map_id=m.map_id)
    raise WikiConflict("这个草稿的结果已经不在了")


def _load_open(snap: Snapshot, draft_id: str) -> Draft:
    draft = snap.state.drafts.get(draft_id)
    if draft is None:
        raise LookupError(f"没有这个草稿：{draft_id}")
    if draft_id in snap.state.closed_drafts:
        raise WikiConflict("这个草稿已经答过或跳过了")
    if not draft.rounds or draft.map_id is None:
        raise WikiConflict(OLD_DRAFT)
    return draft


def _answer_events(w: _Work, draft: Draft, r: ProbeRound, answers: Sequence[int],
                   round_index: int) -> None:
    m = w.state.maps.get(draft.map_id) if draft.map_id else None
    cells = {n.id: n.cells for n in _probe_nodes(w, draft, m)}
    obs = probe_observations(r, answers, draft_id=draft.draft_id, round_index=round_index,
                             cells=cells)
    by_ref: dict[str, tuple[ProbeQuestion, int]] = {}
    for i, qa in enumerate(zip(r.questions, answers, strict=True)):
        for prefix in ("probe", "probeself"):
            by_ref[f"{prefix}:{draft.draft_id}:{round_index}:{i}"] = qa

    def text(o: Observation) -> str:
        q, a = by_ref[o.evidence_ref]
        return q.stem if a == IDK else q.options[a]

    def label(o: Observation) -> str:
        q, a = by_ref[o.evidence_ref]
        return answer_label(q.stem, IDK_LABEL if a == IDK else answer_text(q, a))

    w.add_aspect(observation_events(obs, ts=w.now, new_id=w.new_id, note_text=text,
                                    note_label=label))


def answer_check(repo: Repo, gw: CountingGateway | None, user_id: str, draft_id: str,
                 pick_id: str, question: ProbeQuestion, answer: int, *, now: datetime,
                 new_id: Ids) -> DraftResult:
    """The learner's answer (-1 = 不知道) to the question the assistant wrote on the draft's open
    pick: evidence on the pick's cell(s), then the next pick or the end (finished: the
    path / map / page, as before). No model call here, but finishing may plan a path (goals.path).
    LookupError: no such draft; WikiConflict: closed, or `pick_id` is not the open pick (answered
    already, or an older one); WikiInvalid: the question does not fit the pick or the answer is
    out of range."""
    snap = repo.load(user_id)
    draft = _load_open(snap, draft_id)
    r = draft.rounds[-1] if draft.rounds else None
    if r is not None and r.done and any(x.pick is not None and x.pick.pick_id == pick_id and x.answers is not None
                                        for x in draft.rounds):
        return _finish_now(repo, gw, user_id, draft, snap, now=now, new_id=new_id)
    if r is None or r.done or r.pick is None or r.answers is not None:
        raise WikiConflict("这个摸底现在没有在等的题")
    if r.pick.pick_id != pick_id:
        raise WikiConflict("这道题已经问过了，或者不是现在这一题")
    if question.node != r.pick.node or (r.pick.cell and question.cell != r.pick.cell):
        raise WikiInvalid("这道题不是这一轮选中的点")
    asked = r.model_copy(update={"questions": (question,)})
    if (problem := check_answers(asked, (answer,))) is not None:
        raise WikiInvalid(problem)
    w = _Work(snap, gw, user_id, now=now, new_id=new_id)
    index = len(draft.rounds)
    _answer_events(w, draft, asked, (answer,), index)
    m = w.state.maps.get(draft.map_id) if draft.map_id else None
    rounds = (*draft.rounds[:-1], asked.model_copy(update={"answers": (answer,)}))
    nxt = _probe(w, draft, m, rounds)
    w.add(ProbeAnswered(draft_id=draft_id, round_index=index, answers=(answer,),
                        next_round=nxt, questions=(question,)))
    if m is not None:
        after = _round_log(w, draft, m, asked, (answer,), index)
        m = _save_map(w, m, _decision_log(after, nxt), "diagnosed")
    draft = w.state.drafts[draft_id]
    answered = ((question, answer),)
    if not nxt.done:
        out = DraftResult(draft=draft, page_id=None, calls=w.calls, open=True, answered=answered)
    else:
        res = _finish_answered(w, repo, draft, m)
        out = DraftResult(draft=draft, page_id=res.page_id, calls=w.calls, path_id=res.path_id,
                          map_id=res.map_id, answered=answered)
    w.commit(repo)
    return out


# --- the 摸底 grid (ask_rough) ----------------------------------------------------------------

ROUGH_QUOTE = {"know": "掌握", "partly": "熟悉", "forgot": "学过但忘了", "dont": "不会"}


def _open_round(draft: Draft) -> ProbeRound | None:
    r = draft.rounds[-1] if draft.rounds else None
    return r if r is not None and not r.done and r.pick is not None and r.answers is None else None


def known_before(kv: AspectKView, m: GoalMap, n: MapNode) -> bool:
    """K already has his word or an answer on this block (a shared block of an earlier goal): it comes in as it is, never asked again."""
    return any(_has_evidence(kv, c) for c in covered(m, n))


def rough_blocks(snap: Snapshot, draft_id: str | None = None, now: datetime | None = None
                 ) -> tuple[str, list[tuple[str, str]]] | None:
    """The open diagnosis (`draft_id`, else the newest open one with a pick) and the blocks its
    摸底 grid shows: the goal map's top-level blocks the goal record diagnoses (`diagnose`) and K has no
    evidence on, for the map's opening diagnosis only: what he marked, typed or was asked never comes back; what he left
    does (he went elsewhere and came back). None: no open diagnosis; an empty list: nothing to
    mark (a stated beginner's goal, a block's own diagnosis, every block answered)."""
    state = snap.state
    ids = [draft_id] if draft_id else list(reversed(list(state.drafts)))
    for d in ids:
        draft = state.drafts.get(d)
        if draft is None or d in state.closed_drafts or _open_round(draft) is None:
            continue
        m = state.maps.get(draft.map_id) if draft.map_id else None
        if m is None or draft.region_id is not None:
            return d, []
        kv = snap.kview(now or datetime.now(UTC))
        asked = {r.pick.node for r in draft.rounds if r.pick is not None and r.answers is not None}
        return d, [(n.id, n.name) for n in m.children(None)
                   if n.kind == "region" and n.diagnose and n.id not in draft.rough and n.id not in asked and not known_before(kv, m, n)]
    return None


def record_rough(repo: Repo, gw: CountingGateway | None, user_id: str, draft_id: str,
                 call_id: str, marks: Mapping[str, str], *, names: Mapping[str, str] | None = None,
                 now: datetime, new_id: Ids) -> DraftResult:
    """His 摸底 grid (ask_rough call `call_id`): each marked block is one self-report on the cells
    it covers (the self-report table: know → can_do, partly → partly, dont → never; quote = the
    mark he chose), the marks are kept on the draft (a block marked dont is taught as it is: no
    question about it or its points), and the open round is picked again. Finished (every block
    decided): the draft's outcome, as answer_check. Idempotent per call id (a second call with
    the same id records nothing). LookupError: no such draft; WikiConflict: no open pick;
    WikiInvalid: a mark on something that is not one of the grid's blocks."""
    snap = repo.load(user_id)
    seen = snap.state.drafts.get(draft_id)
    if (seen is not None and call_id in seen.rough_calls and draft_id not in snap.state.closed_drafts
            and seen.rounds and seen.rounds[-1].done):
        return _finish_now(repo, gw, user_id, seen, snap, now=now, new_id=new_id)
    if seen is not None and call_id in seen.rough_calls:
        return DraftResult(draft=seen, page_id=None, calls=0,
                           open=draft_id not in snap.state.closed_drafts)
    draft = _load_open(snap, draft_id)
    if _open_round(draft) is None:
        raise WikiConflict("这个摸底现在没有在等的题")
    m = snap.state.maps.get(draft.map_id) if draft.map_id else None
    if m is None or draft.region_id is not None:
        raise WikiInvalid("这个摸底没有摸底表")
    blocks = {n.id: n for n in m.children(None) if n.kind == "region" and n.diagnose}
    bad = [b for b, v in marks.items() if b not in blocks or v not in ROUGH_QUOTE]
    if bad:
        raise WikiInvalid(f"摸底表里没有这一块：{bad[0]}")
    w = _Work(snap, gw, user_id, now=now, new_id=new_id)
    kv = w.kview()
    obs = []
    for b, v in marks.items():
        cells = _node_cells(kv, covered(m, blocks[b]))
        obs += self_report_observations(MEANS_CLAIM[v], cells, quote=ROUGH_QUOTE[v],
                                        evidence_ref=f"rough:{draft_id}:{call_id}:{b}")
    names = names or {}
    labels = {o.evidence_ref: f"摸底：{names.get(o.evidence_ref.rsplit(':', 1)[1], '')}"
              for o in obs}
    w.add_aspect(observation_events(obs, ts=now, new_id=new_id,
                                    note_label=lambda o: labels[o.evidence_ref]))
    marked = draft.model_copy(update={"rough": {**draft.rough, **marks}, "rough_calls": (*draft.rough_calls, call_id)})
    nxt = _probe(w, marked, m, draft.rounds[:-1])
    w.add(RoughMarked(draft_id=draft_id, call_id=call_id, marks=dict(marks), next_round=nxt))
    draft = w.state.drafts[draft_id]
    if not nxt.done:
        out = DraftResult(draft=draft, page_id=None, calls=w.calls, open=True)
    else:
        m = w.state.maps.get(draft.map_id) if draft.map_id else None
        res = _finish_answered(w, repo, draft, m)
        out = DraftResult(draft=draft, page_id=res.page_id, calls=w.calls, path_id=res.path_id,
                          map_id=res.map_id)
    w.commit(repo)
    return out


NO_PROBE_LINE = "他说不用摸底，这个目标后面也不再问"
DIAGNOSIS_OPEN = "这个目标的摸底还没做完，答完或跳过才能开始学"


def stop_draft(repo: Repo, gw: CountingGateway | None, user_id: str, draft_id: str, *,
               now: datetime, new_id: Ids) -> DraftResult:
    """「够了，开始学」 / skip: finish now, no evidence from the open round (`_load_open`'s
    refusals)."""
    snap = repo.load(user_id)
    draft = _load_open(snap, draft_id)
    if draft.rounds[-1].done:                     # nothing left to skip: only the end is missing
        return _finish_now(repo, gw, user_id, draft, snap, now=now, new_id=new_id)
    w = _Work(snap, gw, user_id, now=now, new_id=new_id)
    m = w.state.maps.get(draft.map_id) if draft.map_id else None
    if m is not None and NO_PROBE_LINE not in m.log:
        m = _save_map(w, m, _log_lines(m, [NO_PROBE_LINE]), "expanded")
    out = _finish(w, draft, m, stored=True, outcome="stopped")
    w.commit(repo)
    return out
