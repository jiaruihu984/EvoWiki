from collections.abc import Mapping, Sequence
from typing import Any, Literal

from pydantic import Field, model_validator

from evowiki.agent.tools import ToolContext
from evowiki.assistant.tools import names
from evowiki.belief.aspects import AspectKView
from evowiki.contracts.intake import IntakeError
from evowiki.conversation.status_line import blocks_step_line, reading_step_line
from evowiki.goals.reading import ReadingRefused, merge_units, refused_text, skip_unit, unskip_unit
from evowiki.i18n import tr
from evowiki.runtime.llm_calls import LLM_BUDGET, LLM_FAILURES, LLM_UNAVAILABLE, LLMUnavailable
from evowiki.sources.uses import MaterialsNotReady
from evowiki.wikiapp.goal.blocks import GOAL_IN_PROGRESS, _map_progress, plan_goal_blocks, same_goal
from evowiki.wikiapp.goal.helpers import _source_goal
from evowiki.wikiapp.goal_sources import (
    MSG_SOURCE_READING,
    MSG_UNDERSTAND_ONE,
    GoalSourceError,
    material_use,
    read_materials,
)
from evowiki.wikiapp.guidelines import quoted_in
from evowiki.wikiapp.reading import reading_map_id
from evowiki.wikiapp.repo import Snapshot

from .card_tools import (
    _blocks_content,
    _blocks_items,
    _blocks_title,
    _blocks_why,
    _content_reading,
    _edit_brief,
    _first_brief,
    _reading_title,
    _reading_why,
)
from .common import (
    _A,
    MATERIALS_UNREADABLE,
    WORDS_NOT_QUOTED,
    ActionDeps,
    Plan,
    Refused,
    _clip_title,
    log,
)


class NewGoalArgs(_A):
    goal: str = Field(default="", description="想学什么，写用户的原话；附了资料时可以空")
    words: list[str] = Field(default_factory=list, max_length=8, description=(
        "他为这个目标说过的其他原话，逐句一字不改地照抄（条件、会什么、不会什么）；他已经放下的"
        "旧请求不抄；没有就省略"))
    source_ids: list[str] = Field(default_factory=list, max_length=5,
                                  description="要按它学或读懂它的资料：标题或 id（见「本会话的附件」或 list_sources）；没用到资料就省略")
    use: Literal["reference", "follow", "understand"] | None = Field(default=None, description=(
        "附了资料时，他说了怎么用它才写：reference=只当参考（按目标本身分块，资料只用来对照），"
        "follow=按这份资料的顺序学，understand=带他读懂这一篇（仅限 1 份资料）；他没说就省略"))
    notes: str = Field(default="", max_length=1500, description=(
        "你刚用 web_search 查到的、关于这个目标所在领域的要点，几句话（例如一个俗称一般指什么、"
        "要注意的安全问题、要看地区或版本的地方）；没查就省略"))
    again: bool = Field(default=False, description="已有这个目标还没开始学、他明确说要重新分块时才写 true")

    @model_validator(mode="after")
    def _goal_or_source(self) -> "NewGoalArgs":
        if not self.goal.strip() and not self.source_ids:
            raise ValueError("要说明想学什么，或者附上资料")
        return self


