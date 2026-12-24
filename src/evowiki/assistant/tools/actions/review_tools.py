from typing import Any

from pydantic import Field, model_validator

from evowiki.agent.refs import find, only
from evowiki.agent.tools import ToolContext
from evowiki.assistant.tools import names
from evowiki.assistant.tools.items import ItemArg, ItemRefused, checked_item
from evowiki.goals.itemflaws import near_duplicate
from evowiki.goals.text import ANSWER_MAX, CUE_ANSWER, CUE_ASK, CUE_MAX
from evowiki.wikiapp.page_version import page_fingerprint
from evowiki.wikiapp.repo import Snapshot
from evowiki.wikiapp.review_cards import find_card, summary_cue

from .common import _A, ActionDeps, Plan, Refused, _clip_title
from .page_tools import _page

# ---- cards / reviews ----

CUE_DESC = f"复习卡的正面：{CUE_ASK}"


class CardCheck(ItemArg):
    cell: str | None = Field(default=None, max_length=120, description=(
        "这道题测的格子 id（read_page 大纲里这一段的「格子」）；这一段只有一个格子就省略"))


class CardSpec(_A):
    section_id: str = Field(description="哪一段：小节标题，或 read_page 里的段 id")
    cue: str | None = Field(default=None, max_length=200, description=CUE_DESC)
    answer: str | None = Field(default=None, max_length=ANSWER_MAX, description=f"复习卡的背面：{CUE_ANSWER}；给 cue 时必须给")
    check: CardCheck | None = Field(default=None, description="另外加的一道确认题，你写好")


class MakeCardsArgs(_A):
    page: str | None = Field(default=None, description="给哪一页做卡（标题），省略=他现在打开的页")
    cards: list[CardSpec] = Field(min_length=1, description="给哪几段做什么卡；一段最多一张回想卡加一道确认题")


def _make_cards(a: MakeCardsArgs, snap: Snapshot, ctx: ToolContext, d: ActionDeps) -> Plan:
    rec = _page(snap, a.page, current=ctx.page_id, written=True)
    cards = []
    seen: set[tuple[str, str]] = set()
    for c in a.cards:
        sid = names.section_id(rec.page, c.section_id)
        for what, given in (("回想卡（cue + answer）", c.cue), ("确认题（check）", c.check)):
            if given and (sid, what) in seen:
                raise Refused(f"段 {c.section_id} 写了两张{what}。一段最多一张回想卡加一道确认题：把两张合成一张，或把第二张改成另一种")
            if given:
                seen.add((sid, what))
        if not c.cue and c.check is None:
            raise Refused(f"段 {c.section_id} 要给回想提示（cue）或者要确认题（check）")
        sec = next(s for s in rec.page.outline.sections                      # type: ignore[union-attr]
                   if s.id == sid)
        if c.cue and not sec.cells:                # no cell: nothing would ever bring the card up
            raise Refused(f"段 {c.section_id} 没有对应的格子，回想卡不会到期")
        if c.cue and not (c.answer or "").strip():
            raise Refused(f"段 {c.section_id} 给了回想提示，还要给答案（answer）")
        check = None
        if c.check is not None:
            cell = sec.cells[0] if len(sec.cells) == 1 else c.check.cell
            if cell not in sec.cells:
                raise Refused(f"段 {c.section_id} 的确认题要用 cell 说明测哪个格子，只能是：{'、'.join(sec.cells) or '（这一段没有格子，做不了确认题）'}")
            try:
                check = checked_item(cell, c.check)
            except ItemRefused as exc:
                raise Refused(f"段 {c.section_id} 的确认题：{exc}") from exc
        cards.append({"section_id": sid,
                      **({"cue": c.cue.strip(), "answer": (c.answer or "").strip()} if c.cue else {}),
                      **({"check": check.model_dump(mode="json")} if check is not None else {})})
    return Plan(kind="card_new", title=_clip_title(f"为「{rec.title}」制作 {len(cards)} 张复习卡"),
                content={"page_id": rec.page_id, "cards": cards}, page_id=rec.page_id,
                page_version=page_fingerprint(rec))


class FixCardArgs(_A):
    card_id: str | None = Field(default=None, description="哪张卡：写卡上的问题（一部分也行）、它的小节标题或 id；省略=他只有一张卡时就是它")
    opinion: str = Field(default="", max_length=500, description="他说这张卡哪里不好，省略=记他这条消息")
    cue: str | None = Field(default=None, max_length=200, description=CUE_DESC + "；改回想卡时给")
    answer: str | None = Field(default=None, max_length=ANSWER_MAX, description=f"复习卡的背面：{CUE_ANSWER}；改回想卡时给")
    check: ItemArg | None = Field(default=None, description="确认题卡的新题；改确认题卡时给，测原来的格子")


