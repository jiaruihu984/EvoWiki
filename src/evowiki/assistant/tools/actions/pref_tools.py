from typing import Any

from pydantic import Field

from evowiki.actions.ledger import ActionRefused
from evowiki.agent.tools import ActionItem, ToolContext
from evowiki.bot.executors_graph import SettingsExecutor, exemplar_in
from evowiki.wikiapp import teachspec as tspec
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
    item_id: str = Field(default="", max_length=80, description=(
        "按哪条讲解规则改写（规则 id）；不知道 id 就省略，会列出现有规则供你选"))
    page_ids: list[str] = Field(default_factory=list, max_length=60, description=(
        "只改这几页；省略=这条规则适用、写在这条规则之前的所有页面"))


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


def _restyle(a: RestyleArgs, snap: Snapshot, ctx: ToolContext, d: ActionDeps) -> Plan:
    state = snap.state
    rule = next((i for i in tspec.effective_spec(state).items if i.item_id == a.item_id), None)
    if rule is None:
        rules = "\n".join(f"- {i.item_id}：{i.text}（{SCOPE_ZH.get(i.scope, i.scope)}"
                          + (f"，只用在「{i.domain}」" if i.domain else "") + "）"
                          for i in tspec.effective_spec(state).items)
        raise Refused(f"没有这条讲解规则：{a.item_id or '没给 id'}。现有规则（新的在后）：\n{rules or '还没有'}")
    if rule.authority == "pending":
        raise Refused("这条规则还在等他确认，确认以后才能按它改旧页面")
    cands = restyle_candidates(state, a.item_id)
    if a.page_ids:
        if bad := [p for p in a.page_ids if p not in cands]:
            raise Refused(f"「{bad[0]}」不是按旧规则写的、这条规则适用的页面")
        cands = list(dict.fromkeys(a.page_ids))
    if not cands:
        raise Refused("没有要改的旧页面：这条规则适用的页面都是按它写的")
    pages = [{"key": p, "title": state.pages[p].title, "page_id": p} for p in cands]
    return Plan(kind="restyle_pages",
                title=_clip_title(f"根据「{rule.text}」重写 {len(cands)} 个旧页面"),
                content={"item_id": a.item_id, "pages": pages},
                items=tuple(ActionItem(key=p["key"], title=p["title"], page_id=p["page_id"])
                            for p in pages),
                note="确认后这些页下次打开时按新规则重写。")


SETTING_NAMES = {"today_cap": "每天的建议条数", "paused": "暂停",
                 "paused_until": "暂停到什么时候", "kinds": "提醒的种类", "levels": "哪些动作要先问",
                 "daily_hour": "每天提醒的时间", "daily_minute": "每天提醒的时间", "timezone": "时区"}


class BotSettingsArgs(_A):
    changes: dict[str, Any] = Field(min_length=1, description=(
        "要改的设置字段和新值：today_cap 每天往「今天」放几条建议（0-50，不是页数）；"
        "paused 暂停（no / until 配合 paused_until / always）；daily_hour 每天几点提醒（0-23）；"
        "kinds 每种提醒的开关；levels 哪些动作要先问，只能改得更严，如 {\"levels\": {\"new_page\": \"ask\"}}。"
        "没有每天学几页、写几页的上限。他要的东西这里没有就照实说，不改别的字段代替。"))


def _bot_settings(a: BotSettingsArgs, snap: Snapshot, ctx: ToolContext, d: ActionDeps) -> Plan:
    if "page_cap" in a.changes:     # its rule is off: a change would show as done and do nothing
        raise Refused("没有这个设置")
    try:       # validated BEFORE anything is proposed: a bad value is a tool error, no row
        changed = SettingsExecutor._changes(d.ledger.settings(ctx.user_id),
                                            {"changes": a.changes})
    except ActionRefused as e:
        raise Refused(e.detail) from e
    if not changed:
        raise Refused("这些设置已经是这样了")
    names = "、".join(dict.fromkeys(SETTING_NAMES.get(k, k) for k in sorted(a.changes)))
    return Plan(kind="settings", title=_clip_title(f"修改 Bot 设置：{names}"),
                content={"changes": a.changes})


class SetExemplarArgs(_A):
    page_id: str | None = Field(default=None, description=(
        "要设成样板页的 Wiki 页面 id；省略=他现在打开的这一页"))
    source_id: str | None = Field(default=None, description=(
        "他发到聊天里的笔记（附件的 source_id，见「本会话的附件」）；设他自己的笔记时用，和 page_id 只给一个"))


def _set_exemplar(a: SetExemplarArgs, snap: Snapshot, ctx: ToolContext, d: ActionDeps) -> Plan:
    if a.page_id is not None and a.source_id is not None:
        raise Refused("页面和笔记只能给一个")
    if a.source_id is not None:
        content: dict[str, Any] = {"kind": "vault_note", "source_id": a.source_id}
    elif (pid := a.page_id or ctx.page_id) is not None:
        content = {"kind": "wiki_page", "page_id": pid}
    else:
        raise Refused("要说明是哪一页：在那一页上说，或者把笔记发到聊天里")
    try:       # checked BEFORE anything is written: a bad page / note is a tool error, no row
        _, title = exemplar_in(snap.state, content, d.sources, ctx.user_id)
    except ActionRefused as e:
        raise Refused(e.detail) from e
    return Plan(kind="exemplar", title=_clip_title(f"将「{title}」设为样板页"), content=content)