def _new_goal(a: NewGoalArgs, snap: Snapshot, ctx: ToolContext, d: ActionDeps) -> Plan:
    """The goal row: the user's words and the attached materials. A goal to learn (no material,
    or materials to learn by) is first split into a few big blocks (chat-first blocks, plan B2):
    `plan_goal_blocks` runs here, on the learner's metered gateway, and the row is the blocks
    draft the learner talks over (`edit_goal_blocks`) and confirms; nothing is written to the
    wiki before that. How the materials are used (`goal_sources.material_use`: his stated intent — `use`, the assistant's reading of his words — else the defaults; a
    default is said in the reply, `use_default`) is the row's `use`; one paper and no words: a
    Refused that has the model ask him first (ASK_USE). 读懂这篇 (one material; several:
    MSG_UNDERSTAND_ONE) is S1's understand mode here too (`_reading_plan`): the draft has the
    prerequisites and the reading units, and confirming makes no S1 call. `words`: his own words for
    this goal, each one quoted from what he wrote in this conversation (`quoted_in`; one that is
    not: nothing written) — S1 reads them and checks its quotes against them. With materials the
    reader checks them first (unknown / still reading / unusable: the route's text, nothing
    written); without a reader nothing is proposed (MATERIALS_UNREADABLE). A material still being
    read is waited for, and a text-first PDF is parsed first (`_await_materials`), because the
    blocks and units attach to its sections: the turn's status line shows that wait."""
    ids = list(dict.fromkeys(s.strip() for s in a.source_ids if s.strip()))
    if d.sources is not None:
        ids = list(dict.fromkeys(names.source_id(d.sources, ctx.user_id, s) for s in ids))
    goal = a.goal.strip()
    words = list(dict.fromkeys(w.strip() for w in a.words if w.strip()))
    if any(not quoted_in(w, ctx.user_words) for w in words):
        raise Refused(WORDS_NOT_QUOTED)
    content: dict[str, Any] = {"goal": goal, "words": words}
    if ids:
        content["source_ids"] = ids
    if a.again:
        content["again"] = True
    elif not ids and (twin := same_goal(snap.state, goal)) is not None:
        # 学点新的's 开始 shows this line as it is (no model call), so it is written to him
        raise Refused(f"你已经有「{twin.title or twin.goal}」这个目标了，可以在「今天」接着学。要重新分块就说一声。")
    materials = []
    if ids and d.sources is not None:
        reader, uid = d.sources, ctx.user_id

        def read(*, before_layout: bool = False) -> list[Any]:
            try:
                return read_materials(lambda sid: reader.get(uid, sid),
                                      lambda sid: reader.sections(uid, sid), ids,
                                      before_layout=before_layout)
            except GoalSourceError as e:
                raise Refused(e.detail) from e
        _await_materials(d, uid, ids, False, ctx)
        materials = read(before_layout=True)
    decided = material_use(goal, a.use, materials)
    if decided is not None and decided.use is None:     # one paper, no words: ask first
        raise Refused(ASK_USE)
    if any(m.row.text_first for m in materials):
        _await_materials(d, ctx.user_id, ids, True, ctx)
        materials = read()
        decided = material_use(goal, a.use, materials)
    if decided is not None and decided.use == "understand":
        if len(materials) > 1:
            raise Refused(MSG_UNDERSTAND_ONE)
        content["use"] = "understand"
        return _reading_plan(content, materials, snap, ctx, d, a.notes.strip())
    if decided is not None:
        content["use"] = decided.use
        if decided.default:
            content["use_default"] = True
    if ids and decided is None:     # no reader: the blocks cannot be planned from the materials
        raise Refused(MATERIALS_UNREADABLE)
    return _blocks_plan(content, materials, snap, ctx, d, a.notes.strip())


def _await_materials(d: ActionDeps, uid: str, ids: Sequence[str], parse: bool,
                     ctx: ToolContext) -> None:
    """`ActionDeps.await_materials`: too long a wait is the route's own refusal."""
    if d.await_materials is None:
        return
    try:
        d.await_materials(uid, ids, parse, ctx.progress)
    except MaterialsNotReady as e:
        raise Refused(MSG_SOURCE_READING) from e


MODEL_UNAVAILABLE = "请切换模型重试"
# model-facing: a turn that repeats the same words only spends again (live: 8 分 50 秒)
READING_FAILED = ("没排好怎么读：段落已经自动修正过，还是对不上原文。同样的话再调 new_goal 也一样，不要再调；"
                  "告诉他这次没排好，请切换模型重试")
