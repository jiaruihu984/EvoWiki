from collections.abc import Sequence
from typing import Any, Literal

from pydantic import Field, ValidationError

from evowiki.actions.ledger import ActionRefused
from evowiki.agent.refs import Named, find
from evowiki.agent.tools import ActionItem, ToolContext
from evowiki.assistant.tools import names
from evowiki.bot.executors_assistant import path_fingerprint
from evowiki.bot.executors_graph import graph_fingerprint
from evowiki.bot.section_visual import validate_target
from evowiki.contracts.intake import IntakeError
from evowiki.nodes.model import Relation
from evowiki.plain_text import norm_name
from evowiki.wikiapp.node_split import named_split
from evowiki.wikiapp.page_version import page_fingerprint
from evowiki.wikiapp.path_order import shown, stored_index
from evowiki.wikiapp.repo import Snapshot
from evowiki.wikiapp.state import WikiState

from .common import (
    _A,
    ActionDeps,
    Plan,
    Refused,
    _clip_title,
    _step_key,
    items_of,
)

# ---- lookups in a snapshot ----

def _path_of(state: WikiState, path_id: str | None, ref: str | None = None):
    """(path id, record): by id; else the one path whose shown rows contain `ref`; else the only
    path."""
    if path_id is not None:
        pid = names.path_id(state, path_id)
        return pid, state.paths[pid]
    if ref is not None:
        hits = [(pid, rec) for pid, rec in state.paths.items() if _find_rows(rec, [ref])]
        if len(hits) == 1:
            return hits[0]
        if len(hits) > 1:
            raise Refused(f"「{ref}」在好几条路径上，要用 path_id 说明是哪一条：{_paths_of(hits)}")
        raise Refused(f"路径上没有「{ref}」")
    if len(state.paths) == 1:
        pid = next(iter(state.paths))
        return pid, state.paths[pid]
    if not state.paths:
        raise Refused("还没有学习路径")
    raise Refused(f"要用 path_id 说明是哪条学习路径（写名字就行）：{_paths_of(state.paths.items())}")


def _paths_of(found) -> str:
    return "；".join(f"{pid}「{rec.path.goal}」" for pid, rec in list(found)[:8])


def _find_rows(rec, refs: Sequence[str]):
    """The shown rows named by `refs` (row key, page id or an exact title that is unique), in the
    order of `refs`; an unknown reference is `Refused` (callers) / [] when asked by `_path_of`."""
    rows = shown(rec)
    out = []
    for ref in (r.strip().strip("《》「」") for r in refs):
        hit = next((r for r in rows if r.key == ref), None)
        if hit is None:
            hit = next((r for r in rows if rec.page_ids[stored_index(rec, r.key)] == ref), None)
        if hit is None:
            same = [r for r in rows if norm_name(r.title) == norm_name(ref)]
            hit = same[0] if len(same) == 1 else None
        if hit is None:
            return []
        out.append(hit)
    return out


def _rows(rec, refs: Sequence[str]):
    got = _find_rows(rec, refs)
    if not got:
        bad = next((r for r in refs if not _find_rows(rec, [r])), refs[0])
        raise Refused(f"路径上没有这一页：{bad}。路径上的页：{'、'.join(r.title for r in shown(rec))}")
    if len({r.key for r in got}) != len(got):
        raise Refused("同一页写了两次")
    return got


def _row_page(rec, row) -> dict[str, Any]:
    """A row as the draft's page list stores it: key and title, and the wiki page once started (a
    reloaded card opens it; `revise_pages` keeps the entry of a key the learner keeps)."""
    page_id = rec.page_ids[stored_index(rec, row.key)]
    return {"key": row.key, "title": row.title, **({"page_id": page_id} if page_id else {})}


def _row_item(rec, row) -> ActionItem:
    return ActionItem(key=row.key, title=row.title,
                      page_id=rec.page_ids[stored_index(rec, row.key)])


def _node(snap: Snapshot, ref: str):
    """The graph node `ref` names, by id or name."""
    graph = snap.state.graph
    return graph.node(find(ref, [Named(n.id, (n.name,)) for n in graph.nodes], "知识点"))


