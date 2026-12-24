from collections.abc import Mapping, Sequence
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from evowiki.actions.ledger import ActionRow, NotDecidable, can_undo
from evowiki.agent import durable
from evowiki.agent.refs import Named, find, only
from evowiki.agent.tool_helpers import TITLE_CHARS, clip, fail, run_guarded, spec
from evowiki.agent.tools import ActionItem, Source, ToolContext, ToolResult
from evowiki.assistant.tools.grounding import quoted_now
from evowiki.contracts.fence import defuse
from evowiki.conversation.forgotten import prompt_title
from evowiki.goals.blocks import block_of
from evowiki.goals.reading import ReadingPlan
from evowiki.sources.agent_tools import SOURCE_CONTENT_NOTE
from evowiki.store.bot import MEMORY_FORGET_KIND
from evowiki.store.usage import usage_tz

from .common import (
    _A,
    NOT_QUOTED_NOW,
    SOURCE,
    USE_DEFAULT_LINE,
    ActionDeps,
    ImportFailed,
    ImportRequest,
    Refused,
    _clip_title,
    card_of,
)
from .memory_tools import FORGET_UNDONE

# The learner-facing lines of a blocks draft (intake@v27): framing / caveat as the blocks call
# wrote them; mainline / start / question only on the first draft (a chat edit clears them: they
# named the blocks before the edit).
LINES = ("framing", "caveat", "mainline", "start", "question")


def _blocks_content(base: Mapping[str, Any], title: str, blocks: Sequence[Any],
                    lines: Mapping[str, Any]) -> dict[str, Any]:
    """A blocks draft's content (the plugin reads it as it is): the goal fields of `base`, the
    topic `title`, the learner-facing `lines` (framing, caveat, mainline, question: str; start:
    [str]; "" / [] = none), the blocks keyed b1…bN in order (with their `level`, "" = none), and
    `pages` = the card's editable list (one row per block: its name, its covers joined by 、, its
    level). A block row also carries the goal record's part (`diagnose`, `said`, `said_level`;
    never shown on the card)."""
    rows = [{"key": f"b{i}", "name": b.name, "covers": list(b.covers), "summary": b.summary, "definition": b.definition,
             "target": b.target, "existing_id": b.existing_id, "level": b.level,
             "diagnose": b.diagnose, "said": list(b.said), "said_level": b.said_level,
             "atomic": b.atomic, "sections": list(b.sections), "exercises": list(b.exercises)}
            for i, b in enumerate(blocks, 1)]
    told = {k: (list(lines.get(k) or ()) if k == "start" else str(lines.get(k) or ""))
            for k in LINES}
    return {**base, "title": title, **told, "blocks": rows,
            "pages": [{"key": r["key"], "title": r["name"], "covers": "、".join(r["covers"]),
                       "level": r["level"]} for r in rows]}


def _blocks_title(title: str, n: int) -> str:
    return _clip_title(f"将「{title}」分为 {n} 块")


def _blocks_items(content: Mapping[str, Any]) -> tuple[ActionItem, ...]:
    return tuple(ActionItem(key=p["key"], title=p["title"], covers=p["covers"] or None,
                            level=p.get("level") or None)
                 for p in content["pages"])


def _block_lines(blocks: Sequence[Any]) -> str:
    """The blocks as the model reads them in a tool result: 「1. 名字〔基础〕：一句话（包含：…）」."""
    return "\n".join(
        f"{n}. {b.name}" + (f"〔{b.level}〕" if b.level else "")
        + (f"：{b.summary}" if b.summary else "")
        + (f"（包含：{'、'.join(b.covers)}）" if b.covers else "")
        for n, b in enumerate(blocks, 1))


BLOCKS_LISTED = "分块（卡片上已经列出来了，回复里不要再列一遍）："
READING_LISTED = "怎么带他读（卡片上已经列出来了，回复里不要再列一遍）："