# one paper and no words for it: the model asks in chat, then calls again
ASK_USE = ("这份资料像一篇论文，他没说要怎么用：先在聊天里问他一句——是带他读懂这一篇，还是围绕它的主题"
           "系统地学；他回答后再调用 new_goal，带上 use（understand 或 follow / reference）")


def _blocks_progress(ctx: ToolContext, titles: Sequence[str], understand: bool = False):
    """plan_blocks' steps as the turn's status line (`ToolContext.progress`; None: not shown);
    `understand`: the 读懂这篇 line (reading_step_line)."""
    if ctx.progress is None:
        return None
    say = ctx.progress

    def tell(step: str) -> None:
        try:
            say(reading_step_line(step, titles) if understand else blocks_step_line(step, titles))
        except Exception:  # noqa: BLE001 - a status line never fails the tool
            log.warning("blocks progress line failed", exc_info=True)
    return tell


def _plan_blocks(snap: Snapshot, ctx: ToolContext, d: ActionDeps, goal: str,
                 words: Sequence[str], sources: Sequence[Any], notes: str = "",
                 mode: str = "follow", understand: bool = False):
    """`wikiapp.goal.plan_goal_blocks` on the user's metered gateway (`ActionDeps.gateway`: the
    calls are the turn's, metered to the learner); what they cost is charged to
    the turn (`ToolContext.charge`: the row's turn cost and the turn's cost include it, failed
    calls too); every model failure is a `Refused` with the learner-language reason (no row).
    `understand`: S1's understand mode over the one material (its units' ids from
    `ActionDeps.new_id`), the reply lines on as for a learning goal."""
    try:
        gw = d.gateway(ctx.user_id)
    except LLMUnavailable:
        gw = None
    if gw is None:
        raise Refused(MODEL_UNAVAILABLE)
    try:
        # A crash during S1 re-runs it when the durable turn replays this step (the row is
        # written only after it returned): the tool's step makes exactly this one call.
        return plan_goal_blocks(snap, gw, ctx.user_id, goal, words, now=d.clock(),
                                sources=sources, notes=notes,
                                use="understand" if understand else "learn",
                                mode="reference" if mode == "reference" else "follow",
                                new_id=d.new_id if understand else None,
                                embedder=d.embedder,
                                progress=_blocks_progress(ctx, [getattr(s, "title", "")
                                                                for s in sources], understand))
    except (LLMUnavailable, *LLM_UNAVAILABLE) as e:
        raise Refused(MODEL_UNAVAILABLE) from e
    except LLM_BUDGET as e:
        raise Refused(e.line("没法拆这个目标")) from e
    except (IntakeError, *LLM_FAILURES) as e:
        log.warning("blocks for %s failed: %s", ctx.user_id, e)
        raise Refused(tr(READING_FAILED if understand else
                         "The model could not organize this goal. Switch models and try again.",
                         lang=snap.state.language), code="goal_plan_failed") from e
    finally:            # the tool gateway's calls are the turn's spend (the card's cost too)
        if ctx.charge is not None:
            ctx.charge(getattr(gw, "cost", None))


def _blocks_plan(content: dict[str, Any], materials: Sequence[Any], snap: Snapshot,
                 ctx: ToolContext, d: ActionDeps, notes: str = "") -> Plan:
    said = content["goal"]

    res = _plan_blocks(snap, ctx, d, content["goal"], content["words"],
                       [m.toc for m in materials], notes, str(content.get("use") or "follow"))
    if res.dropped:   # what S1 wrote that could not be used: the log only
        log.info("blocks dropped for %s: %s", ctx.user_id, list(res.dropped))
    goal = res.goal
    # the goal record (S1): his words as S1 read them, his conditions for this goal
    base = {**content, "goal": goal, "words": list(res.words), "limits": list(res.limits),
            "session_id": ctx.session_id, "said": said}
    if materials:
        base["source_titles"] = [m.row.title for m in materials]
    title = res.title or goal
    out = _blocks_content(base, title, res.blocks, {
        "framing": res.framing, "caveat": res.caveat, "mainline": res.mainline,
        "start": list(res.start), "question": res.question})
    if res.stated_beginner:   # kept for the blocks a chat edit adds (never diagnosed)
        out["beginner"] = res.beginner_quote
    return Plan(kind="goal_new", title=_blocks_title(title, len(res.blocks)), content=out,
                why=_blocks_why(out, len(res.blocks)), items=_blocks_items(out),
                note=_first_brief(out))


