from collections.abc import Sequence
from datetime import date
from itertools import count
from typing import Any, Literal
from zoneinfo import ZoneInfo

from pydantic import Field, model_validator

from evowiki.actions.ledger import ActionRefused
from evowiki.agent.tools import ToolContext
from evowiki.bot.executors_assistant import GOAL_NOT_STARTED, path_fingerprint
from evowiki.goals.blocks import BlockOp, apply_block_ops
from evowiki.plain_text import norm_name
from evowiki.wikiapp.map_edits import PathBlockOp, fold_blocks
from evowiki.wikiapp.path_edits import map_paths
from evowiki.wikiapp.path_order import shown
from evowiki.wikiapp.repo import Snapshot
from evowiki.wikiapp.state import WikiState

from .card_tools import (
    _blocks_content,
    _blocks_items,
    _blocks_title,
    _blocks_why,
    _content_blocks,
    _edit_brief,
    _reading_title,
    _reading_why,
)
from .common import _A, _PRACTICE, ActionDeps, Plan, Refused, _clip_title, _step_key
from .page_tools import _goal_label, _page, _path_of, _row_item, _row_page, _rows


class AddPracticeArgs(_A):
    page: str | None = Field(default=None, description="页面 id 或标题，省略=当前页")
    kind: Literal["question", "card", "interactive"] = Field(
        description="question=选择题练习（quiz），card=记忆闪卡，interactive=动手交互（可视化演示、步骤/计算练习或分类辨析）")
    covers: str = Field(default="", max_length=400, description="练习要覆盖页面里的什么，可省略")


def _add_practice(a: AddPracticeArgs, snap: Snapshot, ctx: ToolContext, d: ActionDeps) -> Plan:
    """The practice is composed and render-checked now (the writer's practice run), so the draft
    shows in the page, playable, before the learner confirms; a run without a usable interactive
    writes no row."""
    # the model has only the current page's title in front of it: live runs passed titles and
    # invented ids, and once put the draft on another page it had read about
    ref = a.page or ctx.page_id
    if ref is None:
        raise Refused("没有当前页，要说明加到哪一页")
    titled = [pid for pid, r in snap.state.pages.items()
              if r.title == ref and pid not in snap.state.trashed_pages]
    rec = _page(snap, titled[0] if len(titled) == 1 else ref, written=True)
    if d.practice is None:
        raise Refused("现在不能加练习")
    try:
        draft = d.practice(ctx.user_id, rec.page_id, a.kind, a.covers.strip(), _step_key(ctx))
    except ActionRefused as e:
        raise Refused(str(e) or "这一页刚改过，再试一次") from e
    return Plan(kind="page_practice", title=_clip_title(f"为「{rec.title}」添加{_PRACTICE[a.kind]}"),
                why=draft.why,
                content={"page_id": rec.page_id, "kind": a.kind, "covers": a.covers.strip(),
                         "draft": draft.model_dump(mode="json")},
                page_id=rec.page_id, page_version=draft.base_version)


class ReorderArgs(_A):
    order: list[str] = Field(min_length=1, description="要放到最前面的页，按新顺序；其余页保持原顺序。行 key / 页面 id / 唯一标题")
    why: str = Field(min_length=1, max_length=300, description="哪里不合理（哪一页用到了排在后面的东西）")
    path_id: str | None = None


def _reorder(a: ReorderArgs, snap: Snapshot, ctx: ToolContext, d: ActionDeps) -> Plan:
    pid, rec = _path_of(snap.state, a.path_id, a.order[0])
    first = _rows(rec, a.order)
    # the card lists the WHOLE new order (the draft is edited as a list); the executor reads it as
    # "these rows first, in this order", the rest following in their order
    rows = [*first, *(r for r in shown(rec) if r.key not in {f.key for f in first})]
    return Plan(kind="path_edit", title=_clip_title(f"调整「{rec.path.goal}」的学习顺序"),
                why=a.why,
                content={"path_id": pid, "op": "reorder", "path_seen": path_fingerprint(rec),
                         "pages": [_row_page(rec, r) for r in rows]},
                items=tuple(_row_item(rec, r) for r in rows))


class PostponeArgs(_A):
    pages: list[str] = Field(min_length=1, description="要往后放的页（行 key / 页面 id / 唯一标题）")
    after: str | None = Field(default=None, description="放在这一行之后，省略=放到最后")
    why: str = Field(default="", max_length=300)
    path_id: str | None = None


