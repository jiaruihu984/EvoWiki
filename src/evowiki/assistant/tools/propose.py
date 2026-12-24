"""propose_page_edit: draft a page change the USER applies (point 3: anything that changes
things only proposes). Validates against the page and returns a `ProposalDraft`; writes nothing.
Accepting goes through the minimal patch (F1 / the proposals route).

Product constraint 3 by construction, not by asking the model to copy: `paragraph_numbers` says which natural
paragraphs of the section the draft is about, and the rest of the section comes from the page, not from
the model (the rule 「其他段一字不改地带上」 failed 1 of 2 in run 110500597858: the last paragraph lost a
sentence, and the answer said it had not moved). A model that hands the whole section back anyway has it
checked against the page. Formulas, links, pictures and blocks may go only when named in `removed`, what he
said to delete; so may the sentences of a section he edited by hand. A refusal names what was lost; the
turn stops the attempts at a cap (loop.CappedTool), and nothing reaches him but a draft that passed.

The field is named for the numbers it takes, and its schema starts them at 1: called `paragraphs`, it was
filled with the new paragraphs' text, then counted from 0 (16 of 38 calls of eval run 12231157a734)."""

import re
from collections.abc import Sequence
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from evowiki.agent.read_page import PINNED, page_ref, paragraph_spans, section_ref
from evowiki.agent.text_visuals import has_character_diagram
from evowiki.agent.tool_helpers import (
    fail,
    run_guarded,
    spec,
)
from evowiki.agent.tools import ProposalDraft, ToolContext, ToolResult
from evowiki.goals.contracts import SectionRole, split_cell
from evowiki.goals.guardrails import section_of
from evowiki.goals.page_reader import PageStore
from evowiki.goals.text import ANSWER_MAX, CUE_ANSWER, CUE_ASK, CUE_MAX

DESCRIPTION = ("改用户的一页 Wiki：改某一节（整节或其中几段）、在一节末尾补几句、或加一节新的。"
               "他要改、要补、要重讲这一节，或说「把这个加进页面」时用。出一张提议卡片，他确认后才改。"
               "不用它：配图用 illustrate_section，加练习用 add_practice，按他给的资料改整页用 revise_page，写一页新的用 write_page。")

OK = "已生成修改提议，等用户在卡片上确认（「改写」或「添加」）或拒绝（「暂不改写」或「暂不添加」）。在用户确认前页面不会变。"
_SENTENCE = re.compile(r"[^。！？!?\n]+[。！？!?]?")
DROPPED_SHOWN = 8
# inline math as Pandoc reads it: no space inside either $, and a closing $ is not followed by a
# digit, so two prices on a line ($10 和 $20) are no formula
_INLINE = r"\$(?=\S)[^$\n]*?(?<=\S)\$(?!\d)"
_FORMULA = re.compile(rf"\$\$.*?\$\$|{_INLINE}", re.DOTALL)
# what a sentence check cannot see: formulas, links, pictures, a block's or a component's place
_MARK = re.compile(r"\$\$.*?\$\$|" + _INLINE + r"|!?\[[^\]\n]*\]\([^)\n]*\)|\[\[[^\]\n]*\]\]|\{\{[^}\n]*\}\}", re.DOTALL)
LONG_PARAGRAPH = 12    # chars: a shorter paragraph may stand in other words by chance


def without_heading(text: str, heading: str) -> str:
    """`text` without a first line repeating `heading`: read_page prints a section as `## heading` and
    its body, and a model handing it back would leave the title in the body as well."""
    first, _, rest = text.lstrip().partition("\n")
    return rest.lstrip("\n") if first.lstrip("#").strip() == heading.strip() and first.startswith("#") else text


def _paragraphs(text: str) -> int:
    return sum(1 for p in re.split(r"\n\s*\n", text) if p.strip())


def _compact(text: str) -> str:
    return re.sub(r"\s+", "", text)


