from typing import Any, Literal

from pydantic import Field

from evowiki.agent.tools import ToolContext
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
    cell: str = Field(min_length=3, max_length=120,
                      description="这道确认题测的格子 id，必须是这一段的格子")


class CardSpec(_A):
    section_id: str = Field(description="段 id（见 read_page 大纲）")
    cue: str | None = Field(default=None, max_length=200, description=CUE_DESC)
    answer: str | None = Field(default=None, max_length=ANSWER_MAX, description=f"复习卡的背面：{CUE_ANSWER}；给 cue 时必须给")
    check: CardCheck | None = Field(default=None, description="另外加的一道确认题，你写好")


class MakeCardsArgs(_A):
    page: str = Field(description="页面 id")
    cards: list[CardSpec] = Field(min_length=1, description="给哪几段做什么卡")


def _make_cards(a: MakeCardsArgs, snap: Snapshot, ctx: ToolContext, d: ActionDeps) -> Plan:
    rec = _page(snap, a.page, written=True)
    ids = {s.id for s in rec.page.outline.sections}                  # type: ignore[union-attr]
    cards = []
    for c in a.cards:
        if c.section_id not in ids:
            raise Refused(f"页面「{rec.title}」没有这一段：{c.section_id}")
        if not c.cue and c.check is None:
            raise Refused(f"段 {c.section_id} 要给回想提示（cue）或者要确认题（check）")
        sec = next(s for s in rec.page.outline.sections                      # type: ignore[union-attr]
                   if s.id == c.section_id)
        if c.cue and not sec.cells:                # no cell: nothing would ever bring the card up
            raise Refused(f"段 {c.section_id} 没有对应的格子，回想卡不会到期")
        if c.cue and not (c.answer or "").strip():
            raise Refused(f"段 {c.section_id} 给了回想提示，还要给答案（answer）")
        check = None
        if c.check is not None:
            if c.check.cell not in sec.cells:
                raise Refused(f"确认题的格子「{c.check.cell}」不是段 {c.section_id} 的格子")
            try:
                check = checked_item(c.check.cell, c.check)
            except ItemRefused as exc:
                raise Refused(f"段 {c.section_id} 的确认题：{exc}") from exc
        cards.append({"section_id": c.section_id,
                      **({"cue": c.cue.strip(), "answer": (c.answer or "").strip()} if c.cue else {}),
                      **({"check": check.model_dump(mode="json")} if check is not None else {})})
    return Plan(kind="card_new", title=_clip_title(f"为「{rec.title}」制作 {len(cards)} 张复习卡"),
                content={"page_id": rec.page_id, "cards": cards}, page_id=rec.page_id,
                page_version=page_fingerprint(rec))


class FixCardArgs(_A):
    card_id: str = Field(description="复习卡 id（见 read_reviews）")
    opinion: str = Field(min_length=1, max_length=500, description="这张卡哪里有问题")
    cue: str | None = Field(default=None, max_length=200, description=CUE_DESC + "；改回想卡时给")
    answer: str | None = Field(default=None, max_length=ANSWER_MAX, description=f"复习卡的背面：{CUE_ANSWER}；改回想卡时给")
    check: ItemArg | None = Field(default=None, description="确认题卡的新题；改确认题卡时给，测原来的格子")


def _card(snap: Snapshot, card_id: str):
    card = find_card(snap.state, card_id)
    if card is None:
        raise Refused(f"没有这张复习卡：{card_id}（用 read_reviews 看到期的卡）")
    return card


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
    card = _card(snap, a.card_id)
    return Plan(kind="card_fix", title=_clip_title(f"修改「{card.rec.title}」的一张复习卡"),
                why=a.opinion,
                content={"op": "fix", "card_id": a.card_id, "opinion": a.opinion.strip(),
                         **_new_face(card, a)},
                page_id=card.rec.page_id, page_version=page_fingerprint(card.rec))


class DropCardArgs(_A):
    card_id: str = Field(description="复习卡 id（见 read_reviews）")


def _drop_card(a: DropCardArgs, snap: Snapshot, ctx: ToolContext, d: ActionDeps) -> Plan:
    card = _card(snap, a.card_id)
    return Plan(kind="card_fix", title=_clip_title(f"停用「{card.rec.title}」的一张复习卡"),
                content={"op": "drop", "card_id": a.card_id}, page_id=card.rec.page_id,
                page_version=page_fingerprint(card.rec))


class PostponeReviewsArgs(_A):
    days: int = Field(ge=1, le=365)
    scope: Literal["all", "goal", "cells"] = "all"
    goal_id: str | None = Field(default=None, description="scope=goal")
    cells: list[str] = Field(default_factory=list, description="scope=cells：格子 id，如 zscore.procedure")


def _postpone_reviews(a: PostponeReviewsArgs, snap: Snapshot, ctx: ToolContext,
                      d: ActionDeps) -> Plan:
    content: dict[str, Any] = {"days": a.days, "scope": a.scope}
    what = "到期的复习"
    if a.scope == "goal":
        if a.goal_id is None or a.goal_id not in snap.state.paths:
            raise Refused("scope=goal 要给路径 id（goal_id）")
        content["goal_id"] = a.goal_id
        what = f"「{snap.state.paths[a.goal_id].path.goal}」的复习"
    elif a.scope == "cells":
        if not a.cells:
            raise Refused("scope=cells 要给格子 id")
        known = {f"{c}.{x}" for c in snap.k.concept_ids() for x in snap.k.aspects(c)}
        if bad := [c for c in a.cells if c not in known]:
            raise Refused(f"没有这个格子：{bad[0]}")
        content["cells"] = list(dict.fromkeys(a.cells))
        what = f"{len(content['cells'])} 个格子的复习"
    return Plan(kind="review_postpone", title=_clip_title(f"将{what}推迟 {a.days} 天"),
                content=content)
