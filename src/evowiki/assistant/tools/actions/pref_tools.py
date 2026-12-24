from datetime import datetime, time, timedelta
from typing import Any, Literal, get_args
from zoneinfo import ZoneInfo

from pydantic import Field, model_validator

from evowiki.actions.ledger import ActionRefused
from evowiki.agent.refs import Named, find
from evowiki.agent.tools import ActionItem, ToolContext
from evowiki.assistant.tools import names
from evowiki.bot.executors_graph import SettingsExecutor, exemplar_in
from evowiki.contracts.bot_settings import CHOOSABLE, TriggerKind
from evowiki.memory.markdown import pinned_lines
from evowiki.wikiapp import teachspec as tspec
from evowiki.wikiapp.guidelines import said_rules
from evowiki.wikiapp.repo import Snapshot
from evowiki.wikiapp.stale import page_version
from evowiki.wikiapp.state import WikiState

from .common import (
    _A,
    ActionDeps,
    Plan,
    Refused,
    _clip_title,
)

# ---- rules / settings ----

SCOPE_ZH = {"any": "所有页面", "concept": "讲概念时", "exercise": "做练习时", "quick": "快速版"}


class RestyleArgs(_A):
    item_id: str = Field(default="", max_length=400, description=(
        "按哪条改：写那条讲解偏好或约定里的话（一部分也行）；他没点名是哪条就省略=他自己定的最新一条"))
    page_ids: list[str] = Field(default_factory=list, max_length=60, description=(
        "只改这几页（标题）；省略=这条规则适用、写在这条规则之前的所有页面（按记住的约定改时，是所有写好的页面）"))


def restyle_candidates(state: WikiState, item_id: str) -> list[str]:
    """The written pages the rule applies to that were written under an older spec version (new
    pages already follow it)."""
    spec = tspec.effective_spec(state)
    out = []
    for pid, rec in state.pages.items():
        if not rec.has_body or pid in state.trashed_pages \
                or page_version(state, pid) >= spec.version:
            continue
        if any(i.item_id == item_id
               for i in tspec.applicable(spec, tspec.page_kind(state, pid), rec.domain)):
            out.append(pid)
    return out


def _remembered(a: RestyleArgs, user_id: str, d: ActionDeps, items, said) -> tuple[str, str] | None:
    """(topic, words) of the convention he had remembered (`remember`; the page writer reads those files)
    that `a` means; None: it is a rule of the spec."""
    files = d.memory_files.list_files(user_id) if d.memory_files is not None else ()
    kept = [(f.slug, line) for f in files for line in pinned_lines(f.content)]
    if a.item_id:
        if any(a.item_id == i.item_id for i in items):
            return None
        named = [Named(f"m{n}", (line,)) for n, (_, line) in enumerate(kept)]
        rid = find(a.item_id, [*(Named(i.item_id, (i.text,)) for i in items), *named], "讲解偏好或约定")
        return kept[int(rid[1:])] if any(rid == n.id for n in named) else None
    if said or not kept:
        return None
    if len(kept) > 1:
        raise Refused("他让记住的有好几条，用 item_id 写明按哪条改：" + "；".join(f"「{line}」" for _, line in kept))
    return kept[0]


