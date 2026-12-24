import logging
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, ValidationError

from evowiki.actions.ledger import (
    REPLACED,
    SPLIT_FRESH,
    TURN_COST,
    ActionLedger,
    ActionRow,
    NotDecidable,
    can_undo,
    made_of,
)
from evowiki.agent import durable
from evowiki.agent.effects import EffectConflict
from evowiki.agent.refs import NotNamed
from evowiki.agent.tool_helpers import fail, parse_args, run_guarded, spec, validation_errors
from evowiki.agent.tools import ActionCard, ActionItem, ToolContext, ToolResult
from evowiki.bot.bot_schemas import GOAL_RESULT, section_of
from evowiki.bot.executors_assistant import SCOPES
from evowiki.bot.presentation import action_detail, action_summary
from evowiki.retrieval.embed import Embedder
from evowiki.runtime.llm_calls import CountingGateway
from evowiki.sources.reader import SourceReader
from evowiki.store import bot as bot_store
from evowiki.wikiapp.repo import Repo, Snapshot

log = logging.getLogger(__package__)

SOURCE = "assistant"            # ActionRow.source of every row the assistant's tools write
# draft tools his next 「好」 does not confirm: the goal-blocks card's tail asks a question, and a
# 「可以」 answers it, it never confirms the blocks; the reading-goal card (edit_reading) is clicked too
NO_CHAT_CONFIRM = frozenset({"new_goal", "edit_goal_blocks", "edit_reading"})
TITLE_MAX = 120


class Refused(Exception):
    """A tool argument that does not fit the wiki: becomes `fail(message)`, nothing written."""

    def __init__(self, message: str, *, code: str | None = None):
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class ImportRequest:
    """One material `add_source` imports: `url` or `text` (exactly one), recorded as a use of the
    learner's current page / session."""

    url: str | None
    text: str | None
    title: str | None
    use: str
    page_id: str | None
    session_id: str | None


@dataclass(frozen=True)
class Imported:
    """The imported material (a repeat of the same bytes is the existing one)."""

    source_id: str
    title: str
    status: str                     # reading / ready / partial / failed
    error: str | None = None


class ImportFailed(Exception):
    """The import was refused (Chinese reason); `fetch`: the URL could not be read."""

    def __init__(self, reason: str, *, fetch: bool = False):
        super().__init__(reason)
        self.fetch = fetch


@dataclass
class ActionDeps:
    """What the action tools need. `gateway`: user id -> the metered gateway (None: no model) for
    the goal's blocks. `import_source(user_id, request)`: the materials import (the `/wiki/sources` path:
    store + `ImportJob`), raising `ImportFailed`; None = `add_source` refuses. `revise(user_id,
    page_id, source_ids, key)`: `wikiapp.source_revise.start_revise` (row + run), raising as it
    does; None = `revise_page` refuses. `practice(user_id, page_id, kind, covers, key)`: composes
    and render-checks the practice of `add_practice` now (`bot.practice.DeepPracticeWriter.compose`:
    the writer's practice run, keyed by the tool step's key; a `PracticeDraft`), raising
    ActionRefused; None = `add_practice` refuses. `sources`: the user's materials: `new_goal` checks its ids
    and takes the titles from it, `mark_source_use` checks the source against it (None: `new_goal`
    leaves the check to the executor, `mark_source_use` refuses)."""

    repo: Repo
    ledger: ActionLedger
    clock: Callable[[], datetime]
    new_id: Callable[[str], str]
    gateway: Callable[[str], CountingGateway | None] = lambda uid: None
    import_source: Callable[[str, ImportRequest], Imported] | None = None
    revise: Callable[[str, str, Sequence[str], str], tuple[ActionRow, str]] | None = None
    practice: Callable[[str, str, str, str, str], Any] | None = None
    illustrate: Callable[[str, str, str, str, str], Any] | None = None
    sources: SourceReader | None = None
    memory_files: Any = None          # his memory files (forget_memory looks there too)
    timezone: Callable[[str], str] = lambda uid: "Asia/Shanghai"   # user id -> Bot settings' zone
    memory_store: Any = None                                       # forget_memory's search; None: it refuses
    # the session store the memory store commits with
    memory_sessions: Any = None
    # user id -> the mean cost (USD) of his recent page writes (restyle_pages' estimate; None:
    # unknown, the card shows no estimate)
    # (user id, source ids, parse, say): `sources.uses.await_layout` for `new_goal`; None: no wait,
    # the reader's checks refuse a material still being read
    await_materials: Callable[[str, Sequence[str], bool, Callable[[str], None] | None], None] | None = None
    feedback_notify: Callable[[str], None] | None = None
    embedder: Embedder | None = None