def _page(snap: Snapshot, ref: str | None, *, current: str | None = None, written: bool = False):
    """The page `ref` names, by id or title; left out: `current`, the one he has open."""
    rec = snap.state.pages.get(names.page_id(snap.state, ref, current))
    if rec is None or rec.page_id in snap.state.trashed_pages:
        raise Refused(f"没有这个页面：{ref or current}")
    if written and not rec.has_body:       # none yet, or a run is writing it
        raise Refused(f"页面「{rec.title}」还没写好")
    return rec


def _goal_label(state: WikiState, goal_id: str) -> str:
    return state.paths[goal_id].path.goal if goal_id in state.paths else state.maps[goal_id].goal


class Part(_A):
    title: str = Field(min_length=1, max_length=120, description="页的名字：短，说清这一页讲什么，不带冒号和说明")
    covers: str = Field(default="", max_length=400,
                        description="这一页回答的那个问题（路径里标题下面的一行小字）：用学习者自己的话，短，一句，不写方法和计划，不要「先用……再给……」「从……推到……再算……」；例：特征向量 →「哪些方向转完还朝原来那边」")
    node_id: str | None = Field(default=None, description="这一页讲的图谱点（名字或 id），没有就省略")


class SplitPageArgs(_A):
    page: str | None = Field(default=None, description="要拆的那一页的标题，省略=他现在打开的页")
    parts: list[Part] = Field(min_length=2, description="拆成的几页，按学习顺序")
    path_id: str | None = Field(default=None, description="这一页在好几条学习路径上时才写：哪一条（名字）")
    why: str = Field(default="", max_length=300, description="一句话说为什么要拆，显示在卡片上")


def _split_page(a: SplitPageArgs, snap: Snapshot, ctx: ToolContext, d: ActionDeps) -> Plan:
    ref = a.page or ctx.page_id
    if ref is None:
        raise Refused("他现在没有打开的页面，要说明拆哪一页（page，写标题就行）")
    pid, rec = _path_of(snap.state, a.path_id, ref)
    row = _rows(rec, [ref])[0]
    page_id = rec.page_ids[stored_index(rec, row.key)]
    version = None
    if page_id is not None and page_id in snap.state.pages:
        version = page_fingerprint(snap.state.pages[page_id])
    pages = []
    for i, p in enumerate(a.parts):
        node = _node(snap, p.node_id) if p.node_id else None
        pages.append({"key": f"p{i + 1}", "title": p.title.strip(), "covers": p.covers.strip(),
                      **({"node_id": node.id} if node is not None else {})})
    return Plan(
        kind="page_split", title=_clip_title(f"将「{row.title}」拆分为 {len(pages)} 页"),
        why=a.why,
        content={"path_id": pid, "page_key": row.key, "pages": pages,
                 "path_seen": path_fingerprint(rec)},
        items=tuple(ActionItem(key=p["key"], title=p["title"], covers=p["covers"] or None)
                    for p in pages),
        page_id=page_id if version else None, page_version=version)


class MergePagesArgs(_A):
    pages: list[str] = Field(min_length=2, description="要合并的几页的标题")
    title: str = Field(min_length=1, max_length=120, description="合并后那一页的标题")
    why: str = Field(default="", max_length=300, description="一句话说为什么要合，显示在卡片上")


def _merge_pages(a: MergePagesArgs, snap: Snapshot, ctx: ToolContext, d: ActionDeps) -> Plan:
    recs = list({r.page_id: r for r in (_page(snap, p, written=True) for p in a.pages)}.values())
    if len(recs) < 2:
        raise Refused("合并至少要两页不同的页")
    return Plan(
        kind="page_merge",
        title=_clip_title(f"将 {'、'.join(r.title for r in recs)} 合并为一页「{a.title.strip()}」"),
        why=a.why,
        content={"title": a.title.strip(),
                 "pages": [{"key": r.page_id, "title": r.title, "page_id": r.page_id}
                           for r in recs],
                 "versions": {r.page_id: page_fingerprint(r) for r in recs}},
        items=tuple(ActionItem(key=r.page_id, title=r.title, page_id=r.page_id) for r in recs))