def _postpone(a: PostponeArgs, snap: Snapshot, ctx: ToolContext, d: ActionDeps) -> Plan:
    pid, rec = _path_of(snap.state, a.path_id, a.pages[0])
    rows = _rows(rec, a.pages)
    content: dict[str, Any] = {"path_id": pid, "op": "postpone",
                               "path_seen": path_fingerprint(rec),
                               "pages": [_row_page(rec, r) for r in rows]}
    if a.after is not None:
        content["after"] = _rows(rec, [a.after])[0].key
    return Plan(kind="path_edit", title=_clip_title(
        f"将 {'、'.join(r.title for r in rows)} 后移"), why=a.why, content=content,
        items=tuple(_row_item(rec, r) for r in rows))


class DeadlineArgs(_A):
    goal_id: str = Field(description="目标：路径 id 或大目标 id（read_goals 里有）")
    deadline: str = Field(pattern=r"^\d{4}-\d{2}-\d{2}$", description="YYYY-MM-DD")


def _goal_has_path(state: WikiState, goal_id: str) -> None:
    """A goal setting needs a path to sit on: refused at the draft, not after he confirms it."""
    if goal_id in state.maps and not map_paths(state, goal_id):
        raise Refused(GOAL_NOT_STARTED)


def _deadline(a: DeadlineArgs, snap: Snapshot, ctx: ToolContext, d: ActionDeps) -> Plan:
    label = _goal_label(snap.state, a.goal_id)
    _goal_has_path(snap.state, a.goal_id)
    try:
        day = date.fromisoformat(a.deadline)
    except ValueError:
        raise Refused("日期不对，要写成 年-月-日") from None
    if day < d.clock().astimezone(ZoneInfo(d.timezone(ctx.user_id))).date():
        raise Refused("这个日期已经过了")
    return Plan(kind="goal_deadline", title=_clip_title(f"为「{label}」设置截止日期 {a.deadline}"),
                content={"goal_id": a.goal_id, "deadline": a.deadline})


# ---- chat edits of a blocks draft ----

class BlockEditArg(_A):
    op: Literal["merge", "move", "drop", "rename", "add", "place", "level"] = Field(description=(
        "merge=几块合成一块；move=把一个小主题从一块挪到另一块；drop=这一块不学了；"
        "rename=改名；add=加一块；place=把一块挪到第几个；level=改一块的分级"))
    names: list[str] = Field(default_factory=list, description=(
        "merge：要合并的几块的名字（第一块留下，合并后的块在它的位置）"))
    name: str = Field(default="", max_length=120, description=(
        "drop / rename / place / level：那一块的名字；add：新块的名字；merge：合并后的名字（可省略，"
        "不写就用第一块的名字）"))
    new_name: str = Field(default="", max_length=120, description="rename：新名字")
    cover: str = Field(default="", max_length=120, description="move：要挪的小主题（照分块里写的）")
    from_block: str = Field(default="", max_length=120, description="move：小主题现在在哪一块")
    to_block: str = Field(default="", max_length=120, description="move：挪到哪一块")
    covers: list[str] = Field(default_factory=list, description="add：新块包含的小主题，短名词，可省略")
    summary: str = Field(default="", max_length=300, description="add：一句话说新块讲什么，可省略")
    position: int | None = Field(default=None, ge=1, description=(
        "place：挪到第几块（从 1 数）；add：放在第几块（省略=最后）"))
    level: Literal["", "基础", "核心", "进阶", "拓展"] = Field(default="", description=(
        "level：新的分级；add：新块的分级，可省略。基础=后面几块都要用到，核心=这个目标的主体，"
        "进阶=核心学完以后，拓展=可学可不学"))


class EditGoalBlocksArgs(_A):
    ops: list[BlockEditArg] = Field(default_factory=list, description=(
        "按顺序执行的改动；块用名字指，照最新分块草稿里的名字写"))
    limits: list[str] | None = Field(default=None, max_length=8, description=(
        "他改了这个目标的条件（时间、形式、只用什么）时：改完以后的全部条件，每条一个短句；"
        "条件没变就省略，他说不再有条件就给 []"))

    @model_validator(mode="after")
    def _something(self) -> "EditGoalBlocksArgs":
        if not self.ops and self.limits is None:
            raise ValueError("要给出改动（ops）或新的条件（limits）")
        return self


_BLOCK_DROPPED = {"unknown_block": "没有叫这个名字的块", "self_merge": "合并要两块不同的",
                  "self_move": "挪出和挪入是同一块", "unknown_cover": "那一块里没有这个小主题",
                  "name_taken": "已经有一块叫这个名字", "unusable_node": "名字是空的",
                  "bad_index": "位置不对", "bad_level": "分级只能是基础、核心、进阶、拓展",
                  "empty_result": "至少要留一块"}
NO_BLOCKS_DRAFT = "现在没有待确认的分法。已经确认的目标，它的块用 edit_path_blocks 改"
BLOCKS_CONFIRMED = "这个分法已经确认了，这几块现在在学习路径上：用 edit_path_blocks 改"