# he asked for the section anew: a pinned section's sentences need not stay
_REWRITE = re.compile(r"重写|重讲|重新(?:讲|写)|改写|换个?(?:讲法|说法|方式)|\b(?:rewrite|rephrase)\b", re.IGNORECASE)
_SHORTER = re.compile(r"改短|缩短|写短|短一点|精简|简短|\b(?:shorten|shorter|concise|condense|abridge)\b", re.IGNORECASE)


def formulas_gone(old: str, new: str) -> list[str]:
    """The formulas of `old` that `new` does not hold character for character (whitespace aside)."""
    kept = _compact(new)
    return list(dict.fromkeys(f for f in _FORMULA.findall(old) if _compact(f) not in kept))


def scoped_body(old: str, paragraphs: list[int], text: str) -> tuple[str, list[str]]:
    """The section after a draft of `paragraphs` (from 1), and the paragraphs it would lose. `text` holds
    those paragraphs, and the rest of the section comes from `old` byte for byte; a `text` carrying the
    other paragraphs is taken as the whole section and has to carry all of them."""
    spans = paragraph_spans(old)
    chosen = set(paragraphs)
    low, high = min(chosen) - 1, max(chosen) - 1
    body = [old[a:b] for a, b in spans]
    held = _compact(text)
    between = [p for i, p in enumerate(body) if low < i < high and i + 1 not in chosen]
    outside = [p for i, p in enumerate(body) if i < low or i > high]
    whole = any(len(_compact(p)) >= LONG_PARAGRAPH and _compact(p) in held for p in outside)
    lost = [p for p in (*between, *(outside if whole else ())) if _compact(p) not in held]
    if whole or lost:
        return text, lost
    head, tail = old[:spans[low][0]], old[spans[high][1]:]
    if text.strip():
        return head + text.strip() + tail, []
    return (head.rstrip() + ("\n\n" + tail.lstrip() if head.strip() and tail.strip() else tail.lstrip()
                             if not head.strip() else "")), []


def _unmarked(mark: str) -> str:
    return _compact(mark).strip("$")


def marks_gone(old: str, new: str, removed: list[str]) -> list[str]:
    """The formulas, links, pictures and blocks of `old` that `new` lost and `removed` does not name.
    A formula's body counts without its $ marks: $P(k)$ written P(k) is the same formula."""
    kept, named = _compact(new), [_unmarked(r) for r in removed]
    return list(dict.fromkeys(m for m in _MARK.findall(old)
                              if _unmarked(m) not in kept and _unmarked(m) not in named))


def sentences_gone(old: str, new: str, removed: list[str]) -> list[str]:
    kept, named = _compact(new), [_compact(r) for r in removed]
    return [s.strip() for s in _SENTENCE.findall(_MARK.sub("", old))
            if len(_compact(s)) > 1 and _compact(s) not in kept and _compact(s) not in named]


def change_evidence(old: str, new: str) -> str:
    """What the draft does to the section as it stands, counted by code: the answer reports this,
    not its impression. A sentence of the old text missing from the new one may be his own: every
    word on the page counts as his content until he says otherwise."""
    kept = _compact(new)
    formulas = formulas_gone(old, new)
    lost = f"这些公式草稿里没有原样留下：{'、'.join(formulas[:DROPPED_SHOWN])}。回答不能说公式没动。" if formulas else ""
    gone = [s.strip() for s in _SENTENCE.findall(_FORMULA.sub("", old))
            if len(_compact(s)) > 1 and _compact(s) not in kept]
    was, now = len(_compact(old)), len(_compact(new))
    head = (f"这一节原有 {_paragraphs(old)} 个自然段，草稿 {_paragraphs(new)} 个。字数 {was} → {now}，"
            f"回答里的长短照这个数字说。{lost}")
    if not gone:
        return head + "原文的句子都还在。"
    listed = "；".join(f"「{s[:40]}」" for s in gone[:DROPPED_SHOWN])
    more = f"等 {len(gone)} 句" if len(gone) > DROPPED_SHOWN else ""
    return (f"{head}原文里这些句子草稿里没有了：{listed}{more}。回答照这个说删了什么；"
            "页面上的话都算他的内容，别猜它是临时的或多余的。他没要删的，重新提议带上。")