class IllustrateSectionArgs(_A):
    page: str | None = Field(default=None, description="哪一页的标题，省略=他现在打开的页")
    section_id: str = Field(min_length=1, description="哪一节：小节标题，或 read_page 里的段 id")
    request: str = Field(min_length=1, max_length=2000, description="这一节要配什么图、图要讲清什么")


def _illustrate_section(a: IllustrateSectionArgs, snap: Snapshot, ctx: ToolContext, d: ActionDeps) -> Plan:
    target = _page(snap, a.page, current=ctx.page_id, written=True)
    pid = target.page_id
    try:
        rec, sec = validate_target(snap, pid, names.section_id(target.page, a.section_id))
        if d.ledger.open_page_revise(ctx.user_id, pid) is not None:
            raise Refused("这一页已经有一份草稿，请先确认或取消")
        if d.illustrate is None:
            raise Refused("现在还不能给页面配图")
        draft = d.illustrate(ctx.user_id, pid, sec.id, a.request.strip(), _step_key(ctx))
    except ActionRefused as exc:
        raise Refused(str(exc)) from exc
    return Plan(kind="page_revise", title=_clip_title(f"为「{sec.heading}」配图"),
                why=a.request.strip(), page_id=pid, page_version=draft.base_version,
                content={"page_id": rec.page_id, "state": "ready", "source_ids": [],
                         "illustration": {"section_id": sec.id, "request": a.request.strip()},
                         "draft": draft.model_dump(mode="json")})


class WritePageArgs(_A):
    title: str | None = Field(default=None, max_length=120, description="页面标题：短，说清这一页讲什么；省略=用 node 的名字")
    node: str | None = Field(default=None, description="这页讲的图谱点（名字），没有就省略")
    covers: str = Field(default="", max_length=400, description="这一页回答的那个问题（路径里标题下面的一行小字）：用学习者自己的话，短，一句，不写方法和计划，不要「先用……再给……」「从……推到……再算……」；例：特征向量 →「哪些方向转完还朝原来那边」")
    path_id: str | None = Field(default=None, description="要放进哪条学习路径（名字）；省略=不放进路径")
    after: str | None = Field(default=None, description="放在路径上哪一页之后（标题）；给了它就不用写 path_id；省略=路径末尾")


def _write_page(a: WritePageArgs, snap: Snapshot, ctx: ToolContext, d: ActionDeps) -> Plan:
    if not a.title and not a.node:
        raise Refused("要给标题或者图谱里的点")
    node = _node(snap, a.node) if a.node else None
    title = (a.title or node.name).strip()                       # type: ignore[union-attr]
    page: dict[str, Any] = {"key": "n1", "title": title, "covers": a.covers.strip()}
    if node is not None:
        page["node_id"] = node.id
    content: dict[str, Any] = {"mode": "page", "pages": [page]}
    if a.path_id is not None or a.after is not None:
        pid, rec = _path_of(snap.state, a.path_id, a.after)
        if node is not None and any(node.id in it.node_ids for it in shown(rec)):
            raise Refused(f"「{node.name}」在这条路径上已经有一页了；要写新内容就只给 title，不给 node")
        content.update(path_id=pid, path_seen=path_fingerprint(rec))
        if a.after is not None:
            at = shown(rec).index(_rows(rec, [a.after])[0])
            content["index"] = at + 1
    return Plan(kind="page_new", title=_clip_title(f"新建页面「{title}」"), content=content,
                items=(ActionItem(key="n1", title=title, covers=a.covers.strip() or None),))


class CheatSheetArgs(_A):
    title: str | None = Field(default=None, max_length=120, description="速查页标题，省略=程序按内容起")
    pages: list[str] = Field(default_factory=list, description="要总结的几页的标题；总结整条路径就不写")
    path_id: str | None = Field(default=None, description="总结哪条学习路径上已写好的页（名字）；pages 和它都省略=他只有一条路径时就总结那条")