def _reading_plan(content: dict[str, Any], materials: Sequence[Any], snap: Snapshot,
                  ctx: ToolContext, d: ActionDeps, notes: str = "") -> Plan:
    """读懂这篇's draft: S1's understand mode in this turn (one call on the learner's
    metered gateway, the status line as for blocks), its prerequisites as the draft's `blocks`
    (the same rows and card list as a blocks draft, so `edit_goal_blocks` and the card edit them)
    and its units as `reading` (a ReadingPlan dump, unit ids already fixed); `limits` and the reply
    lines as a blocks draft has them. The same reading already begun (its map id: the goal text
    S1 will work on + the material, `reading_map_id`) is refused BEFORE S1 runs (GOAL_IN_PROGRESS):
    a re-sent 读懂 costs no call."""
    said = content["goal"]
    tocs = [m.toc for m in materials]
    text, _ = _source_goal(said, tocs, "understand")
    old = snap.state.maps.get(reading_map_id(text, tocs[0].source_id)) if tocs else None
    if old is not None and _map_progress(snap.state, old, AspectKView(snap.k, d.clock())):
        raise Refused(GOAL_IN_PROGRESS)

    res = _plan_blocks(snap, ctx, d, said, content["words"], [m.toc for m in materials], notes,
                       understand=True)
    if res.reading is None:        # plan_blocks raises first; never a reading draft without units
        raise Refused(READING_FAILED)
    if res.dropped:   # what S1 wrote that could not be used: the log only
        log.info("reading plan dropped for %s: %s", ctx.user_id, list(res.dropped))
    base = {**content, "goal": res.goal, "words": list(res.words), "limits": list(res.limits),
            "session_id": ctx.session_id, "said": said,
            "source_titles": [m.row.title for m in materials]}
    out = _blocks_content(base, res.title or res.goal, res.blocks, {
        "framing": res.framing, "caveat": res.caveat, "mainline": res.mainline,
        "start": list(res.start), "question": res.question})
    out["reading"] = res.reading.model_dump(mode="json")
    if res.stated_beginner:
        out["beginner"] = res.beginner_quote
    return Plan(kind="goal_new", title=_reading_title(out), content=out, why=_reading_why(out),
                items=_blocks_items(out), note=_first_brief(out))


class ReadingEditArg(_A):
    op: Literal["merge", "skip", "unskip"] = Field(description=(
        "merge=相邻的几段合成一段；skip=这一段不读；unskip=恢复一段不读的"))
    units: list[int] = Field(min_length=1, max_length=8, description=(
        "段号，照最新草稿里的编号：merge 给相邻的几段（合成后在第一段的位置），skip / unskip 给一段"))
    title: str = Field(default="", max_length=120, description="merge：合并后的标题，可省略")


class EditReadingArgs(_A):
    ops: list[ReadingEditArg] = Field(min_length=1, description="按顺序执行的改动")


NO_READING_DRAFT = "现在没有待确认的带读草稿"
READING_CONFIRMED = "这份带读已经确认了，分段不能再改"
_READING_OP = {"merge": "合并第 {} 段", "skip": "第 {} 段不读", "unskip": "恢复第 {} 段"}