def _restyle(a: RestyleArgs, snap: Snapshot, ctx: ToolContext, d: ActionDeps) -> Plan:
    state = snap.state
    items = tspec.effective_spec(state).items
    if (kept := _remembered(a, ctx.user_id, d, items, said_rules(state))) is not None:
        slug, line = kept
        written = [p for p, r in state.pages.items() if r.has_body and p not in state.trashed_pages]
        if a.page_ids:
            written = [p for p in dict.fromkeys(names.page_id(state, p, None) for p in a.page_ids) if p in written]
        elif slug != "MEMORY":
            raise Refused(f"「{line}」只对「{slug}」有效，用 page_ids 写明改哪几页")
        if not written:
            raise Refused("没有写好的页面可以改")
        return _restyle_plan("", line, written, state)
    if a.item_id:
        rid = find(a.item_id, [Named(i.item_id, (i.text,)) for i in items], "讲解偏好")
        rule = next(i for i in items if i.item_id == rid)
    else:                          # the newest rule he set himself (rules are kept oldest first)
        rule = next(iter(reversed(said_rules(state))), None)
    if rule is None:
        rules = "\n".join(f"- {i.item_id}：{i.text}（{SCOPE_ZH.get(i.scope, i.scope)}"
                          + (f"，只用在「{i.domain}」" if i.domain else "") + "）" for i in items)
        raise Refused(f"他自己还没有定过讲解偏好，要用 item_id 说明按哪条改。现有规则：\n{rules or '还没有'}")
    if rule.authority == "pending":
        raise Refused("这条规则还在等他确认，确认以后才能按它改旧页面")
    cands = restyle_candidates(state, rule.item_id)
    if a.page_ids:
        named = [names.page_id(state, p, None) for p in a.page_ids]
        if bad := [p for p in named if p not in cands]:
            raise Refused(f"「{state.pages[bad[0]].title}」不用改：它已经按这条规则写了，或者这条规则管不到它")
        cands = list(dict.fromkeys(named))
    if not cands:
        raise Refused("没有要改的旧页面：这条规则适用的页面都是按它写的")
    return _restyle_plan(rule.item_id, rule.text, cands, state)


def _restyle_plan(item_id: str, text: str, cands: list[str], state: WikiState) -> Plan:
    pages = [{"key": p, "title": state.pages[p].title, "page_id": p} for p in cands]
    return Plan(kind="restyle_pages",
                title=_clip_title(f"根据「{text}」重写 {len(cands)} 个旧页面"),
                content={"item_id": item_id, "pages": pages},
                items=tuple(ActionItem(key=p["key"], title=p["title"], page_id=p["page_id"])
                            for p in pages),
                note="确认后这些页下次打开时按新规则重写。")


SETTING_NAMES = {"today_cap": "每天的建议条数", "paused": "暂停",
                 "paused_until": "暂停到什么时候", "kinds": "提醒的种类", "levels": "哪些动作要先问",
                 "daily_hour": "每天提醒的时间", "daily_minute": "每天提醒的时间", "timezone": "时区"}


Choosable = Literal["new_page", "page_body", "delete_merge", "structure", "path", "rsi", "teaching_params"]
assert set(get_args(Choosable)) == set(CHOOSABLE)
KINDS_DESC = ("review_due=该复习了，wrong_answers=连着答错，goal_idle=目标很久没动，source_added=加了新资料，"
              "open_question=有问题没解决，idle_write=空闲时写页面，goal_review=每周回顾，card_stale=卡片过时，"
              "strategy_negative=讲法不合适，chat=页面上的提问建议")


class BotSettingsArgs(_A):
    """One argument per setting he can change by talking; only the ones given change."""

    today_cap: int | None = Field(default=None, ge=0, le=50, description="每天往「今天」放几条建议（不是页数）")
    paused: Literal["no", "today", "always"] | None = Field(default=None, description=(
        "today=今天不提醒了，always=一直不提醒，no=恢复提醒；停到某一天用 paused_until"))
    paused_until: str | None = Field(default=None, pattern=r"^\d{4}-\d{2}-\d{2}$", description=(
        "停到哪一天（YYYY-MM-DD），那一天开始恢复提醒"))
    daily_hour: int | None = Field(default=None, ge=0, le=23, description="每天几点提醒")
    daily_minute: int | None = Field(default=None, ge=0, le=59, description="每天提醒的分钟，如 8:30 的 30")
    timezone: str | None = Field(default=None, max_length=60, description="时区，如 Asia/Shanghai")
    kinds_on: list[TriggerKind] = Field(default_factory=list, description=f"打开哪几种提醒：{KINDS_DESC}")
    kinds_off: list[TriggerKind] = Field(default_factory=list, description="关掉哪几种提醒，取值同 kinds_on")
    ask_first: list[Choosable] = Field(default_factory=list, description=(
        "哪些事改成做之前先问他：new_page=新建页面，page_body=改页面正文，delete_merge=删除和合并，"
        "structure=改知识结构，path=调学习路径，rsi=改讲解规则，teaching_params=学习状态评估。只能改得更严"))

    @model_validator(mode="after")
    def _something(self) -> "BotSettingsArgs":
        if not self.model_dump(exclude_defaults=True):
            raise ValueError("至少要给一项要改的设置。他要的东西这里没有就照实说，不改别的设置代替")
        if self.paused is not None and self.paused_until is not None:
            raise ValueError("paused 和 paused_until 只给一个")
        return self