def _cheat_sheet(a: CheatSheetArgs, snap: Snapshot, ctx: ToolContext, d: ActionDeps) -> Plan:
    ids = list(dict.fromkeys(_page(snap, p).page_id for p in a.pages))
    if a.path_id is not None or not ids:
        _, rec = _path_of(snap.state, a.path_id)
        ids += [p for p in (rec.page_ids[stored_index(rec, r.key)] for r in shown(rec))
                if p and p not in ids]
    recs = [_page(snap, p) for p in ids]
    recs = [r for r in recs if r.has_body]
    if not recs:
        raise Refused("没有可以总结的已写好的页面")
    title = (a.title or f"速查：{recs[0].title}" + ("等" if len(recs) > 1 else "")).strip()
    concepts = list(dict.fromkeys(c for r in recs for c in r.concepts))
    covers = "涵盖：" + "、".join(r.title for r in recs)
    return Plan(kind="page_new", title=_clip_title(f"新建速查页「{title}」"),
                content={"mode": "summary", "pages": [
                    {"key": "s1", "title": title, "covers": covers, "concepts": concepts}]},
                items=(ActionItem(key="s1", title=title, covers=covers),))


# ---- graph ----

WORDS_MAX = 600             # of his message, kept on a split as what he asked for
KIND_DESC = ("关系的种类：part_of=从属，prerequisite=src 是 dst 的前置，recommended=建议先学 src，"
             "kind_of=src 是 dst 的一种，related=相关")
Kind = Literal["part_of", "prerequisite", "recommended", "kind_of", "related"]


class NodePart(_A):
    name: str = Field(min_length=1, max_length=120, description="这个部分的名字，照他说的写")
    definition: str = Field(max_length=200, description="一句话说它是什么")


class SplitNodeArgs(_A):
    node: str = Field(description="要拆细的点的名字")
    parts: list[NodePart] = Field(default_factory=list, description=(
        "他说了拆成哪几部分时写，只写他说的，不增不减；确认后图谱里就是这些。他没说拆成什么就不写"))
    why: str = Field(default="", max_length=300, description="一句话说为什么要拆，显示在卡片上")


def _split_node(a: SplitNodeArgs, snap: Snapshot, ctx: ToolContext, d: ActionDeps) -> Plan:
    """A request in chat to split a node, reason requested, source chat. With `parts` (he named
    them) the card lists them, editable, and the graph gets exactly those; without, the shared
    one-level split decides after his confirmation (it may leave the node whole)."""
    n = _node(snap, a.node)
    if snap.state.graph.has_children(n.id):
        raise Refused(f"「{n.name}」已经有子点了，不能再拆")
    content: dict[str, Any] = {
        "node_id": n.id, "reason": "requested", "words": "\n".join(ctx.current_words)[:WORDS_MAX],
        "graph_seen": graph_fingerprint(snap.state.graph, [n.id], parts_only=True)}
    if not a.parts:
        return Plan(kind="node_split", title=_clip_title(f"将「{n.name}」拆分细化"), why=a.why,
                    content=content, note="拆成哪些点要等他确认后才定，卡片现在不列；不要说会拆成什么，也不要说卡片上有。")
    parts = [(p.name.strip(), p.definition.strip()) for p in a.parts]
    try:
        named_split(snap, n.id, parts)
    except IntakeError as e:
        raise Refused(str(e)) from e
    content["pages"] = [{"key": f"p{i + 1}", "title": name, "covers": line}
                        for i, (name, line) in enumerate(parts)]
    return Plan(kind="node_split", title=_clip_title(f"将「{n.name}」拆分为 {len(parts)} 个知识点"),
                why=a.why, content=content, items=items_of(content),
                note=f"确认后「{n.name}」留在图谱里，这些点挂在它下面。")


class RelationEnd(_A):
    kind: Kind | None = Field(default=None, description="新的种类")
    src: str | None = Field(default=None, description="新的起点（名字）")
    dst: str | None = Field(default=None, description="新的终点（名字）")
    phrase: str | None = Field(default=None, description="新的那句话")


class EditRelationArgs(_A):
    op: Literal["remove", "add", "change"] = Field(description="remove=去掉，add=加上，change=改一条已有的")
    src: str = Field(description="关系的起点（点的名字）。前置关系里，src 是要先学的那个")
    dst: str = Field(description="关系的终点（点的名字）")
    kind: Kind | None = Field(default=None, description=KIND_DESC + "。add 省略=prerequisite；"
                              "remove / change 省略=程序找这两点之间现有的那条")
    phrase: str = Field(default="", max_length=200, description="一句话说这条关系是什么意思，可省略")
    to: RelationEnd | None = Field(default=None, description="只在 op=change 时给：要改的项和新值，不改的不写")
    why: str = Field(default="", max_length=300, description="一句话说为什么改，显示在卡片上")