@dataclass
class Plan:
    """What a tool wants written. `items`: the card's list. `page_id` / `page_version`: the row's
    freshness token of its one page (executors check `ActionRow.page_version`)."""

    kind: str
    title: str
    content: dict[str, Any]
    why: str = ""
    items: tuple[ActionItem, ...] = ()
    page_id: str | None = None
    page_version: str | None = None
    replaces: str | None = None     # a pending row this draft takes the place of (rejected "replaced")
    note: str = ""                  # said to the model after the card line (what was not done;
    #                                 a blocks draft: the blocks and the lines to word the reply from)


def _clip_title(text: str) -> str:
    text = " ".join(text.split())
    return text if len(text) <= TITLE_MAX else text[:TITLE_MAX - 1] + "…"


# ---- cards ----

def items_of(content: Mapping[str, Any]) -> tuple[ActionItem, ...]:
    """The card's list of a row: its `pages` (the draft's page list; for merge / reorder the
    `key` is the thing's id; a blocks draft's rows carry the block's `level`)."""
    out = []
    for p in content.get("pages") or ():
        if isinstance(p, Mapping) and isinstance(p.get("key"), str):
            level = p.get("level")
            out.append(ActionItem(key=p["key"], title=str(p.get("title") or p["key"]),
                                  page_id=p.get("page_id"), covers=p.get("covers") or None,
                                  level=level if isinstance(level, str) and level else None))
    return tuple(out)


def _made_items(row: ActionRow, items: tuple[ActionItem, ...]) -> tuple[ActionItem, ...]:
    """The list of an executed row: the pages it made, found by the draft item's `key` (an item that
    made no page - a node the path already showed - is not listed); a merge lists the one page it
    made, with its folder. Unchanged for a row that made nothing."""
    made = made_of(row)
    if not made:
        return items
    if row.kind == "page_merge":
        m = made[0]
        title = row.content.get("title")
        return (ActionItem(key=m["page_id"], title=title if isinstance(title, str) and title else row.summary,
                           page_id=m["page_id"], covers=f"在「{m['folder']}」文件夹里" if m["folder"] else None),)
    by_key = {m["key"]: m for m in made if m["key"] is not None}
    if not by_key:
        return items
    return tuple(i.model_copy(update={"page_id": by_key[i.key]["page_id"], "n": by_key[i.key]["n"]})
                 for i in items if i.key in by_key)


def card_of(row: ActionRow, items: Sequence[ActionItem] | None = None, *,
            language: str | None = None) -> ActionCard:
    res = row.result or {}
    return ActionCard(
        action_id=row.action_id, content_hash=row.content_hash, kind=row.kind, title=action_summary(row, language=language),
        goal_title=(str(row.content.get("title") or "").strip() or None)
        if row.kind == "goal_new" else None,
        # a split shows the points it made (a model may have chosen them after 确认)
        items=_made_items(row, items_of({"pages": res["parts"]}) if res.get("parts") else
                          tuple(items) if items is not None else items_of(row.content)),
        status=row.status,
        confirm=bool(row.content.get("confirm")), can_undo=can_undo(row),
        detail=(action_detail(row, language=language) or str(res.get("kept") or ""))[:300], replaces=str(row.content.get("replaces") or ""),
        result={k: res[k] for k in GOAL_RESULT if k in res},
        page_id=row.page_id, section_id=section_of(row))


def approve(ledger: ActionLedger, user_id: str, action_id: str) -> ActionRow:
    """`ledger.approve` as a card click runs it: off the tool's DBOS step (`durable.outside_dbos`).
    DBOS starts no workflow inside a step, so an executor that starts work on approve (a split's
    page writes, a source import) failed there and only noted `write_error`."""
    return durable.outside_dbos(lambda: ledger.approve(user_id, action_id))


def _step_key(ctx: ToolContext) -> str:
    try:
        return f"assistant:{durable.step_key()}"
    except RuntimeError:               # not in a durable step (inline turn, tests)
        return f"assistant:{ctx.session_id}:{uuid.uuid4().hex[:12]}"


# ---- the tool ----