def _card(snap: Snapshot, ref: str | None):
    """(id, card) of the review card `ref` names; left out: his only one."""
    have = names.cards(snap.state)
    cid = only(have, "复习卡", "card_id") if ref is None else find(ref, have, "复习卡")
    card = find_card(snap.state, cid)
    assert card is not None                      # `names.cards` lists only cards that are there
    return cid, card


def _new_face(card, a: FixCardArgs) -> dict[str, Any]:
    """The card's new text from the args, checked as the old model rewrite was."""
    if card.mode == "cue":
        cue = " ".join((a.cue or "").split())
        answer = (a.answer or "").strip()
        if a.check is not None or not cue or not answer:
            raise Refused("这是一张回想卡：给回想提示（cue）和答案（answer）")
        old = card.page.texts[card.section.id]
        if len(cue) > CUE_MAX or summary_cue(cue) or (cue, answer) == (old.cue, old.answer):
            raise Refused(f"回想提示要换成问正文里一个具体的点，不超过 {CUE_MAX} 字：{cue}")
        return {"cue": cue, "answer": answer}
    old = card.section.check
    if a.check is None or a.cue is not None or old is None:
        raise Refused("这是一张确认题卡：给新的题（check）")
    try:
        item = checked_item(old.cell, a.check)
    except ItemRefused as exc:
        raise Refused(str(exc)) from exc
    if flaws := near_duplicate(item, old, rekey=True):
        raise Refused("新题和原来的太像：" + "；".join(flaws))
    return {"check": item.model_dump(mode="json")}


def _fix_card(a: FixCardArgs, snap: Snapshot, ctx: ToolContext, d: ActionDeps) -> Plan:
    cid, card = _card(snap, a.card_id)
    opinion = (a.opinion.strip() or " ".join(ctx.current_words))[:500]
    return Plan(kind="card_fix", title=_clip_title(f"修改「{card.rec.title}」的一张复习卡"),
                why=opinion,
                content={"op": "fix", "card_id": cid, "opinion": opinion,
                         **_new_face(card, a)},
                page_id=card.rec.page_id, page_version=page_fingerprint(card.rec))


class DropCardArgs(_A):
    card_id: str | None = Field(default=None, description="哪张卡：写卡上的问题（一部分也行）、它的小节标题或 id；省略=他只有一张卡时就是它")


def _drop_card(a: DropCardArgs, snap: Snapshot, ctx: ToolContext, d: ActionDeps) -> Plan:
    cid, card = _card(snap, a.card_id)
    return Plan(kind="card_fix", title=_clip_title(f"停用「{card.rec.title}」的一张复习卡"),
                content={"op": "drop", "card_id": cid}, page_id=card.rec.page_id,
                page_version=page_fingerprint(card.rec))


class PostponeReviewsArgs(_A):
    days: int = Field(ge=1, le=365, description="推迟几天")
    goal_id: str | None = Field(default=None, description="只推迟一个目标的复习时写：目标的名字")
    cells: list[str] = Field(default_factory=list, description=(
        "只推迟几个知识点的复习时写：知识点的名字，或某一个格子的 id（如 zscore.procedure）；"
        "goal_id 和 cells 都省略=所有到期的复习"))

    @model_validator(mode="after")
    def _one_scope(self) -> "PostponeReviewsArgs":
        if self.goal_id is not None and self.cells:
            raise ValueError("goal_id 和 cells 只给一个")
        return self


def _postpone_reviews(a: PostponeReviewsArgs, snap: Snapshot, ctx: ToolContext,
                      d: ActionDeps) -> Plan:
    content: dict[str, Any] = {"days": a.days, "scope": "all"}
    what = "到期的复习"
    if a.goal_id is not None:
        gid = names.path_id(snap.state, a.goal_id)
        content.update(scope="goal", goal_id=gid)
        what = f"「{snap.state.paths[gid].path.goal}」的复习"
    elif a.cells:
        found = names.cells(snap.state, snap.k, a.cells)
        content.update(scope="cells", cells=found)
        what = f"{len(found)} 个格子的复习"
    return Plan(kind="review_postpone", title=_clip_title(f"将{what}推迟 {a.days} 天"),
                content=content)