def _reading_op(plan: Any, e: ReadingEditArg, ids: Mapping[int, str]) -> tuple[Any, str]:
    """One edit on the draft's plan (goals/reading's stability ops: ReadingRefused; Refused for a
    number the draft does not have) and what it changed. `ids`: number → unit id as the draft was
    before this call's edits, so every op's numbers are the ones the learner saw."""
    if any(n not in ids for n in e.units):
        raise Refused("草稿里没有这一段")
    if e.op == "merge":
        if len(e.units) < 2:
            raise Refused("合并要至少两段")
        first = ids[e.units[0]]
        for n in e.units[1:]:
            plan = merge_units(plan, first, ids[n], title=e.title)
        merged = next(u for u in plan.units if u.unit_id == first)
        return plan, f"第 {'、'.join(map(str, e.units))} 段合成了一段「{merged.title}」"
    if len(e.units) != 1:
        raise Refused("一次只能给一段")
    if e.op == "skip":
        return skip_unit(plan, ids[e.units[0]]), f"第 {e.units[0]} 段设成了不读"
    return unskip_unit(plan, ids[e.units[0]]), f"第 {e.units[0]} 段恢复成要读"


def _edit_reading(a: EditReadingArgs, snap: Snapshot, ctx: ToolContext, d: ActionDeps) -> Plan:
    """The session's latest 读懂这篇 draft with the learner's unit edits (merge
    adjacent units, skip one, restore one; no model call — 「第 2 段太长」 is new_goal again with
    his words): a NEW `goal_new` row, the old one rejected "replaced" in the same transaction, as
    `edit_goal_blocks`. A merge keeps the first unit's id. Only what cannot be done is refused (no
    draft, a confirmed one, every op inexecutable); the note says what changed and what not."""
    old = d.ledger.latest(ctx.user_id, "goal_new", match={"session_id": ctx.session_id},
                          has="reading")
    if old is None or old.status in ("rejected", "undone", "failed"):
        raise Refused(NO_READING_DRAFT)
    if old.status != "proposed":
        raise Refused(READING_CONFIRMED)
    plan = _content_reading(old.content)
    ids = {u.order: u.unit_id for u in plan.units}
    done: list[str] = []
    failed: list[str] = []
    for e in a.ops:
        what = _READING_OP[e.op].format("、".join(map(str, e.units)))
        try:
            plan, changed = _reading_op(plan, e, ids)
        except ReadingRefused as x:
            failed.append(f"{what}（{refused_text(x)}）")
            continue
        except Refused as x:
            failed.append(f"{what}（{x}）")
            continue
        done.append(changed)
    if len(failed) == len(a.ops):
        raise Refused("这些改动都做不了：" + "；".join(failed))
    content = {k: v for k, v in old.content.items()
               if k not in ("confirm", "replaces", "changes", "refused")}
    content["reading"] = plan.model_dump(mode="json")
    content.update(replaces=old.action_id, changes=done, refused=failed)
    return Plan(kind="goal_new", title=_reading_title(content), content=content,
                why=_reading_why(content), items=_blocks_items(content),
                replaces=old.action_id, note=_edit_brief(content))


class MarkSourceUseArgs(_A):
    source_id: str | None = Field(default=None, description="哪份资料（标题或 id）；省略=他只有一份资料时就是它")
    use: Literal["exam", "learn", "understand"] = Field(description=(
        "exam=往年题 / 真题；learn=收进资料以后学（要读懂一篇是开目标，用 new_goal，不要只在这里标 understand）"))


_USE_ZH = {"exam": "往年题", "learn": "以后要学的资料", "understand": "要读懂的文章"}


def _mark_source_use(a: MarkSourceUseArgs, snap: Snapshot, ctx: ToolContext,
                     d: ActionDeps) -> Plan:
    if d.sources is None:
        raise Refused("现在看不到资料")
    src = d.sources.get(ctx.user_id, names.source_id(d.sources, ctx.user_id, a.source_id))
    if src is None:           # another user's or a deleted source reads exactly like an unknown one
        raise Refused(f"没有这份资料：{a.source_id}")
    return Plan(kind="source_use", title=_clip_title(f"将《{src.title}》标记为{_USE_ZH[a.use]}"),
                content={"source_id": src.source_id, "use": a.use, "session_id": ctx.session_id})