class Args(BaseModel):
    model_config = ConfigDict(extra="forbid")

    kind: Literal["add_section", "rewrite_section", "append_to_section"] = Field(
        description="rewrite_section=改已有的一节（整节或其中几段），append_to_section=在一节最后补几句，原文一字不动，add_section=加一节新的")
    page_id: str | None = Field(default=None, min_length=1, max_length=200,
                                description="改哪一页（标题），省略=他现在打开的页")
    section_id: str | None = Field(
        default=None, min_length=1, max_length=200,
        description="哪一节（小节标题或段 id）。rewrite_section、append_to_section：要改的那一节，必填；add_section：新的一节插在它后面，他说了加在哪一节后面就照他说的，不自己换位置，省略=加在页末")
    heading: str = Field(default="", max_length=120,
                         description="小节标题。add_section 必填；rewrite_section 省略=标题不变")
    text: str = Field(max_length=4000, description="改后的正文。只改几段就只写这几段，别的段不用写，系统原样保留；整节重写就写整节。"
                                                  "append_to_section：只写新补的话，不抄原文；他给了原话（「补一句：…」冒号后面的）就只写那句，一字不改，前面不加引子，后面不接别的话。"
                                                  "他要删掉这几段就写空字符串")
    paragraph_numbers: list[Annotated[int, Field(ge=1)]] | None = Field(
        default=None, max_length=50,
        description="rewrite_section 只改其中几段时写：text 换掉第几段，第一段是 1（段与段之间空一行），如 [1]。"
                    "整节重写写 []；add_section 不写")
    removed: list[str] = Field(
        default_factory=list, max_length=60,
        description="他明说要删或要改掉的公式、链接、图，原样抄；他亲手改过的节整节重写时，他明说要删的句子也写这里。没有就省略")
    why: str = Field(min_length=1, max_length=300, description="一句话说为什么这样改，显示在卡片上")
    cue: str = Field(default="", max_length=CUE_MAX, description=(
        f"这一节复习卡的正面：{CUE_ASK}。add_section 必填；rewrite_section 省略=原来的卡不变，改了卡上问到的内容才写"))
    answer: str = Field(default="", max_length=200, description=f"复习卡的背面，写了 cue 就要写：{CUE_ANSWER}，和 text 一致")
    cells: list[str] | None = Field(
        default=None, max_length=12,
        description="add_section：这一节讲到的格子，格式 概念.层面，如 zscore.procedure，只能用本页概念，说不准就省略；"
                    "rewrite_section 省略=不变")


PARA_SHOWN = 24            # characters of each paragraph a refusal lists


def numbered(body: str) -> str:
    """The section's paragraphs with their numbers, each by its first words."""
    return "；".join(f"{i}「{' '.join(body[a:b].split())[:PARA_SHOWN]}…」"
                    for i, (a, b) in enumerate(paragraph_spans(body), 1))


def scope_of(old: str, text: str, words: Sequence[str]) -> list[int] | None:
    """The paragraphs a draft that named none is about: [] the whole section (it has one paragraph,
    the draft carries paragraphs of it, or he asked for it anew), None when that cannot be told."""
    spans = paragraph_spans(old)
    held = _compact(text)
    if (len(spans) <= 1 or any(_REWRITE.search(w) for w in words)
            or any(len(p) >= LONG_PARAGRAPH and p in held for p in (_compact(old[a:b]) for a, b in spans))):
        return []
    return None