def _as_beginner(b: Any, beginner: str) -> Any:
    """A block of a stated beginner's goal: never diagnosed, unlearned on his words."""
    if not beginner:
        return b
    return b.model_copy(update={"diagnose": False, **(
        {} if b.said else {"said": (beginner,), "said_level": "unlearned"})})


def _block_op(e: BlockEditArg):
    to = e.new_name if e.op == "rename" else e.to_block
    return BlockOp(op=e.op, names=tuple(e.names), into=e.names[0] if e.names else "",
                   name=e.name.strip(), cover=e.cover, src=e.from_block, to=to,
                   covers=tuple(e.covers), summary=e.summary, level=e.level,
                   to_index=None if e.position is None else e.position - 1)


def _op_text(e: BlockEditArg) -> str:
    return {"merge": f"合并{'、'.join(e.names)}", "move": f"把「{e.cover}」挪到「{e.to_block}」",
            "drop": f"去掉「{e.name}」", "rename": f"把「{e.name}」改名",
            "add": f"加「{e.name}」", "place": f"挪动「{e.name}」",
            "level": f"改「{e.name}」的分级"}[e.op]


def _by_name(blocks: Sequence[Any], name: str):
    key = norm_name(name)
    return next((b for b in blocks if norm_name(b.name) == key), None)


def _changed(e: BlockEditArg, before: Sequence[Any], after: Sequence[Any]) -> str:
    """What one executed op changed, for the model to word the reply from (where a merged or
    dropped block's contents are now; model-facing only)."""
    if e.op == "merge":
        names = list(dict.fromkeys([*e.names]))
        old = [b for b in (_by_name(before, n) for n in names) if b is not None]
        new = _by_name(after, e.name.strip() or (old[0].name if old else ""))
        into = new.name if new is not None else (e.name or names[0])
        return (f"「{'」「'.join(b.name for b in old)}」合并成了「{into}」，原来的"
                f"{'、'.join(c for b in old for c in b.covers) or '内容'}现在都在「{into}」里")
    if e.op == "move":
        return f"「{e.cover}」从「{e.from_block}」挪到了「{e.to_block}」"
    if e.op == "drop":
        b = _by_name(before, e.name)
        had = "、".join(b.covers) if b is not None and b.covers else "没写"
        return f"去掉了「{e.name}」（它原来包含：{had}）"
    if e.op == "rename":
        return f"「{e.name}」改名为「{e.new_name.strip()}」"
    if e.op == "add":
        b = _by_name(after, e.name)
        at = next((i for i, x in enumerate(after, 1) if x is b), len(after))
        return f"加了「{e.name.strip()}」" + (f"〔{e.level}〕" if e.level else "") + f"，在第 {at} 块"
    if e.op == "place":
        return f"「{e.name}」挪到了第 {e.position} 块"
    return f"「{e.name}」的分级改成了「{e.level}」"


def _edit_goal_blocks(a: EditGoalBlocksArgs, snap: Snapshot, ctx: ToolContext,
                      d: ActionDeps) -> Plan:
    """The session's latest blocks draft with the learner's edits (`goals.blocks.apply_block_ops`,
    the same code as the review's): a NEW `goal_new` row with the edited blocks (same goal,
    goal record — words, limits, beginner —, materials, title; levels and framing / caveat kept;
    `limits` replaces his conditions), the old row rejected
    "replaced" in the same transaction. Only what cannot be executed is refused: no draft, a
    confirmed one, every op inexecutable; the result (`note`) says what each op changed (where a
    merged or dropped block's contents are now), the ops that could not be done next to ones that
    could, and the new blocks — the model words the reply."""
    old = d.ledger.latest(ctx.user_id, "goal_new", match={"session_id": ctx.session_id},
                          has="blocks")
    if old is None or old.status in ("rejected", "undone", "failed"):
        raise Refused(NO_BLOCKS_DRAFT)
    if old.status != "proposed":
        raise Refused(BLOCKS_CONFIRMED)
    beginner = str(old.content.get("beginner") or "")
    out, failed, done = tuple(_content_blocks(old.content)), [], []
    reading = "reading" in old.content     # 读懂这篇: no prerequisite left is a plan too
    for e in a.ops:              # one at a time, so each refusal is said next to its own op
        before = out
        out, dropped = apply_block_ops(out, [_block_op(e)], allow_empty=reading)
        failed += [f"{_op_text(e)}（{_BLOCK_DROPPED.get(x.reason, x.reason)}）" for x in dropped]
        if not dropped:
            done.append(_changed(e, before, out))
    if a.ops and len(failed) == len(a.ops) and a.limits is None:
        raise Refused("这些改动都做不了：" + "；".join(failed))
    # a stated beginner: a block his edit adds is not diagnosed either, unlearned on his words
    out = tuple(_as_beginner(b, beginner) for b in out)
    # the goal record is carried over whole: his words, his conditions, the beginner quote
    base = {k: v for k, v in old.content.items()
            if k in ("goal", "words", "limits", "beginner", "source_ids", "session_id", "said",
                     "source_titles", "use", "use_default", "reading")}
    if a.limits is not None:
        base["limits"] = list(dict.fromkeys(x.strip() for x in a.limits if x.strip()))
        told = "；".join(base["limits"]) or "没有了"
        done.append(f"这个目标的条件改成了：{told}")
    title = str(old.content.get("title") or base.get("goal") or "")
    content = _blocks_content(base, title, out, {k: old.content.get(k)
                                                 for k in ("framing", "caveat")})
    # stored on the row: the replaced row (the client marks only that card replaced) and what
    # the edit changed (a replayed step rebuilds the same note from them)
    content.update(replaces=old.action_id, changes=done, refused=failed)
    return Plan(kind="goal_new",
                title=_reading_title(content) if reading else _blocks_title(title, len(out)),
                content=content,
                why=_reading_why(content) if reading else _blocks_why(content, len(out)),
                items=_blocks_items(content), replaces=old.action_id,
                note=_edit_brief(content))