def _content_blocks(content: Mapping[str, Any]) -> list[Any]:
    """A blocks row's `blocks` as goals.blocks.Block (a level outside LEVELS is "")."""
    return [block_of(b) for b in content.get("blocks") or ()]


def _is_first_blocks(row: ActionRow) -> bool:
    return (row.kind == "goal_new" and isinstance(row.content.get("blocks"), list)
            and not row.content.get("replaces"))


def _lead_of(content: Mapping[str, Any]) -> str:
    """A first blocks draft's words before its card: the blocks call's framing, then its caveat
    (a paragraph each; written in one call with the blocks and the main line, so they agree)."""
    return "\n\n".join(x for x in (str(content.get(k) or "").strip()
                                   for k in ("framing", "caveat")) if x)


def _lead(row: ActionRow) -> str:
    """What the turn says before a row's card: a first blocks draft's `_lead_of`, else "". From
    the stored row, so a replayed step leads with the same words."""
    return _lead_of(row.content) if _is_first_blocks(row) else ""


def _first_brief(content: Mapping[str, Any]) -> str:
    """What the model words the first reply's tail from (tool result, model-facing only), built
    from the stored row (a replayed step rebuilds the same text): the blocks, the lead the turn
    already said before the card (`_lead_of`), and the lines to word after it (loop: GOAL_RULES)."""
    pages = content.get("pages") or ()
    first = pages[0] if pages and isinstance(pages[0], Mapping) else {}
    lead = _lead_of(content)
    lines = [*_listed(content),
             f"卡片前已经替你对他说了：「{lead}」" if lead else "卡片前没有说话。",
             "卡片后面你接着写，照这几句的意思用你自己的话说：",
             f"- 主线：{content.get('mainline') or '（没写）'}"]
    if first.get("title"):      # the block the card starts with: the same order as the card and the 主线
        lines.append(f"- 从哪里开始：第一块「{first['title']}」" + (f"（{first['covers']}）" if first.get("covers") else ""))
    question = content.get("question") or ""
    lines.append(f"- 问题：{question}" if question else "- 问题：没有要问的")
    lines.append("主线一句、从哪里开始一句、最多一个问题（上面没有就不问）；卡片前说过的不再说；不说卡片在上面还是下面。主线的先后要和从哪里开始一致，都照卡片的顺序。")
    if content.get("use_default") and content.get("use") in USE_DEFAULT_LINE:
        lines.append("他没说资料怎么用，再加一句（意思照这句，用你自己的话）："
                     f"「{USE_DEFAULT_LINE[content['use']]}」；他要换用法时，带上 use 重新调用 new_goal")
    lines += _limits_lines(content)
    return "\n".join(lines)


def _limits_lines(content: Mapping[str, Any]) -> list[str]:
    """His conditions for this goal as the model reads them (model-facing only; never on the
    card): the goal record's `limits`, so the reply can say how they shape the blocks."""
    limits = [str(x) for x in content.get("limits") or () if str(x).strip()]
    return ["他这次的条件（分块时已经考虑了）：" + "；".join(limits)] if limits else []


def _edit_brief(content: Mapping[str, Any]) -> str:
    """What a chat edit's result tells the model (model-facing only), from the stored row: what
    each op changed (`changes`), the ops that could not be done (`refused`), the new blocks."""
    refused = list(content.get("refused") or ())
    return "\n".join([
        "改了什么：", *(f"- {x}" for x in content.get("changes") or ()),
        *(["其中这些没做成，要照实告诉用户：" + "；".join(refused)] if refused else []),
        *_listed(content, "现在的"), *_limits_lines(content)])


def _listed(content: Mapping[str, Any], now: str = "") -> list[str]:
    """The draft as the model reads it in a tool result: the blocks — for 读懂这篇 the
    prerequisites, then the reading units numbered as on the card (`_unit_lines`)."""
    if "reading" not in content:
        return [now + BLOCKS_LISTED, _block_lines(_content_blocks(content))]
    pre = _block_lines(_content_blocks(content)) or "（没有要先补的）"
    return [now + READING_LISTED, "先补：", pre, "按原文读：",
            _unit_lines(_content_reading(content))]