def _held_relation(graph, src, dst, kind: str | None):
    """The relation a remove / change is about: the one these two points have, whichever way round
    he named them when he gave no kind."""
    held = [r for r in graph.relations if {r.src, r.dst} == {src.id, dst.id} and kind in (None, r.kind)]
    exact = [r for r in held if (r.src, r.dst) == (src.id, dst.id)]
    found = exact or (held if kind in (None, "related") else [])
    if len(found) == 1:
        return found[0]
    if not found:
        raise Refused(f"图谱里「{src.name}」和「{dst.name}」之间没有这条关系"
                      + (f"（{kind}，{src.name} → {dst.name}）" if kind else ""))
    raise Refused(f"「{src.name}」和「{dst.name}」之间有好几条关系，要用 kind 说明是哪一条："
                  + "、".join(sorted({r.kind for r in found})))


def _edit_relation(a: EditRelationArgs, snap: Snapshot, ctx: ToolContext, d: ActionDeps) -> Plan:
    src, dst = _node(snap, a.src), _node(snap, a.dst)
    graph = snap.state.graph
    kind = a.kind or "prerequisite"
    if a.op in ("remove", "change"):
        held = _held_relation(graph, src, dst, a.kind)
        kind, src, dst = held.kind, graph.node(held.src), graph.node(held.dst)
    ids = [src.id, dst.id]
    content: dict[str, Any] = {"op": a.op, "kind": kind, "src": src.id, "dst": dst.id,
                               "phrase": a.phrase}
    if a.op == "change":
        if a.to is None:
            raise Refused("op=change 要说明改成什么（to）")
        to = {k: v for k, v in a.to.model_dump().items() if v is not None}
        for end in ("src", "dst"):
            if end in to:
                to[end] = _node(snap, to[end]).id
        content["to"] = to
    try:
        Relation(kind=kind, src=src.id, dst=dst.id, source="user")
    except ValidationError as e:
        raise Refused(f"这条关系不合法：{e.errors()[0]['msg']}") from None
    content["graph_seen"] = graph_fingerprint(graph, ids)
    verb = {"remove": "删除", "add": "添加", "change": "修改"}[a.op]
    word = {"part_of": "从属", "prerequisite": "前置", "recommended": "建议先学", "kind_of": "类属",
            "related": "相关"}[kind]
    return Plan(kind="node_relation", why=a.why, content=content, title=_clip_title(
        f"{verb}「{src.name}」→「{dst.name}」的{word}关系"))


class MarkKnownArgs(_A):
    node: str = Field(description="他说早就会了的那个点的名字")


def _mark_known(a: MarkKnownArgs, snap: Snapshot, ctx: ToolContext, d: ActionDeps) -> Plan:
    n = _node(snap, a.node)
    return Plan(kind="node_known", title=_clip_title(f"将「{n.name}」标记为「已会」"),
                content={"node_id": n.id})


class MoveNodeArgs(_A):
    node: str = Field(description="要挪的点的名字")
    parent: str = Field(description="挪到哪个点下面（名字）")
    keep_old: bool = Field(default=False, description="true=保留原来的上级，同时属于两个")
    why: str = Field(default="", max_length=300, description="一句话说为什么挪，显示在卡片上")


def _move_node(a: MoveNodeArgs, snap: Snapshot, ctx: ToolContext, d: ActionDeps) -> Plan:
    n, p = _node(snap, a.node), _node(snap, a.parent)
    if n.id == p.id:
        raise Refused("不能把一个点挪到它自己下面")
    graph = snap.state.graph
    seen = graph_fingerprint(graph, [n.id, p.id, *graph.parents(n.id)])
    return Plan(kind="node_move", why=a.why, title=_clip_title(
        f"将「{n.name}」移至「{p.name}」之下"),
        content={"node_id": n.id, "parent": p.id, "keep_old": a.keep_old, "graph_seen": seen})
