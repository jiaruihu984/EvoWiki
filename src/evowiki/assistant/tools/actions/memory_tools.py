from typing import Annotated, Any

from pydantic import BaseModel, ConfigDict, Field

from evowiki.agent.tool_helpers import fail, run_guarded, spec
from evowiki.agent.tools import ToolContext, ToolResult
from evowiki.assistant.tools.grounding import current_words, quoted_now
from evowiki.memory.files_store import auto_lines, named_lines
from evowiki.memory.forget_fact import (
    KIND,
    episode_key,
    fact_hits,
    seen,
    valid_words,
    waiting_cards,
)
from evowiki.memory.markdown import strip_entry_provenance
from evowiki.wikiapp.guidelines import NOT_QUOTED, quoted_in, stated_evidence
from evowiki.wikiapp.repo import Snapshot
from evowiki.wikiapp.signals import record_complaint

from .common import (
    _A,
    FORGET_SHOWN,
    NOT_QUOTED_NOW,
    ActionDeps,
    Plan,
    Refused,
    _clip_title,
)


class ReportProblemArgs(_A):
    quote: str = Field(min_length=1, max_length=400, description=(
        "他抱怨的原话，从他这次对话里写的话里一字不改地照抄一段"))
    problem: str = Field(min_length=1, max_length=300, description=(
        "一句话写清系统哪里做得不对，例如「他说过不会以后，摸底又问了同一个点」"))


REPORTED = "已记下这个问题"


class ForgetMemoryArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    keywords: list[Annotated[str, Field(min_length=1, max_length=40)]] = Field(
        min_length=1, max_length=5, description="能认出这件事的词，每个至少 2 个字，如 [\"年糕\"]")
    quote: str = Field(min_length=1, max_length=200, description="抄他这次对话里要求忘掉的原话")


class ReportProblemTool:
    """`report_problem(quote, problem)`: the learner's complaint about what the system does goes to
    the harness RSI's feedback (a `user_complaint` signal, `wikiapp.signals.record_complaint`), so
    the next harness round's improver sees it. The chat shows one quiet row 「已记下这个问题」."""

    def __init__(self, deps: ActionDeps):
        self._d = deps
        self.spec = spec(
            "report_problem", "他在抱怨系统本身的做法时一定要调用（「都说了不会，为什么还老问」「怎么又问这个」「说过的又忘了」"
            "「老是这样」）：不调用就没有记下，回答不能说记下了。先调用，再回应他。只是对这一题、这一段内容有疑问不算。", ReportProblemArgs, "propose", "action", acts=True, tier="direct")

    def run(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        return run_guarded(ReportProblemArgs, args, lambda a: self._run(a, ctx))

    def _run(self, a: ReportProblemArgs, ctx: ToolContext) -> ToolResult:
        if not quoted_in(a.quote, ctx.user_words):
            return fail(NOT_QUOTED)
        mid = (ctx.message_id if quoted_in(a.quote, current_words(ctx)) else
               next((mid for mid, text in ctx.past_messages if quoted_in(a.quote, (text,))), None))
        if ctx.session_id is None or mid is None:
            return fail('找不到这条反馈的来源消息，没有记录')
        d = self._d
        record_complaint(d.repo, ctx.user_id, problem=a.problem, quote=a.quote,
                         page_id=ctx.page_id, session_id=ctx.session_id, message_id=mid,
                         now=d.clock())
        if d.feedback_notify is not None:
            d.feedback_notify(ctx.user_id)
        return ToolResult(content=f"{REPORTED}。")


def _forget_memory(a: "ForgetMemoryArgs", snap: Snapshot, ctx: ToolContext, d: ActionDeps) -> Plan:
    if not quoted_now(a.quote, ctx):
        raise Refused(NOT_QUOTED_NOW)
    if d.memory_store is None:
        raise Refused("现在读不到记忆")
    words = tuple(dict.fromkeys(w.strip() for w in a.keywords))
    if not valid_words(words):
        raise Refused("请提供至少 2 个字的具体关键词")
    # the message asking names the words too; it is no memory to report. What he said earlier in this
    # conversation is: 「我家猫叫年糕」 three turns ago is forgotten like any other
    asking = episode_key(ctx.session_id, ctx.message_id or "")
    hits = [h for h in fact_hits(d.memory_store, ctx.user_id, words) if h.key != asking]
    cards = waiting_cards(d.ledger, ctx.user_id, words)
    files = d.memory_files
    contents = [f.content for f in (files.list_files(ctx.user_id) if files is not None else ())]
    lines = [t for c in contents for t in named_lines(c, words)[0]]
    auto = [t for c in contents for t in auto_lines(c, words)]
    if not hits and not cards and not lines and not auto:
        raise Refused(f"以前的记忆和等确认的卡片里都没有「{'、'.join(words)}」")
    shown = "\n".join(f"- {h.text}" for h in hits[:FORGET_SHOWN])
    shown_cards = "\n".join(f"- 等确认的卡片：{c.summary}" for c in cards)
    more = f"\n另外 {len(hits) - FORGET_SHOWN} 处" if len(hits) > FORGET_SHOWN else ""
    shown_lines = "".join(f"\n- 记忆文件里你写的：{strip_entry_provenance(t).strip()}" for t in lines)
    shown_lines += "".join(f"\n- 记忆文件里自动整理的：{strip_entry_provenance(t).strip()}" for t in auto)
    return Plan(kind=KIND, title=_clip_title(f"遗忘「{'、'.join(words)}」：{len(hits) + len(lines) + len(auto)} 处记忆，{len(cards)} 张卡片"),
                why=stated_evidence(a.quote), content={"words": list(words), "quote": a.quote, "seen": seen(hits, cards, lines, asking)},
                note=(f"确认后这些不再被想起，也不再整理进记忆，对话摘要里提到它的句子也不再带给你，可以撤销；"
                      f"对话原文还留在历史对话里，页面正文不受影响。"
                      f"把下面命中的内容告诉他：\n{shown}\n{shown_cards}{more}{shown_lines}"))


FORGET_UNDONE = "这些内容又能被想起了。忘掉生效那段时间它们被遮住，那时说的「没找到」是因为这个，不是没查全，提到就这样说。"
