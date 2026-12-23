from collections.abc import Sequence
from typing import Any, Literal

from pydantic import Field, ValidationError

from evowiki.actions.ledger import ActionRefused
from evowiki.agent.tools import ActionItem, ToolContext
from evowiki.bot.executors_assistant import path_fingerprint
from evowiki.bot.executors_graph import graph_fingerprint
from evowiki.bot.section_visual import validate_target
from evowiki.contracts.intake import IntakeError
from evowiki.nodes.model import Relation
from evowiki.wikiapp.guidelines import quoted_in
from evowiki.wikiapp.node_split import named_split
from evowiki.wikiapp.page_version import page_fingerprint
from evowiki.wikiapp.path_order import shown, stored_index
from evowiki.wikiapp.repo import Snapshot
from evowiki.wikiapp.state import WikiState

from .common import (
    _A,
    WORDS_NOT_QUOTED,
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
        rec = state.paths.get(path_id)
        if rec is None:
            raise Refused(f"没有这条学习路径：{path_id}")
        return path_id, rec
    if ref is not None:
        hits = [(pid, rec) for pid, rec in state.paths.items() if _find_rows(rec, [ref])]
        if len(hits) == 1:
            return hits[0]
        if len(hits) > 1:
            raise Refused(f"「{ref}」在好几条路径上，请给出 path_id")
        raise Refused(f"路径上没有「{ref}」")
    if len(state.paths) == 1:
        pid = next(iter(state.paths))
        return pid, state.paths[pid]
    raise Refused("要说明是哪条学习路径（path_id）")


def _find_rows(rec, refs: Sequence[str]):
    """The shown rows named by `refs` (row key, page id or an exact title that is unique), in the
    order of `refs`; an unknown reference is `Refused` (callers) / [] when asked by `_path_of`."""
    rows = shown(rec)
    out = []
    for ref in refs:
        hit = next((r for r in rows if r.key == ref), None)
        if hit is None:
            hit = next((r for r in rows if rec.page_ids[stored_index(rec, r.key)] == ref), None)
        if hit is None:
            same = [r for r in rows if r.title == ref]
            hit = same[0] if len(same) == 1 else None
        if hit is None:
            return []
        out.append(hit)
    return out


def _rows(rec, refs: Sequence[str]):
    got = _find_rows(rec, refs)
    if not got:
        bad = next((r for r in refs if not _find_rows(rec, [r])), refs[0])
        raise Refused(f"路径上没有这一页：{bad}（用 read_path 看路径上的页）")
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
    """A graph node by id, else by exact name (unique)."""
    graph = snap.state.graph
    n = graph.node(ref)
    if n is None:
        same = [x for x in graph.nodes if x.name == ref]
        n = same[0] if len(same) == 1 else None
    if n is None:
        raise Refused(f"图谱里没有这个点：{ref}（用 read_graph 查）")
    return n


def _page(snap: Snapshot, page_id: str, *, written: bool = False):
    rec = snap.state.pages.get(page_id)
    if rec is None or page_id in snap.state.trashed_pages:
        raise Refused(f"没有这个页面：{page_id}")
    if written and not rec.has_body:       # none yet, or a run is writing it
        raise Refused(f"页面「{rec.title}」还没写好")
    return rec


def _goal_label(state: WikiState, goal_id: str) -> str:
    if goal_id in state.paths:
        return state.paths[goal_id].path.goal
    if goal_id in state.maps:
        return state.maps[goal_id].goal
    raise Refused(f"没有这个目标：{goal_id}（用 read_goals 查）")


class Part(_A):
    title: str = Field(min_length=1, max_length=120, description="页的名字：短，说清这一页讲什么，不带冒号和说明")
    covers: str = Field(default="", max_length=400,
                        description="这一页回答的那个问题（路径里标题下面的一行小字）：用学习者自己的话，短，一句，不写方法和计划，不要「先用……再给……」「从……推到……再算……」；例：特征向量 →「哪些方向转完还朝原来那边」")
    node_id: str | None = Field(default=None, description="这一页讲的图谱点（id），没有就省略")


class SplitPageArgs(_A):
    page: str = Field(description="要拆的路径行：行 key、页面 id 或唯一的标题（read_path 里有）")
    parts: list[Part] = Field(min_length=2, description="拆成的几页，按学习顺序")
    path_id: str | None = Field(default=None, description="省略=自动从行里找")
    why: str = Field(default="", max_length=300)


def _split_page(a: SplitPageArgs, snap: Snapshot, ctx: ToolContext, d: ActionDeps) -> Plan:
    pid, rec = _path_of(snap.state, a.path_id, a.page)
    row = _rows(rec, [a.page])[0]
    page_id = rec.page_ids[stored_index(rec, row.key)]
    version = None
    if page_id is not None and page_id in snap.state.pages:
        version = page_fingerprint(snap.state.pages[page_id])
    pages = []
    for i, p in enumerate(a.parts):
        if p.node_id is not None:
            _node(snap, p.node_id)
        pages.append({"key": f"p{i + 1}", "title": p.title.strip(), "covers": p.covers.strip(),
                      **({"node_id": p.node_id} if p.node_id else {})})
    return Plan(
        kind="page_split", title=_clip_title(f"将「{row.title}」拆分为 {len(pages)} 页"),
        why=a.why,
        content={"path_id": pid, "page_key": row.key, "pages": pages,
                 "path_seen": path_fingerprint(rec)},
        items=tuple(ActionItem(key=p["key"], title=p["title"], covers=p["covers"] or None)
                    for p in pages),
        page_id=page_id if version else None, page_version=version)


class MergePagesArgs(_A):
    pages: list[str] = Field(min_length=2, description="要合并的页面 id")
    title: str = Field(min_length=1, max_length=120, description="合并后那一页的标题")
    why: str = Field(default="", max_length=300)


def _merge_pages(a: MergePagesArgs, snap: Snapshot, ctx: ToolContext, d: ActionDeps) -> Plan:
    ids = list(dict.fromkeys(a.pages))
    if len(ids) < 2:
        raise Refused("合并至少要两页")
    recs = [_page(snap, p, written=True) for p in ids]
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
    page: str | None = Field(default=None, description="页面 id 或标题，省略=当前页")
    section_id: str = Field(min_length=1, description="read_page 返回的这一节 id，不猜 id")
    request: str = Field(min_length=1, max_length=2000, description="这一节要配什么图、图要讲清什么")


def _illustrate_section(a: IllustrateSectionArgs, snap: Snapshot, ctx: ToolContext, d: ActionDeps) -> Plan:
    ref = a.page or ctx.page_id
    if ref is None:
        raise Refused("没有当前页，请说明给哪一页配图")
    matches = [pid for pid, rec in snap.state.pages.items()
               if rec.title == ref and pid not in snap.state.trashed_pages]
    pid = matches[0] if len(matches) == 1 else ref
    try:
        rec, sec = validate_target(snap, pid, a.section_id)
        if d.ledger.open_page_revise(ctx.user_id, pid) is not None:
            raise Refused("这一页已经有一份草稿，请先确认或取消")
        if d.illustrate is None:
            raise Refused("现在还不能给页面配图")
        draft = d.illustrate(ctx.user_id, pid, a.section_id, a.request.strip(), _step_key(ctx))
    except ActionRefused as exc:
        raise Refused(str(exc)) from exc
    return Plan(kind="page_revise", title=_clip_title(f"为「{sec.heading}」配图"),
                why=a.request.strip(), page_id=pid, page_version=draft.base_version,
                content={"page_id": rec.page_id, "state": "ready", "source_ids": [],
                         "illustration": {"section_id": a.section_id, "request": a.request.strip()},
                         "draft": draft.model_dump(mode="json")})


class WritePageArgs(_A):
    title: str | None = Field(default=None, max_length=120, description="页面标题：短，说清这一页讲什么；省略=用 node 的名字")
    node: str | None = Field(default=None, description="这页讲的图谱点（id 或名字），可省略")
    covers: str = Field(default="", max_length=400, description="这一页回答的那个问题（路径里标题下面的一行小字）：用学习者自己的话，短，一句，不写方法和计划，不要「先用……再给……」「从……推到……再算……」；例：特征向量 →「哪些方向转完还朝原来那边」")
    path_id: str | None = Field(default=None, description="给了就把这页放进这条路径")
    after: str | None = Field(default=None, description="放在路径的这一行之后（行 key / 标题），省略=末尾")


def _write_page(a: WritePageArgs, snap: Snapshot, ctx: ToolContext, d: ActionDeps) -> Plan:
    if not a.title and not a.node:
        raise Refused("要给标题或者图谱里的点")
    if a.after is not None and a.path_id is None:
        raise Refused("给了 after 就要说明是哪条路径（path_id）")
    node = _node(snap, a.node) if a.node else None
    title = (a.title or node.name).strip()                       # type: ignore[union-attr]
    page: dict[str, Any] = {"key": "n1", "title": title, "covers": a.covers.strip()}
    if node is not None:
        page["node_id"] = node.id
    content: dict[str, Any] = {"mode": "page", "pages": [page]}
    if a.path_id is not None:
        pid, rec = _path_of(snap.state, a.path_id)
        if node is not None and any(node.id in it.node_ids for it in shown(rec)):
            raise Refused(f"「{node.name}」在这条路径上已经有一页了；要写新内容就只给 title，不给 node")
        content.update(path_id=pid, path_seen=path_fingerprint(rec))
        if a.after is not None:
            at = shown(rec).index(_rows(rec, [a.after])[0])
            content["index"] = at + 1
    return Plan(kind="page_new", title=_clip_title(f"新建页面「{title}」"), content=content,
                items=(ActionItem(key="n1", title=title, covers=a.covers.strip() or None),))


class CheatSheetArgs(_A):
    title: str | None = Field(default=None, max_length=120, description="速查页标题")
    pages: list[str] = Field(default_factory=list, description="要总结的页面 id")
    path_id: str | None = Field(default=None, description="总结这条路径上已写好的页")


def _cheat_sheet(a: CheatSheetArgs, snap: Snapshot, ctx: ToolContext, d: ActionDeps) -> Plan:
    ids = list(dict.fromkeys(a.pages))
    if a.path_id is not None:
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

class NodePart(_A):
    name: str = Field(min_length=1, max_length=120, description="这个部分的名字，照他说的写")
    definition: str = Field(max_length=200, description="一句话说它是什么")


class SplitNodeArgs(_A):
    node: str = Field(description="要拆细的点（id 或名字）")
    parts: list[NodePart] = Field(default_factory=list, description=(
        "他说了拆成哪几部分时写，只写他说的，不增不减；确认后图谱里就是这些。他没说拆成什么就不写"))
    why: str = Field(default="", max_length=300, description="为什么要拆")
    words: str = Field(default="", max_length=600, description=(
        "他要求拆细时的原话，从他这次对话里写的话里一字不改地照抄一段；没有就空"))


def _split_node(a: SplitNodeArgs, snap: Snapshot, ctx: ToolContext, d: ActionDeps) -> Plan:
    """A request in chat to split a node, reason requested, source chat. With `parts` (he named
    them) the card lists them, editable, and the graph gets exactly those; without, the shared
    one-level split decides after his confirmation (it may leave the node whole)."""
    n = _node(snap, a.node)
    if snap.state.graph.has_children(n.id):
        raise Refused(f"「{n.name}」已经有子点了，不能再拆")
    if a.words.strip() and not quoted_in(a.words, ctx.user_words):
        raise Refused(WORDS_NOT_QUOTED)
    content: dict[str, Any] = {
        "node_id": n.id, "reason": "requested", "words": a.words,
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
    kind: str | None = None
    src: str | None = None
    dst: str | None = None
    phrase: str | None = None


class EditRelationArgs(_A):
    op: Literal["remove", "add", "change"]
    src: str = Field(description="关系的起点（id 或名字）。prerequisite：src 是 dst 的前置")
    dst: str = Field(description="关系的终点（id 或名字）")
    kind: Literal["part_of", "prerequisite", "recommended", "kind_of", "related"] = "prerequisite"
    phrase: str = Field(default="", max_length=200)
    to: RelationEnd | None = Field(default=None, description="op=change：改成什么")
    why: str = Field(default="", max_length=300)


def _edit_relation(a: EditRelationArgs, snap: Snapshot, ctx: ToolContext, d: ActionDeps) -> Plan:
    src, dst = _node(snap, a.src), _node(snap, a.dst)
    graph = snap.state.graph
    ids = [src.id, dst.id]
    content: dict[str, Any] = {"op": a.op, "kind": a.kind, "src": src.id, "dst": dst.id,
                               "phrase": a.phrase}
    if a.op in ("remove", "change") and not any(r.key == (a.kind, src.id, dst.id)
                                                 for r in graph.relations):
        raise Refused(f"图谱里没有这条关系：{src.name} → {dst.name}（{a.kind}）")
    if a.op == "change":
        if a.to is None:
            raise Refused("op=change 要说明改成什么（to）")
        to = {k: v for k, v in a.to.model_dump().items() if v is not None}
        for end in ("src", "dst"):
            if end in to:
                to[end] = _node(snap, to[end]).id
        content["to"] = to
    try:
        Relation(kind=a.kind, src=src.id, dst=dst.id, source="user")
    except ValidationError as e:
        raise Refused(f"这条关系不合法：{e.errors()[0]['msg']}") from None
    content["graph_seen"] = graph_fingerprint(graph, ids)
    verb = {"remove": "删除", "add": "添加", "change": "修改"}[a.op]
    word = {"part_of": "从属", "prerequisite": "前置", "recommended": "建议先学", "kind_of": "类属",
            "related": "相关"}[a.kind]
    return Plan(kind="node_relation", why=a.why, content=content, title=_clip_title(
        f"{verb}「{src.name}」→「{dst.name}」的{word}关系"))


class MarkKnownArgs(_A):
    node: str = Field(description="用户说早就会了的点（id 或名字）")


def _mark_known(a: MarkKnownArgs, snap: Snapshot, ctx: ToolContext, d: ActionDeps) -> Plan:
    n = _node(snap, a.node)
    return Plan(kind="node_known", title=_clip_title(f"将「{n.name}」标记为「已会」"),
                content={"node_id": n.id})


class MoveNodeArgs(_A):
    node: str = Field(description="要挪的点（id 或名字，见 read_graph）")
    parent: str = Field(description="新的上级点")
    keep_old: bool = Field(default=False, description="true=保留原来的上级，同时属于两个")
    why: str = Field(default="", max_length=300)


def _move_node(a: MoveNodeArgs, snap: Snapshot, ctx: ToolContext, d: ActionDeps) -> Plan:
    n, p = _node(snap, a.node), _node(snap, a.parent)
    if n.id == p.id:
        raise Refused("不能把一个点挪到它自己下面")
    graph = snap.state.graph
    seen = graph_fingerprint(graph, [n.id, p.id, *graph.parents(n.id)])
    return Plan(kind="node_move", why=a.why, title=_clip_title(
        f"将「{n.name}」移至「{p.name}」之下"),
        content={"node_id": n.id, "parent": p.id, "keep_old": a.keep_old, "graph_seen": seen})