class ProposePageEditTool:
    def __init__(self, pages: PageStore):
        self._pages = pages
        self.spec = spec("propose_page_edit", DESCRIPTION, Args, "propose")

    def run(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        return run_guarded(Args, args, lambda a: self._run(a, ctx))

    @staticmethod
    def _filled(a: Args, page: Any) -> Args | ToolResult:
        """What the page already says, filled in for a rewrite that left it out; what a new section
        cannot do without is asked for."""
        if a.kind == "add_section":
            if missing := [n for n, v in (("heading（小节标题）", a.heading), ("cue（复习卡正面）", a.cue),
                                          ("answer（复习卡背面）", a.answer)) if not v.strip()]:
                return fail(f"加一节新的还要写 {'、'.join(missing)}")
        else:
            sec, old = section_of(page.outline, a.section_id), page.texts.get(a.section_id)
            fill: dict[str, Any] = {}
            if not a.heading.strip():
                fill["heading"] = sec.heading
            if a.cells is None:
                fill["cells"] = list(sec.cells)
            if bool(a.cue.strip()) != bool(a.answer.strip()):
                return fail("cue 和 answer 是同一张复习卡的两面，要么都写，要么都省略（省略=原来的卡不变）")
            if not a.cue.strip() and old is not None:
                fill.update(cue=old.cue[:CUE_MAX], answer=old.answer[:ANSWER_MAX])
            a = a.model_copy(update=fill)
        return a.model_copy(update={"text": without_heading(a.text, a.heading)})

    @staticmethod
    def _appended(a: Args, old: Any) -> Args | ToolResult:
        """What he wants added, as the rewrite it is: the section as it stands, the new words after it."""
        if old is None:
            return fail("这一节还没有正文，补不了；用 rewrite_section")
        if a.paragraph_numbers:
            return fail("append_to_section 总是补在这一节最后，不写 paragraph_numbers；要改中间的段用 rewrite_section")
        held = _compact(a.text)
        if any(len(p) >= LONG_PARAGRAPH and p in held for p in (_compact(old.body[x:y]) for x, y in paragraph_spans(old.body))):
            return fail("text 里抄了原文。append_to_section 只写新补的话，原文系统会原样保留")
        if not a.text.strip():
            return fail("text 不能是空的")
        return a.model_copy(update={"kind": "rewrite_section", "paragraph_numbers": [],
                                    "text": f"{old.body.rstrip()}\n\n{a.text.strip()}"})

    def _run(self, a: Args, ctx: ToolContext) -> ToolResult:
        if a.page_id is None and ctx.page_id is None:
            return fail("他现在没有打开的页面，要用 page_id 说明改哪一页（写标题就行）；不知道就先用 search_wiki 查")
        pid = page_ref(self._pages, ctx.user_id, a.page_id) if a.page_id else ctx.page_id
        assert pid is not None
        wp = self._pages.get(ctx.user_id, pid)
        if wp is None:
            return fail(f"页面 {pid} 还没写好，现在改不了")
        if a.kind != "add_section" and a.section_id is None:
            return fail("要用 section_id 说明改哪一节，这一页有：" + "、".join(s.heading for s in wp.page.outline.sections))
        if a.section_id is not None:
            a = a.model_copy(update={"section_id": section_ref(wp.page, a.section_id)})
        a = self._filled(a, wp.page)
        if not isinstance(a, ToolResult) and a.kind == "append_to_section":
            a = self._appended(a, wp.page.texts.get(a.section_id))
        if isinstance(a, ToolResult):
            return a
        concepts = set(wp.page.outline.concepts)
        for c in a.cells or ():
            try:
                concept, _ = split_cell(c)
            except ValueError:
                return fail(f"格子 id 不合法：{c}")
            if concept not in concepts:
                return fail(f"格子 {c} 的概念不在《{wp.display_title}》上；要改的是别的页，给那一页的 page_id")
        old = wp.page.texts.get(a.section_id) if a.kind == "rewrite_section" else None
        new = a.text
        if has_character_diagram(new):
            return fail("不要用字符拼示意图。要给这一节配图，请载入 edit-wiki 的 pages，使用 illustrate_section 生成页面修订草稿。")
        if old is not None:
            count = len(paragraph_spans(old.body))
            if a.paragraph_numbers is None:
                scope = scope_of(old.body, a.text, ctx.current_words)
                if scope is None:
                    return fail(f"这一节有 {count} 段，text 是换掉哪几段？用 paragraph_numbers 写编号再提议一次（整节都换写 []）："
                                f"{numbered(old.body)}")
                a = a.model_copy(update={"paragraph_numbers": scope})
            if bad := [i for i in a.paragraph_numbers if not 1 <= i <= count]:
                return fail(f"这一节只有 {count} 个自然段，没有第 {bad[0]} 段：{numbered(old.body)}")
            if a.paragraph_numbers:
                new, lost = scoped_body(old.body, a.paragraph_numbers, a.text)
                if lost:
                    shown = "；".join(f"「{p[:40]}」" for p in lost[:DROPPED_SHOWN])
                    return fail(f"他没让动的段落这份草稿里没有了：{shown}。text 只写第 {a.paragraph_numbers} 段，或者把它们原样带上；"
                                "他要改的确实包括它们，就把编号加进 paragraph_numbers。改好再提议一次。")
            if not new.strip():
                return fail("这份草稿会把这一节删空，这个工具不删节。")
            sec = section_of(wp.page.outline, a.section_id)
            if (new.strip() == old.body.strip() and a.heading == sec.heading and list(a.cells or ()) == list(sec.cells)
                    and a.cue.strip() == old.cue[:CUE_MAX].strip() and a.answer.strip() == old.answer[:ANSWER_MAX].strip()):
                return fail("这份草稿和原文一字不差，什么都没改。要删几段：paragraph_numbers 写要删的那几段，text 写空字符串；"
                            f"要改：text 写改后的那几段。这一节的段落：{numbered(old.body)}")
            # paragraphs named with no text: deleting them is what the call says
            if (a.text.strip() or not a.paragraph_numbers) and (gone := marks_gone(old.body, new, a.removed)):
                return fail(f"这些公式、链接或图草稿里没有原样留下：{'、'.join(gone[:DROPPED_SHOWN])}。放回去再提议一次；"
                            "他明说要删或要改掉的，原样写进 removed。")
            if (wp.page.state(a.section_id).pinned and not a.paragraph_numbers
                    and not any(_REWRITE.search(w) for w in ctx.current_words) and (
                    gone := sentences_gone(old.body, new, a.removed))):
                listed = "；".join(f"「{s[:40]}」" for s in gone[:DROPPED_SHOWN])
                return fail(f"这一节他亲手改过，这些句子草稿里没有了：{listed}。放回去再提议一次；他明说要删的，原样写进 removed。")
        elif not new.strip():
            return fail("text 不能是空的")
        if (old is not None and any(_SHORTER.search(w) for w in ctx.current_words)
                and len(_compact(new)) >= len(_compact(old.body))):
            return fail(f"他要改短，这份草稿没有变短（原来 {len(_compact(old.body))} 字，草稿 "
                        f"{len(_compact(new))} 字）。删掉一些重写，再提议。")
        if a.kind == "rewrite_section" and section_of(wp.page.outline, a.section_id).role is SectionRole.CHECK:
            return fail("这一节是确认题，不能改写；只改讲解的节")     # the card would only say so at 确认
        draft = ProposalDraft(kind=a.kind, page_id=pid, section_id=a.section_id,
                              heading=a.heading, cells=tuple(dict.fromkeys(a.cells or ())),
                              text=new, why=a.why, cue=a.cue.strip(), answer=a.answer.strip())
        evidence = change_evidence(old.body, new) if old is not None else ""
        if old is not None and wp.page.state(a.section_id).pinned:
            evidence = f"这一节{PINNED}。{evidence}"
        return ToolResult(content=f"{OK}\n这份草稿改的是《{wp.display_title}》。{evidence}", proposal=draft)