def _changes_of(a: BotSettingsArgs, now: datetime, zone: str) -> dict[str, Any]:
    """The stored settings' fields and new values (`BotSettings`) of what he asked for."""
    out: dict[str, Any] = {k: v for k in ("today_cap", "daily_hour", "daily_minute", "timezone")
                           if (v := getattr(a, k)) is not None}
    tz = ZoneInfo(zone)
    if a.paused in ("no", "always"):
        out["paused"] = a.paused
    elif a.paused == "today" or a.paused_until is not None:
        day = (now.astimezone(tz).date() + timedelta(days=1) if a.paused_until is None
               else datetime.fromisoformat(a.paused_until).date())
        until = datetime.combine(day, time(), tzinfo=tz)
        if until <= now:
            raise Refused("paused_until 要写今天以后的日期")
        out.update(paused="until", paused_until=until.isoformat())
    if a.kinds_on or a.kinds_off:
        out["kinds"] = {**dict.fromkeys(a.kinds_on, True), **dict.fromkeys(a.kinds_off, False)}
    if a.ask_first:
        out["levels"] = dict.fromkeys(a.ask_first, "ask")
    return out


def _bot_settings(a: BotSettingsArgs, snap: Snapshot, ctx: ToolContext, d: ActionDeps) -> Plan:
    try:
        changes = _changes_of(a, d.clock(), d.timezone(ctx.user_id))
    except ValueError as e:
        raise Refused("paused_until 不是一个真的日期，要写成 YYYY-MM-DD") from e
    try:       # validated BEFORE anything is proposed: a bad value is a tool error, no row
        changed = SettingsExecutor._changes(d.ledger.settings(ctx.user_id),
                                            {"changes": changes})
    except ActionRefused as e:
        raise Refused(e.detail) from e
    if not changed:
        raise Refused("这些设置已经是这样了")
    names = "、".join(dict.fromkeys(SETTING_NAMES.get(k, k) for k in sorted(changes)))
    return Plan(kind="settings", title=_clip_title(f"修改 Bot 设置：{names}"),
                content={"changes": changes})


class SetExemplarArgs(_A):
    page_id: str | None = Field(default=None, description=(
        "设哪一页（标题）；省略=他现在打开的这一页"))
    source_id: str | None = Field(default=None, description=(
        "他发到聊天里的笔记（标题或 id，见「本会话的附件」）；设他自己的笔记时才写，和 page_id 只给一个"))


def _set_exemplar(a: SetExemplarArgs, snap: Snapshot, ctx: ToolContext, d: ActionDeps) -> Plan:
    if a.page_id is not None and a.source_id is not None:
        raise Refused("页面和笔记只能给一个")
    if a.source_id is not None:
        sid = names.source_id(d.sources, ctx.user_id, a.source_id) if d.sources is not None else a.source_id
        content: dict[str, Any] = {"kind": "vault_note", "source_id": sid}
    elif a.page_id is not None or ctx.page_id is not None:
        content = {"kind": "wiki_page", "page_id": names.page_id(snap.state, a.page_id, ctx.page_id)}
    else:
        raise Refused("要说明是哪一页：在那一页上说，或者把笔记发到聊天里")
    try:       # checked BEFORE anything is written: a bad page / note is a tool error, no row
        _, title = exemplar_in(snap.state, content, d.sources, ctx.user_id)
    except ActionRefused as e:
        raise Refused(e.detail) from e
    return Plan(kind="exemplar", title=_clip_title(f"将「{title}」设为样板页"), content=content)