class _ActionTool:
    """One action tool: `build(args, snap, ctx) -> Plan` validates against the snapshot (raises
    `Refused`), the base proposes / records the row and returns the card. `mode`: "draft" (ask +
    confirm), "auto" (suggestion: recorded + executed), "settings" (executed at once)."""

    def __init__(self, deps: ActionDeps, name: str, description: str, args: type[BaseModel],
                 build: Callable[[Any, Snapshot, ToolContext, ActionDeps], Plan], *,
                 mode: Literal["draft", "auto", "settings"] = "draft"):
        self._deps, self._args, self._build, self._mode = deps, args, build, mode
        self.spec = spec(name, description, args, "propose", "action", acts=True,
                         tier="draft" if mode == "draft" else "direct")

    def run(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        return run_guarded(self._args, args, lambda a: self._run(a, ctx))

    @property
    def args_model(self) -> type[BaseModel]:
        return self._args

    def dry_run(self, args: dict[str, Any], ctx: ToolContext) -> str | None:
        """Why `args` would be refused now (None: they would build), writing nothing: the schema
        and the build against the current snapshot (assistant.pending's `offer` / `confirm`)."""
        try:
            a = parse_args(self._args, args)
        except ValidationError as e:
            return f"参数不合法：{validation_errors(e, self._args)}"
        try:
            self._build(a, self._deps.repo.load(ctx.user_id), ctx, self._deps)
        except (Refused, NotNamed) as e:
            return str(e)
        return None

    def planned(self, args: dict[str, Any], ctx: ToolContext) -> str:
        """What `args` would do, as the card would say it (`offer`'s title); call after `dry_run`."""
        return self._build(parse_args(self._args, args), self._deps.repo.load(ctx.user_id), ctx, self._deps).title

    def _run(self, a: BaseModel, ctx: ToolContext) -> ToolResult:
        d = self._deps
        key = _step_key(ctx)
        found = d.ledger.get_by_key(key)
        if found is not None and found.user_id == ctx.user_id:
            # a replay of a step that already wrote its row (the learner may have edited, confirmed
            # or even undone it since): that row as it is now, never a second one or an error
            return self._result(self._settled(ctx, found), None)
        try:
            plan = self._build(a, d.repo.load(ctx.user_id), ctx, d)
            return self._apply(ctx, plan, key)
        except Refused as e:
            result = fail(str(e))
            return result.model_copy(update={"data": {"error_code": e.code}}) if e.code else result

    def _apply(self, ctx: ToolContext, plan: Plan, key: str) -> ToolResult:
        spent = None if ctx.spent_usd is None else ctx.spent_usd()
        result = None if spent is None else {TURN_COST: spent}
        if self._mode == "auto":
            row = self._record(ctx, plan, key, result)
        else:
            row = self._propose(ctx, plan, key, result)
            if self._mode == "settings":
                row = self._execute_settings(ctx, row)
        return self._result(row, plan)

    def _settled(self, ctx: ToolContext, row: ActionRow) -> ActionRow:
        """A found row driven to its end the way a first run would (auto / settings kinds)."""
        if self._mode == "settings":
            return self._execute_settings(ctx, row)
        if self._mode == "auto" and row.status == "approved":
            try:
                return approve(self._deps.ledger, ctx.user_id, row.action_id)
            except NotDecidable as e:
                return replace(row, status="failed", detail=str(e))
        return row

    @staticmethod
    def _result(row: ActionRow, plan: Plan | None) -> ToolResult:
        if row.status == "failed":
            return fail(row.detail or "没改成")
        # a fresh draft shows the plan's items; a row the learner edited (its content differs from
        # the plan's, `confirm` aside) shows his page list
        edited = plan is None or {k: v for k, v in row.content.items()
                                  if k != "confirm"} != plan.content
        items = plan.items if plan is not None and (not edited or not row.content.get("pages")) \
            else None
        card = card_of(row, items)
        # a replayed step (no plan) rebuilds a blocks draft's note from the stored row, so the
        # model gets the same brief (and the turn the same lead) as the first run did
        from .card_tools import _lead, _replay_note

        told = plan.note if plan is not None else _replay_note(row)
        note = "\n" + told if told else ""
        return ToolResult(content=_ActionTool._say(row, card) + note, action=card,
                          lead=_lead(row))

    def _propose(self, ctx: ToolContext, plan: Plan, key: str,
                 result: dict | None = None) -> ActionRow:
        d = self._deps
        scope = SCOPES[plan.kind][0]
        content = dict(plan.content)
        kw: dict[str, Any] = {}
        if self._mode == "draft":
            content["confirm"] = True
            kw["level"] = "ask"
        else:             # settings: the `preference` level is fixed auto_undo (BotSettings)
            kw.update(level="auto_undo", approved_now=True)
        kw.update(kind=plan.kind, scope=scope, source=SOURCE, summary=plan.title, why=plan.why,
                  content=content, key=key, page_id=plan.page_id, page_version=plan.page_version,
                  result=result)
        try:
            if plan.kind == "page_revise":
                row, created = d.ledger.propose_unless(
                    ctx.user_id,
                    lambda conn: bot_store.open_page_revise(conn, ctx.user_id, plan.page_id),
                    **kw)
                if not created:
                    raise Refused("这一页已经有一份草稿，请先确认或取消")
                return row
            if plan.replaces is not None:     # one transaction: the new draft in, the old one out
                return d.ledger.propose_replacing(ctx.user_id, plan.replaces, detail=REPLACED,
                                                  **kw)
            return d.ledger.propose(ctx.user_id, **kw)
        except (NotDecidable, LookupError) as e:
            raise Refused(str(e)) from e
        except EffectConflict:
            # a replay after the learner edited the draft (new content hash): the row as it is now
            row = d.ledger.get_by_key(key)
            if row is None or row.user_id != ctx.user_id:
                raise
            return row

    def _execute_settings(self, ctx: ToolContext, row: ActionRow) -> ActionRow:
        if row.status == "approved":
            try:
                return approve(self._deps.ledger, ctx.user_id, row.action_id)
            except NotDecidable as e:
                return replace(row, status="failed", detail=str(e))
        return row

    def _record(self, ctx: ToolContext, plan: Plan, key: str,
                result: dict | None = None) -> ActionRow:
        """A suggestion-scope row: recorded approved and executed at once. A replay finds the row
        (never re-records: that would reset its outcome) and only approves it again (idempotent)."""
        d = self._deps
        row = d.ledger.get_by_key(key)
        if row is None:
            d.ledger.record(ctx.user_id, kind=plan.kind, scope=SCOPES[plan.kind][0], source=SOURCE,
                            summary=plan.title, why=plan.why, content=plan.content, key=key,
                            status="approved", page_id=plan.page_id, result=result)
            row = d.ledger.get_by_key(key)
        assert row is not None and row.user_id == ctx.user_id
        try:
            return approve(d.ledger, ctx.user_id, row.action_id)
        except NotDecidable as e:
            return replace(row, status="failed", detail=str(e))

    @staticmethod
    def _say(row: ActionRow, card: ActionCard) -> str:
        if row.status == "proposed" and row.kind == "page_practice":
            what = _PRACTICE.get(str(row.content.get("kind")), "练习")
            return (f"已写好{what}草稿：{card.title}。它已经显示在这一页里，标成"
                    "草稿，用户可以直接在页面里试；点「确认替换」才加进页面，点「取消」就不加，"
                    f"确认前笔记不会变。不要说已经加好了。（action_id={row.action_id}）")
        if row.status == "proposed":
            what = "已生成草稿" if card.confirm else "已提出，等用户批准"
            told = SPLIT_FRESH + "。" if row.kind == "page_split" else ""
            return (f"{what}：{card.title}。等用户在卡片上确认，确认前什么都没改。"
                    f"不要说已经改好了。{told}（action_id={row.action_id}）")
        if row.status == "executed":
            note = (row.result or {}).get("note")
            if note:                     # done, with a part that did not happen (its reason)
                return f"已执行：{card.title}。但{note}，要照实告诉用户。（action_id={row.action_id}）"
            if row.kind == "card_new":
                return (f"已执行：{card.title}。卡只在复习里出现，页面正文没有变，不要说加进了页面。用户可以在卡片上撤销。"
                        f"（action_id={row.action_id}）")
            if not card.can_undo:
                return f"已执行：{card.title}。（action_id={row.action_id}）"
            return f"已执行：{card.title}。用户可以在卡片上撤销。（action_id={row.action_id}）"
        return f"{card.title}：状态 {row.status}。"


# ============================== argument models ==============================

class _A(BaseModel):
    model_config = ConfigDict(extra="forbid")


_PRACTICE = {"question": "练习题", "card": "记忆卡", "interactive": "交互"}


# a default use, told in the blocks reply so the learner can change it
USE_DEFAULT_LINE = {
    "reference": "这本书我先当参考，你想按它的顺序学可以说",
    "follow": "我先按这本书的顺序排了，你只想把它当参考可以说"}
# the blocks (and 读懂这篇's units) are planned from the materials' sections in this turn: with
# no reader nothing is proposed (no fallback to the old route)
MATERIALS_UNREADABLE = "没能读到，重试"
WORDS_NOT_QUOTED = "words 里每一句都要一字不改地抄他在这次对话里自己写的话"


# remember_*: his quote is a piece of THIS message (the grounding rule of `asked`)
FORGET_SHOWN = 8                   # hits a forget card's reply lists
NOT_QUOTED_NOW = "quote 要一字不改地抄他这一条消息里的话（至少 4 个字，或者就是他整条消息）"