def _replay_note(row: ActionRow) -> str:
    """The note of a blocks draft rebuilt from its row ("" for any other row)."""
    if row.kind != "goal_new" or not isinstance(row.content.get("blocks"), list):
        return ""
    return _first_brief(row.content) if _is_first_blocks(row) else _edit_brief(row.content)


def _blocks_why(content: Mapping[str, Any], n: int) -> str:
    """The why of a blocks row (the card's ? and 参数's row): where the blocks come from, one plain
    sentence built from the row's own data — the learner's material or words."""
    titles = [str(t) for t in content.get("source_titles") or () if str(t).strip()]
    if titles:
        more = f"等 {len(titles)} 份资料" if len(titles) > 1 else ""
        return f"根据你提供的《{titles[0]}》{more}分为 {n} 块"
    said = str(content.get("said") or content.get("goal") or "").strip()
    said = said if len(said) <= 40 else said[:39] + "…"
    return f"根据你的描述「{said}」分为 {n} 块" if said else f"分为 {n} 块"


# ---- 读懂这篇: the reading draft ----

def _content_reading(content: Mapping[str, Any]) -> Any:
    """A reading draft's `reading` as goals.reading.ReadingPlan (Refused when it is malformed:
    never a guessed plan)."""
    try:
        return ReadingPlan.model_validate(content.get("reading"))
    except ValidationError as e:
        raise Refused("这份带读的草稿坏了，请重新排一次") from e


def _unit_lines(plan: Any) -> str:
    """The units as the model reads them: 「3. 标题：一句话」, a skipped one marked 「（不读）」. The
    number is the unit's place (`order`), the one edit_reading's `units` take."""
    return "\n".join(f"{u.order}. {u.title}" + ("（不读）" if u.skipped else "")
                     + (f"：{u.about}" if u.about else "")
                     for u in sorted(plan.units, key=lambda u: u.order))


def _reading_title(content: Mapping[str, Any]) -> str:
    """The card's line: 「需先学习：A、B；随后按原文分 M 段阅读：1 问题和动机 · 2 方法」
    (no prerequisites: 「无需前置学习」; a skipped unit is not counted or listed). Reasons stay in
    the row's `why` (the ? hover)."""
    plan = _content_reading(content)
    names = [b.name for b in _content_blocks(content)]
    pre = f"需先学习：{'、'.join(names)}" if names else "无需前置学习"
    units = [u for u in sorted(plan.units, key=lambda u: u.order) if not u.skipped]
    reads = " · ".join(f"{u.order} {u.title}" for u in units)
    return _clip_title(f"{pre}；随后按原文分 {len(units)} 段阅读：{reads}")


def _reading_why(content: Mapping[str, Any]) -> str:
    """The reading draft's ? (the card's hover and 参数's row): where the plan comes from."""
    plan = _content_reading(content)
    left = "，参考文献等无需阅读的章节未列入" if plan.left_out else ""
    return (f"根据《{plan.title}》内容编排：先学习所需前置知识，再按原文顺序逐段阅读，"
            f"按内容而非页码分段{left}")


class CancelCardArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    action_id: str | None = Field(default=None, max_length=200, description=(
        "取消哪一张：卡片的标题或 id；省略=这次对话里只有一张在等他确认时就是它"))
    quote: str = Field(min_length=1, max_length=200, description="抄他这次对话里说不要、取消的原话")