class PauseGoalArgs(_A):
    goal_id: str = Field(description="目标：路径 id 或大目标 id（read_goals 里有）")
    paused: bool = Field(default=True, description="true=暂停，false=继续")


def _pause_goal(a: PauseGoalArgs, snap: Snapshot, ctx: ToolContext, d: ActionDeps) -> Plan:
    label = _goal_label(snap.state, a.goal_id)
    _goal_has_path(snap.state, a.goal_id)
    return Plan(kind="goal_pause",
                title=_clip_title(f"{'暂停' if a.paused else '继续'}目标「{label}」"),
                content={"goal_id": a.goal_id, "paused": a.paused})


# what set_goal_limits did, in the words the answer should use: it stores text, nothing in the schedule reads it
LIMITS_ONLY_WORDS = ("只存了这段文字，以后拆块时参考。它不是上限：每天学几页、写几页、什么时候提醒都没有变。"
                     "回答照这个说，不要说设好了或已生效；他要控制节奏，能改的是每天的建议条数、暂停目标、关掉空闲写页。")


class GoalLimitsArgs(_A):
    goal_id: str = Field(description="大目标 id（read_goals 里有）")
    limits: list[str] = Field(max_length=8, description=(
        "改完以后这个目标的全部条件（时间、形式、只用什么），每条一个短句；他说不再有条件就给 []"))


def _goal_limits(a: GoalLimitsArgs, snap: Snapshot, ctx: ToolContext, d: ActionDeps) -> Plan:
    """His conditions for a goal already made (the goal record's `limits`, S1): the whole new
    list; the next block he enters is split with them."""
    m = snap.state.maps.get(a.goal_id)
    if m is None:
        raise Refused(f"没有这个大目标：{a.goal_id}（用 read_goals 查）")
    limits = list(dict.fromkeys(x.strip() for x in a.limits if x.strip()))
    if tuple(limits) == m.limits:
        raise Refused("这个目标的条件已经是这样了")
    told = "；".join(limits) or "没有条件"
    return Plan(kind="goal_limits", title=_clip_title(f"为「{m.title or m.goal}」记录条件（仅在分块时参考）：{told}"),
                content={"goal_id": a.goal_id, "limits": limits},
                note=LIMITS_ONLY_WORDS)


class EditPathBlocksArgs(_A):
    goal_id: str = Field(max_length=200, description="大目标 id（read_goals 里有）")
    ops: list[PathBlockOp] = Field(min_length=1, max_length=20, description="按顺序执行的改动")


def _edit_path_blocks(a: EditPathBlocksArgs, snap: Snapshot, ctx: ToolContext, d: ActionDeps) -> Plan:
    """His edits of a confirmed goal's 学习路径 from the chat (`wikiapp.map_edits.edit_blocks`, the card's code):
    what can be done is done at once as one ledger row, undone as one; what cannot is said next to it."""
    made = count()
    try:
        got = fold_blocks(snap.state, a.goal_id, a.ops, lambda prefix: f"{prefix}-{next(made)}")
    except LookupError as e:
        raise Refused(str(e)) from e
    if not got.done:
        raise Refused("；".join(got.refused))
    order = "、".join(n.name for n in got.after.children(None) if n.kind == "region")
    tail = f"没改成的：{'；'.join(got.refused)}。如实告诉他。" if got.refused else ""
    m = snap.state.maps[a.goal_id]
    return Plan(kind="path_blocks", title=_clip_title(f"修改「{m.title or m.goal}」的学习路径：{'；'.join(got.done)}"),
                content={"goal_id": a.goal_id, "ops": [op.model_dump(mode="json") for op in a.ops]},
                note=f"学习路径现在是：{order}。{tail}")