class CancelCardTool:
    """`cancel_card`: he says in the chat that he does not want a card that waits for him."""

    def __init__(self, deps: ActionDeps):
        self._d = deps
        self.spec = spec("cancel_card", "他说不要、取消一张等他确认的卡片（「那条不用记」「别记猫的事」）时用。",
                         CancelCardArgs, "propose", "action", acts=True)

    def run(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        return run_guarded(CancelCardArgs, args, lambda a: self._run(a, ctx))

    def _run(self, a: CancelCardArgs, ctx: ToolContext) -> ToolResult:
        if not quoted_now(a.quote, ctx):
            return fail(NOT_QUOTED_NOW)
        rows = [r for r in self._d.ledger.list(ctx.user_id, status="proposed") if r.source == SOURCE]
        ref = a.action_id.removeprefix("po_") if a.action_id else None
        if ref is None:
            aid = only([Named(r.action_id, (r.summary,)) for r in rows if session_of(r) == ctx.session_id],
                       "等他确认的卡片", "action_id")
        elif self._d.ledger.get(ctx.user_id, ref) is not None:
            aid = ref
        else:
            aid = find(ref, [Named(r.action_id, (r.summary,)) for r in rows], "等他确认的卡片")
        try:
            row = durable.outside_dbos(lambda: self._d.ledger.reject(ctx.user_id, aid))
        except (NotDecidable, LookupError) as e:
            return fail(str(e))
        return ToolResult(content=f"已取消：{row.summary}。这张卡片不会再等他确认。",
                          action=card_of(row), closes=(f"po_{row.action_id}",))


# ============================== other tools ==============================

class UndoArgs(_A):
    action_id: str = Field(default="last", description=(
        '撤销哪一个：动作的标题或 id；"last"（省略就是它）=这次对话里最近做的那一个'))
    other_sessions: bool = Field(default=False, description=(
        "true：什么都不撤销，只列出别的对话里能撤销的动作和它们所在的对话（他说的是以前那次对话里的改动时"
        "用，再按他点名的那个 action_id 撤销）"))


def session_of(row: Any) -> str | None:
    """The assistant session whose turn wrote `row`: a page-edit proposal's `session_id`, else its
    key (`assistant:<session>:…` inline, `assistant:turn:<session>:<message>:<step>` in a durable
    turn, `_step_key`); None when neither says."""
    sid = row.content.get("session_id") if isinstance(row.content, dict) else None
    if isinstance(sid, str) and sid:
        return sid
    head, _, rest = (getattr(row, "idempotency_key", "") or "").partition(":")
    if head != "assistant":
        return None
    return rest.removeprefix("turn:").partition(":")[0] or None


def undoable(ledger: Any, user_id: str, limit: int = 50) -> list[Any]:
    """The user's rows the assistant may undo, newest decision first."""
    rows = [r for r in ledger.list(user_id, status="executed", limit=limit)
            if r.source == SOURCE and can_undo(r)]
    rows.sort(key=lambda r: r.decided_at or r.created_at, reverse=True)
    return rows


UNDO_LISTED = 10                  # other sessions' rows `other_sessions` lists


def _other_line(row: Any) -> str:
    at = (row.decided_at or row.created_at).astimezone(usage_tz())
    return (f"- {row.action_id}「{prompt_title(row)}」（对话 {session_of(row) or '不明'}，"
            f"{at:%m-%d %H:%M} 执行）")


class UndoTool:
    """`undo`: a bare 「撤销」 ("last") undoes the newest undoable row of THIS session (live S3 run
: session B's 「撤销」 undid session A's split). Another session's row is undone
    only by its id; `other_sessions` lists them with the session they came from."""

    def __init__(self, deps: ActionDeps):
        self._d = deps
        self.spec = spec("undo", "撤销一个已执行的动作（用户说「撤销」「改回去」时用）。"
                         "action_id 见本轮开头的可撤销操作或工具结果，不指定就用 last；"
                         "要撤别的对话里的改动先用 other_sessions=true 查。", UndoArgs, "propose",
                         "action", acts=True)

    def run(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        return run_guarded(UndoArgs, args, lambda a: self._run(a, ctx))

    def _run(self, a: UndoArgs, ctx: ToolContext) -> ToolResult:
        led = self._d.ledger
        if a.other_sessions or a.action_id == "last":
            rows = undoable(led, ctx.user_id)
            mine = [r for r in rows if session_of(r) == ctx.session_id]
            others = [r for r in rows if session_of(r) != ctx.session_id]
            if a.other_sessions:
                if not others:
                    return ToolResult(content="别的对话里没有能撤销的动作。")
                return ToolResult(content="别的对话里能撤销的（他点名要撤哪个，再用它的 action_id）：\n"
                                  + "\n".join(_other_line(r) for r in others[:UNDO_LISTED]))
            if not mine:
                more = "；别的对话里有，用 other_sessions 列出来" if others else ""
                return fail(f"这次对话里没有可以撤销的动作{more}")
            row = mine[0]
        else:
            row = led.get(ctx.user_id, a.action_id)
            if row is None:          # named by its title: this conversation's only, like "last"
                mine = [r for r in undoable(led, ctx.user_id) if session_of(r) == ctx.session_id]
                aid = find(a.action_id, [Named(r.action_id, (r.summary,)) for r in mine], "能撤销的动作")
                row = next(r for r in mine if r.action_id == aid)
        try:
            done = durable.outside_dbos(lambda: led.undo(ctx.user_id, row.action_id))
        except NotDecidable as e:
            return fail(str(e))
        except NotImplementedError:
            return fail("这类动作不能撤销")
        card = card_of(done)
        back = FORGET_UNDONE if done.kind == MEMORY_FORGET_KIND else ""
        return ToolResult(content=f"已撤销：{card.title}。{back}", action=card)


URL_FAILED = "无法打开该网址，请粘贴正文"


class AddSourceArgs(_A):
    url: str | None = Field(default=None, description="网址")
    text: str | None = Field(default=None, max_length=20000, description="一段文字资料（贴进来的正文）")
    title: str | None = Field(default=None, max_length=200, description="资料的标题，他说了才写；省略=程序从内容里取")


class AddSourceTool:
    """`add_source(url | text, title?)`: imports the material for real (`ActionDeps.import_source`,
    use "supplement" of the current page / session); the import runs in the background and its
    end starts the supplement match (wikiapp.source_match_flow). The result gives the material's id for
    `revise_page`."""

    def __init__(self, deps: ActionDeps):
        self._d = deps
        self.spec = spec(
            "add_source", "把一篇文章、网址或一段文字加为资料（会读进来、建目录，之后能按它改页面）。"
            "url 和 text 只给一个。用户在某一页上贴了文字或网址并说「按这个改」「按讲义改」「老师讲的"
            "不一样」时，先 add_source，再用 revise_page（带上这里给的资料 id）按它出草稿。",
            AddSourceArgs, "network", "action", acts=True)

    def run(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        return run_guarded(AddSourceArgs, args, lambda a: self._run(a, ctx))

    def _run(self, a: AddSourceArgs, ctx: ToolContext) -> ToolResult:
        url = (a.url or "").strip() or None
        text = a.text if a.text and a.text.strip() else None
        if (url is None) == (text is None):
            return fail("给网址或者文字，只能给一个")
        if self._d.import_source is None:
            return fail("现在加不了资料")
        req = ImportRequest(url=url, text=text, title=(a.title or "").strip() or None,
                            use="supplement", page_id=ctx.page_id, session_id=ctx.session_id)
        try:
            got = self._d.import_source(ctx.user_id, req)
        except ImportFailed as e:
            return fail(URL_FAILED if e.fetch else f"资料没加成：{e}")
        # the title may come from the fetched page: material data, shown after the note
        title = defuse(clip(" ".join(got.title.split()), TITLE_CHARS).replace("\n", " "))
        named = f"\n{SOURCE_CONTENT_NOTE}\n资料标题：{title}" if title else ""
        if got.status == "failed":
            return fail(f"资料没读成：{got.error or '读不了'}（source_id={got.source_id}）{named}")
        state = "正在读" if got.status == "reading" else "已经读好了"
        source = Source(title=title or "资料", url=url) if url else None
        return ToolResult(content=f"已加入资料，{state}。（source_id={got.source_id}）{named}",
                          sources=(source,) if source is not None else ())
