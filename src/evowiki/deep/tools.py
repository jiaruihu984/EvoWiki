"""The refine agent's tools (point 6): plan_page, read_k, read_page, read_spec,
write_section, place_component, render_check, finish. They share the agent tool contract
(`agent.tools.Tool`: validate, never raise, short results) and read_k / read_page tools.

Interactives come only from the component library: `place_component` puts a registered component
(by id) on a section; its html, height and probes are the library's, never the model's. A configurable
component also takes the model's `config` for this page's topic — validated against the component's
schema (invalid → an error back to the model, nothing placed) and injected into the HTML
(`deep.components.instantiate`). Every placement says `why` it fits. The placed component is an ordinary
`InteractiveDraft` (interactive id = `placement_id`, default the component id) and goes through the
render check (on component + config) and the asset store like any interactive. With an empty library
`place_component` is not offered at all — refine then writes text only (fail closed).

`plan_page` (deep@v28, LLM-call consolidation) comes first: the plan (`PlanAnswers`; `known`
is code's) and, when the page has no outline yet or is being reorganized (`OutlineSetup`), the
outline, checked by code (`goals.outline_context.accept_draft`; what it refuses goes back as a tool
error). Every write tool refuses until a plan is accepted; a re-plan replaces it only while no
section is written.

Every write goes to a `Workspace` in memory — nothing here touches the page, the asset store or the
log; read_page reads the current page as the draft has it (`DraftPageStore`, the same merge the commit
uses). `finish` validates the whole draft (`RefineDraft`) and freezes it; the caller commits it once.
`Workspace.required`: sections that must be written before `finish` accepts (a page written from its
outline: every non-check section). `Workspace.on_change(ws, section_id)` is called after every write that
changes what a section shows (its text, or an interactive / block placed on it) — the page writer streams
sections from it."""

import contextlib
import hashlib
import json
import logging
import re
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass
from functools import partial
from typing import TYPE_CHECKING, Annotated, Any, Literal, Protocol

from pydantic import (
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    ValidationError,
    field_validator,
    model_validator,
)

from evowiki.agent.read_k import ReadKTool
from evowiki.agent.read_page import ReadPageTool
from evowiki.agent.tool_helpers import (
    clip,
    fail,
    run_guarded,
    spec,
    strip_schema_titles,
    validation_errors,
)
from evowiki.agent.tools import Tool, ToolContext, ToolResult
from evowiki.deep.components import ConfigInvalid, cell_problems, instantiate
from evowiki.deep.compose import Piece
from evowiki.deep.contracts import (
    BUILTIN_REVIEW_RULES,
    PLACED,
    BlockChecker,
    Depth,
    ImageDraft,
    InteractiveDraft,
    LibraryComponent,
    PageCard,
    PlanAnswers,
    RefineDraft,
    RefinedSection,
    RefinePlan,
    RenderCheck,
    RenderChecker,
    ReviewFinding,
    block_images,
    image_placeholder,
    section_input,
)
from evowiki.deep.evoui import block_json, quiz_cells
from evowiki.deep.evoui import validate as validate_block
from evowiki.deep.evoui.contracts import BlockDraft, EvoUIBlock, block_placeholder
from evowiki.deep.images import MIME, PROVIDER_NAMES, ImageCandidate, ImageRejected, ImageSearch
from evowiki.deep.visual import Brief, Drawn, VisualFailed, VisualStep, Wanted
from evowiki.goals.contracts import (
    KView,
    OutlineSection,
    PageOutline,
    SectionRole,
    SectionText,
    split_cell,
)
from evowiki.goals.fold import Page, k_snapshot, states_for
from evowiki.goals.guardrails import RETIRED_ROLES, DraftOutline, PageSpec
from evowiki.goals.outline_checks import accept_outline_checks
from evowiki.goals.outline_context import accept_draft
from evowiki.goals.page_reader import InMemoryPageStore, WikiPage
from evowiki.goals.reading_annotations import KeyQuote, annotate
from evowiki.goals.series import SeriesUpdate
from evowiki.goals.text import CUE_ANSWER, CUE_ASK, CUE_MAX
from evowiki.llm.chat import ImagePart
from evowiki.llm.run_context import reject
from evowiki.teach.contracts import TeachingSpec
from evowiki.teach.render import writing_item_text
from evowiki.teach.standard import CHECKLIST

if TYPE_CHECKING:   # the material tools are the assistant's: imported where they are built
    from evowiki.sources.reader import SourceReader

log = logging.getLogger("evowiki.deep.tools")

SPEC_CHUNK = 6000
PLACEHOLDER = "{{{{interactive:{}}}}}"
NO_PLAN = "先调用 plan_page"
# Reference and schema errors include the usable IDs or the field paths needed for a repair.
draft_error = partial(fail, limit=4000)


def placed_id(raw: object) -> object:
    """An id as the page keeps it: `Graph_s2` is `graph-s2`. A legal id stays as it is."""
    if not isinstance(raw, str):
        return raw
    out = re.sub(r"[^a-z0-9-]", "-", raw.strip().lower()).lstrip("-")[:64]
    if len(out) < 2:
        raise ValueError("id 用小写字母、数字和连字符，2–64 个字符")
    return out


PlacedId = Annotated[str, BeforeValidator(placed_id)]
_PLACED = re.compile(r"\{\{(block|interactive|image):([^{}\n]{2,80})\}\}")


def tidy_placeholders(body: str) -> str:
    """The body with the ids of its placeholders as the page keeps them."""
    def tidy(m: re.Match[str]) -> str:
        try:
            return f"{{{{{m[1]}:{placed_id(m[2])}}}}}"
        except ValueError:
            return m[0]
    return _PLACED.sub(tidy, body)


def placeholder(interactive_id: str) -> str:
    return PLACEHOLDER.format(interactive_id)


def check_key(d: InteractiveDraft) -> str:
    """A render check is valid for exactly this html, height and probe list."""
    return d.model_dump_json(include={"html", "height", "probes"})


def page_order(outline_ids: Sequence[str], sections: Mapping[str, RefinedSection]) -> list[str]:
    """The final page order: the outline's ids, plus every new section (an id not on the outline)
    after its `after` (None = page top). New sections sharing an anchor keep their write order, and
    one may hang after another new section written later. An anchor that never resolves puts the
    section at the end (write_section refuses such anchors, so only a stale draft gets here)."""
    order = list(outline_ids)
    on_page = set(order)
    pending = [x for sid, x in sections.items() if sid not in on_page]
    tail: dict[str | None, str] = {}            # anchor -> last section placed after it
    top = 0
    while pending:
        placed = False
        for x in list(pending):
            if x.after is None:
                order.insert(top, x.section_id)
                top += 1
            elif x.after in order:
                anchor = tail.get(x.after, x.after)
                order.insert(order.index(anchor) + 1, x.section_id)
                tail[x.after] = x.section_id
            else:
                continue
            pending.remove(x)
            placed = True
        if not placed:
            order += [x.section_id for x in pending]
            break
    return order


def merge_sections(page: Page, drafted: Mapping[str, RefinedSection],
                   text: Callable[[RefinedSection], SectionText],
                   ) -> tuple[Page, dict[str, Literal["rewritten", "inserted"]]]:
    """`page` with the drafted sections written in, and how each changed (page order). A drafted id
    on the page rewrites that section (its id, `check`, notes and fold state are kept; cells too
    when the draft leaves them empty); a new id is inserted after `after` (`page_order`). Nothing
    is deleted. The one merge both `apply.apply_draft` (the commit) and the writer's read_page (the
    draft as it reads now) use, so the two cannot drift."""
    old_by = {o.id: o for o in page.outline.sections}
    texts = dict(page.texts)
    changed: dict[str, Literal["rewritten", "inserted"]] = {}
    secs = []
    for sid in page_order(list(old_by), drafted):           # the same order the draft was written in
        s, old = drafted.get(sid), old_by.get(sid)
        if s is None:
            secs.append(old)
            continue
        if old is not None:
            secs.append(OutlineSection(**{**old.model_dump(), "heading": s.heading, "role": s.role,
                                          "cells": s.cells or old.cells, "check": old.check}))
            changed[sid] = "rewritten"
        else:
            secs.append(OutlineSection(id=sid, heading=s.heading, role=s.role, cells=s.cells))
            changed[sid] = "inserted"
        texts[sid] = text(s)
    outline = PageOutline(**{**page.outline.model_dump(), "sections": tuple(secs)})
    new_page = Page(outline=outline, states=states_for(outline, page.states), texts=texts,
                    snapshot=page.snapshot, unresolved_conflicts=page.unresolved_conflicts,
                    conflicts=page.conflicts)
    return new_page, {s.id: changed[s.id] for s in outline.sections if s.id in changed}


class Workspace:
    """The draft of one refine, in memory. `scope`: section ids that may be rewritten (empty = every
    non-check section); new sections may be inserted anywhere either way. `page` is None only for
    a page whose outline plan_page has not set yet."""

    def __init__(self, page: Page | None, *, scope: Collection[str] = (), page_cells: Collection[str] = (),
                 components: Mapping[str, LibraryComponent] | None = None,
                 required: Collection[str] = (),
                 on_change: "Callable[[Workspace, str], None] | None" = None,
                 image_search: ImageSearch | None = None,
                 memory_snapshot: str = ""):
        self.page = page
        self.image_search = image_search                     # None = no image tools
        self.memory_snapshot: str = memory_snapshot          # unified MEMORY.md / topic.md snapshot
        self.required = tuple(x for x in required if page is None or not page.state(x).pinned)
        self.on_change = on_change
        self.components: dict[str, LibraryComponent] = dict(components or {})   # the library, by id
        self.scope = tuple(scope)
        self.page_cells = frozenset(page_cells)
        self.sections: dict[str, RefinedSection] = {}
        self.interactives: dict[str, InteractiveDraft] = {}
        self.checks: dict[str, tuple[str, RenderCheck]] = {}   # iid -> (check_key, result)
        self.finished: RefineDraft | None = None
        self.series_update: SeriesUpdate | None = None         # from the last finish that gave one
        self.self_check: tuple[ReviewFinding, ...] = ()        # from the last accepted finish
        self.placements: dict[str, tuple[str, str]] = {}       # interactive id -> (component, why)
        self.blocks: dict[str, BlockDraft] = {}                 # EvoUI blocks the writer composed
        self.block_checks: dict[str, tuple[str, RenderCheck]] = {}   # block id -> (block json, pass)
        self.images: dict[str, ImageDraft] = {}                 # images the writer placed
        self.image_candidates: dict[str, ImageCandidate] = {}   # find_image hits, by candidate id
        self.visual: VisualStep | None = None                   # draw_visual's step; None = no draw_visual
        self.drawn_images: set[str] = set()                     # images that live inside a drawn app
        self.failed_draws: dict[str, int] = {}                  # section id -> pictures that did not work out
        self.failed_why: dict[str, str] = {}                    # section id -> why the last try failed (the next one says so)
        self.queued: dict[str, tuple[str, Wanted]] = {}       # section id -> block id and what to show, drawn at finish
        self.drawn_sections: dict[str, str] = {}
        self.teaching_spec: TeachingSpec | None = None
        self.visual_reminded = False
        self.independent: tuple[str, ...] = ()
        self.pieces: tuple[Piece, ...] = ()                     # the page's text, written before the loop (`deep.compose`)
        self.ready: dict[str, str] = {}                         # section id -> its piece, once the outline is accepted
        self.open_conflicts: dict[str, str] = {}                # section id -> where its text and picture disagree
        self.conflict_refusals = 0                              # finish calls refused over them
        self.plan: RefinePlan | None = None                     # plan_page's, once accepted
        self.planned: Page | None = None    # the page plan_page outlined (None: the input's own)
        # a practice run (`deep.agent.practice`): no plan, no text; one interactive is submitted
        self.practice = False
        self.submitted: str | None = None   # the interactive / block id its finish submitted
        # the pack's H8 EvoUI templates (read_ref adds them to their group's reference)
        self.evoui_extra: tuple[Mapping[str, Any], ...] = ()

    def drop_drawn(self, sid: str) -> None:
        """The section's picture leaves the draft, its placeholder with it; the text stays."""
        self.open_conflicts.pop(sid, None)
        bid = self.drawn_sections.pop(sid, None)
        if bid is None:
            return
        self.blocks.pop(bid, None)
        self.block_checks.pop(bid, None)
        s = self.sections.get(sid)
        if s is not None:
            body = "\n".join(ln for ln in s.body.splitlines() if block_placeholder(bid) not in ln)
            self.sections[sid] = s.model_copy(update={"body": body or s.body})

    def unplanned(self) -> bool:
        """The write tools refuse: no plan accepted yet (a practice run needs none)."""
        return self.plan is None and not self.practice

    def outline_ids(self) -> list[str]:
        return [] if self.page is None else [s.id for s in self.page.outline.sections]

    def outline_section(self, sid: str) -> OutlineSection | None:
        if self.page is None:
            return None
        return next((o for o in self.page.outline.sections if o.id == sid), None)

    def _restriction(self, section: OutlineSection) -> str | None:
        sid = section.id
        if section.role is SectionRole.CHECK:
            return f"确认题段不能写正文或放置内容。段 {sid} 的确认题已由系统单独保存，跳过这一段"
        if self.page.state(sid).pinned:
            return f"段 {sid} 已被用户锁定"
        if self.scope and sid not in self.scope:
            return f"段 {sid} 不在这次改写的范围内"
        if self.practice and sid not in self.page.texts:
            return f"段 {sid} 还没有正文"
        return None

    def writable_ids(self) -> list[str]:
        outline = self.page.outline.sections if self.page is not None else ()
        return list(dict.fromkeys([s.id for s in outline if not self._restriction(s)] + list(self.sections)))

    def placement_problem(self, sid: str, *, allow_new: bool = False) -> str | None:
        """Only write where the writer can supply a body. write_section can also create one."""
        old = self.outline_section(sid)
        if old is not None:
            why = self._restriction(old)
            if why is None:
                return None
        elif sid in self.sections or allow_new:
            return None
        else:
            why = f"没有段 {sid}"
            if not self.practice:
                why += "，要插入新正文段请先用 write_section 写好"
        label = "已写好的正文段" if self.practice else "可用正文段"
        return f"{why}。{label}：{', '.join(self.writable_ids()) or '无'}"

    def section_problem(self, s: RefinedSection) -> str | None:
        old = self.outline_section(s.section_id)
        if old is None and s.after is not None and s.after not in self.outline_ids() \
                and s.after not in self.sections:
            anchors = dict.fromkeys([*self.outline_ids(), *self.sections])
            return f"段 {s.section_id} 的 after={s.after} 不存在。省略 after 可插到页首，可选段：{', '.join(anchors)}"
        if bad := [c for c in s.cells if c not in self.page_cells]:
            return (f"段 {s.section_id} 的这些格子不属于本页概念：{', '.join(bad)}。"
                    f"可用格子：{', '.join(sorted(self.page_cells)) or '无'}")
        return None

    def ordered(self) -> list[RefinedSection]:
        """The written sections in final page order (`page_order`), not in write order."""
        return [self.sections[sid] for sid in page_order(self.outline_ids(), self.sections)
                if sid in self.sections]

    def _seat(self) -> None:
        """On a page whose text was written first, the writer does not write bodies, so what it placed
        without a placeholder goes to the end of its section."""
        in_apps = {im.get("asset") or im.get("id") for b in self.blocks.values() for im in block_images(b.block)}
        for sid, marker in (*((d.section_id, placeholder(i)) for i, d in self.interactives.items()),
                            *((b.section_id, block_placeholder(i)) for i, b in self.blocks.items()),
                            *((m.section_id, image_placeholder(i)) for i, m in self.images.items()
                              if i not in in_apps and i not in self.drawn_images)):
            s = self.sections.get(sid)
            if s is not None and not any(marker in x.body for x in self.sections.values()):
                self.sections[sid] = s.model_copy(update={"body": f"{s.body.rstrip()}\n\n{marker}"})

    def draft(self, page_id: str) -> RefineDraft:
        """Raises ValueError (pydantic's ValidationError included) when the draft is unusable.
        Sections come in final page order."""
        if self.pieces:
            self._seat()
        if self.plan is None:
            raise ValueError(NO_PLAN)
        if not self.sections:
            raise ValueError(f"还没有写任何段。先用 write_section 写正文，可用段：{', '.join(self.writable_ids()) or '无'}")
        in_apps = {im.get("asset") or im.get("id") for b in self.blocks.values() for im in block_images(b.block)}
        return RefineDraft(page_id=page_id, plan=self.plan, sections=tuple(self.ordered()),
                           interactives=tuple(self.interactives.values()),
                           blocks=tuple(self.blocks.values()),
                           # a picture of a picture that was drawn again is gone with it
                           images=tuple(m for m in self.images.values()
                                        if m.image_id not in self.drawn_images or m.image_id in in_apps))

    def best_draft(self, page_id: str) -> RefineDraft | None:
        """Whatever can be kept of an unfinished workspace (for `RefineJobOut.last_draft`): the
        draft, else the draft without its interactives (placeholders removed), else None."""
        if self.plan is None or not self.sections:
            return None
        try:
            return self.draft(page_id)
        except ValueError:
            pass
        try:
            return without_interactives(RefineDraft.model_construct(
                page_id=page_id, plan=self.plan, sections=tuple(self.ordered())),
                set(placed_ids("\n".join(x.body for x in self.sections.values()))))
        except ValueError:
            return None

    def valid_check(self, iid: str) -> RenderCheck | None:
        d = self.interactives.get(iid)
        got = self.checks.get(iid)
        return got[1] if d is not None and got is not None and got[0] == check_key(d) else None

    def valid_block_check(self, bid: str) -> RenderCheck | None:
        b = self.blocks.get(bid)
        got = self.block_checks.get(bid)
        return got[1] if b is not None and got is not None and got[0] == block_json(b.block) \
            else None

    def changed(self, sid: str) -> None:
        """Tells `on_change` that section `sid` shows something new; a failing listener never fails
        the write (the stream is a view; the draft is what gets committed)."""
        if self.on_change is None:
            return
        try:
            self.on_change(self, sid)
        except Exception:  # a listener problem is not the model's
            log.exception("on_change for %s failed", sid)

    def missing(self) -> list[str]:
        """Required sections not written yet, in page order."""
        return [sid for sid in self.required if sid not in self.sections]


# ---- read_spec ----

class ReadSpecArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    part: Literal["items", "exemplar"] = Field(description="items = 教学规范条目；exemplar = 样板页")
    exemplar: int = Field(default=0, ge=0, le=2, description="第几个样板页（从 0 开始）")
    offset: int = Field(default=0, ge=0, description="样板页从第几个字开始读，每次最多 6000 字")


def spec_items_text(spec: TeachingSpec) -> str:
    lines = [f"教学规范 v{spec.version}（{len(spec.items)} 条）："]
    lines += [f"- [{i.item_id}] {writing_item_text(i)}" for i in spec.items]
    if spec.exemplars:
        lines.append("样板页：" + "；".join(f"{n}. 《{e.title}》（{len(e.text)} 字）"
                                         for n, e in enumerate(spec.exemplars)))
    return "\n".join(lines)


class ReadSpecTool:
    def __init__(self, teaching: TeachingSpec):
        self._spec = teaching
        self.spec = spec("read_spec", "读用户的教学规范条目，或分段读样板页（用来校准讲法，不是要照抄的模板）。",
                         ReadSpecArgs, "read")

    def run(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        return run_guarded(ReadSpecArgs, args, self._run)

    def _run(self, a: ReadSpecArgs) -> ToolResult:
        if a.part == "items":
            return ToolResult(content=clip(spec_items_text(self._spec), 9000))
        if a.exemplar >= len(self._spec.exemplars):
            choices = ", ".join(str(i) for i in range(len(self._spec.exemplars))) or "无，可用 part=items 读取规范"
            return fail(f"没有样板页 {a.exemplar}。可选 exemplar：{choices}")
        text = self._spec.exemplars[a.exemplar].text
        chunk = text[a.offset:a.offset + SPEC_CHUNK]
        if not chunk:
            return fail(f"样板页 {a.exemplar} 没有 offset={a.offset} 的文字，全长 {len(text)} 字")
        end = a.offset + len(chunk)
        more = f"\n…[还有 {len(text) - end} 字，offset={end} 继续读]" if end < len(text) else ""
        return ToolResult(content=chunk + more)


def spec_part_text(teaching: TeachingSpec, part: str) -> str:
    """One part of the opening read_spec: "items" (the standard's items) or "exemplar" (the first
    exemplar's opening chunk; "" when there is none)."""
    if part == "items":
        return ReadSpecTool(teaching).run({"part": "items"}, _PREREAD).content
    if part == "exemplar":
        if not teaching.exemplars:
            return ""
        first = ReadSpecTool(teaching).run({"part": "exemplar"}, _PREREAD).content
        return f"样板页 0《{teaching.exemplars[0].title}》开头：\n{first}"
    raise ValueError(f"unknown spec part: {part}")


def preread_spec(teaching: TeachingSpec, parts: Sequence[str] = ("items", "exemplar")) -> str:
    """What the writer's opening read_spec calls returned (the items, then the first chunk of the
    first exemplar), given up front in the write prompt (deep@v17): every page began with these
    reads, two turns before the first section. `parts` narrows it; "" when empty."""
    return "\n\n".join(t for p in parts if (t := spec_part_text(teaching, p)))


def preread_k(kview: KView, names: Mapping[str, str], cells: Sequence[str]) -> str:
    """What read_k returns for the concepts of the page's cells ("" when K has none of them)."""
    concepts = list(dict.fromkeys(split_cell(c)[0] for c in cells))
    if not concepts:
        return ""
    got = ReadKTool(kview, names).run({"concepts": concepts}, _PREREAD)
    return "" if got.error is not None else got.content


_PREREAD = ToolContext(user_id="", session_id="preread")


# ---- plan_page ----

@dataclass(frozen=True)
class OutlineSetup:
    """What plan_page needs to accept an outline: the page's spec and K (its cells and bands). Given
    only when the page has no outline yet or is being reorganized; None = the stored outline stays
    and plan_page takes the plan alone."""

    spec: PageSpec
    kview: KView


Outlined = Callable[[Page], None]        # the page plan_page outlined (OutlineEvent, the commit)


class PlanPageArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    outline: DraftOutline | None = Field(
        default=None, description="这一页的大纲（只在这一页还没有大纲时给；已经有大纲时不要给）")
    plan: PlanAnswers = Field(description="动笔前的规划")

    @field_validator("outline", "plan", mode="before")
    @classmethod
    def _decoded(cls, v: Any) -> Any:
        """Claude Haiku often sends a nested object as a JSON string (eight rejected plans on one real page)."""
        if isinstance(v, str):
            with contextlib.suppress(ValueError):
                return json.loads(v)
        return v

    @field_validator("outline")
    @classmethod
    def _align(cls, outline: DraftOutline | None) -> DraftOutline | None:
        if outline is None:
            return None
        sections = []
        for section in outline.sections:
            check = section.check
            if (check and 0 <= check.answer < len(check.options)
                    and len(check.misconceptions) == len(check.options) - 1):
                hints = list(check.misconceptions)
                hints.insert(check.answer, "")
                section = section.model_copy(update={
                    "check": check.model_copy(update={"misconceptions": tuple(hints)})})
            sections.append(section)
        return outline.model_copy(update={"sections": tuple(sections)})


class PlanPageTool:
    """The writer's first call: the plan, and the outline when `setup` is given. The outline goes
    through `accept_draft`; what it refuses comes back as a tool error listing every problem
    (nothing is set). Accepted: `ws.plan`, and with an outline `ws.page` / `ws.planned` (fresh
    fold states, no texts, the K snapshot) and `ws.required` (every non-check section), then
    `on_outline(page)`. A listener that raises is not swallowed: nothing is set and the call is
    an error (the page writer's listener halts its run itself, `wikiapp.organize`). A second call
    can replace both before the first section is written if placed assets keep writable sections.
    A call with `plan` alone after an accepted outline keeps that outline."""

    def __init__(self, ws: Workspace, *, known: str, setup: OutlineSetup | None = None,
                 on_outline: Outlined | None = None):
        self._ws, self._known, self._setup, self._on_outline = ws, known, setup, on_outline
        self.spec = spec("plan_page", PLAN_PAGE_DESCRIPTION, PlanPageArgs, "read", "draft")

    def run(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        return run_guarded(PlanPageArgs, args, self._run)

    def _run(self, a: PlanPageArgs) -> ToolResult:
        ws = self._ws
        if ws.sections:
            return draft_error("已经开始写了，规划和大纲不能再改。继续用 write_section 写正文，"
                               f"可用段：{', '.join(ws.writable_ids())}")
        if self._setup is None and a.outline is not None:
            return fail("这一页已经有大纲了：只给 plan，不给 outline")
        if self._setup is not None and a.outline is None and ws.planned is None:
            return fail("这一页还没有大纲：outline 必填")
        try:
            plan = RefinePlan(known=self._known, observable=a.plan.observable,
                              one_at_a_time=tuple(a.plan.one_at_a_time), contrast=a.plan.contrast,
                              spoken_answer=a.plan.spoken_answer, practice=a.plan.practice,
                              visual_questions=tuple(a.plan.visual_questions))
        except ValidationError as e:
            return draft_error(f"plan 不合法：{validation_errors(e)}")
        if self._setup is None or a.outline is None:
            ws.plan = plan
            ws.independent = tuple(a.plan.independent_sections)
            return ToolResult(content="规划已记下。开始写第一段。")
        if ws.pieces and (why := _fit_pieces(a.outline, ws.pieces)):
            return draft_error(why)
        got = accept_draft(a.outline, self._setup.spec, self._setup.kview)
        if got.outline is None:
            lines = "\n".join(f"- {v.message}" for v in got.problems)
            # the outline the model gave, refused: a rejection on the write run
            reject("outline refused", problems=[v.message for v in got.problems])
            return ToolResult(content=clip(f"大纲没有记下，这些问题要改（改好后再调用 plan_page，"
                                           f"给完整的大纲）：\n{lines}", 4000),
                              error="outline refused")
        outline = accept_outline_checks(got.outline)
        writable = {s.id for s in outline.sections if s.role is not SectionRole.CHECK}
        for placements in (ws.interactives, ws.blocks, ws.images):
            for asset_id, asset in placements.items():
                if asset.section_id not in writable:
                    return draft_error(f"新大纲没有给 {asset_id} 保留正文段 {asset.section_id}。"
                                       f"请在新大纲保留该正文段，或先用原 id 把内容移到两份大纲共有的正文段。")
        page = Page(outline=outline, states=states_for(outline), texts={},
                    snapshot=k_snapshot(self._setup.spec, self._setup.kview),
                    unresolved_conflicts=(), conflicts=())
        if self._on_outline is not None:
            self._on_outline(page)          # raises: nothing is set (run_guarded: an error)
        ws.plan, ws.page, ws.planned = plan, page, page
        ws.required = tuple(x.id for x in outline.sections if x.role is not SectionRole.CHECK)
        ws.ready = {sid: p.body for sid, p in zip(ws.required, ws.pieces, strict=False)}
        ws.independent = () if ws.ready else tuple(a.plan.independent_sections)
        parts = [f"大纲和规划已记下：{len(outline.sections)} 段（"
                 + "、".join(f"{x.id} {x.heading}" + ("（确认题已保存）" if x.role is SectionRole.CHECK else "")
                            for x in outline.sections) + "）。"]
        if got.dropped:
            parts.append("去掉了这些确认题：\n" + "\n".join(f"- {v.message}" for v in got.dropped))
        if got.notes:
            parts.append("对照每个格子的建议，系统看到这些地方（供参考，不是错误）：\n"
                         + "\n".join(f"- {v.message}" for v in got.notes))
        return ToolResult(content=clip("\n\n".join(parts), 4000))


def _fit_pieces(outline: DraftOutline, pieces: Sequence[Piece]) -> str:
    """The outline of a page whose text is written: its text sections are the text's pieces, one each
    in order (their headings are the text's). Returns what is wrong, "" when it fits."""
    texts = [s for s in outline.sections if s.role != SectionRole.CHECK.value]
    if len(texts) != len(pieces):
        return (f"正文写好的是 {len(pieces)} 段，大纲里的正文段却有 {len(texts)} 个。正文段要和写好的各段一一对应、顺序相同："
                + "、".join(p.heading or "（开头，没有标题）" for p in pieces) + "。确认题段另外放在最后。")
    for s, p in zip(texts, pieces, strict=True):
        s.heading = p.heading or s.heading
    return ""


PLAN_PAGE_DESCRIPTION = ("动笔前先调用：提交本页规划（plan）；本页还没有大纲时同时提交大纲（outline）。"
                         "大纲不合格会返回要改的问题。开始写正文前可重新调用修改，开始写正文后规划和大纲都不能再改。")
# The outline review (pass 2's effect) is asked for in the writer's first message
# (deep.agent.outline_part), not here: every deep tool result is fenced as material
# (AgentSpec.fence_reads, all deep tools have effect "read"), so a request in a result would
# read as data.


# ---- write_section ----

class WriteSectionArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    section_id: str = Field(min_length=1, max_length=64,
                            description="已有段的 id = 改写这一段；新 id = 插入新段")
    after: str | None = Field(default=None, description="新段插在哪一段之后（已有段或已写的新段）；"
                                                        "省略 = 页首。改写已有段时忽略")
    heading: str = Field(min_length=1, max_length=120, description="小标题；大纲里有就照用")
    role: Literal["explain", "recap", "line"] = Field(description=(
        "explain：正常讲解；recap：学过但模糊的内容，简短回顾；line：确定会的，一句带过"))

    @field_validator("role", mode="before")
    @classmethod
    def _retired(cls, v: object) -> object:
        return RETIRED_ROLES.get(v, v) if isinstance(v, str) else v
    depth: Depth = Field(description="讲多深。quick：简短解释就讲清；example：需要具体例子、计算或过程；interactive：需要能动手的展示或练习")
    cells: list[str] = Field(default_factory=list, description="这一段讲的 K 格子 id；改写时省略 = 保留原来的")
    cue: str = Field(min_length=1, max_length=CUE_MAX, description=f"复习卡的正面：{CUE_ASK}")
    answer: str = Field(min_length=1, max_length=200, description=f"复习卡的背面：{CUE_ANSWER}（≤ 200 字）")
    body: str = Field(default="", max_length=20_000,
                      description="Markdown 正文（消息里已有写好的正文时留空，系统放进原文）；交互或图片单独一行写占位符（{{interactive:<id>}} / {{block:<id>}} / {{image:<id>}}）")

    @model_validator(mode="before")
    @classmethod
    def _normalize(cls, data: Any) -> Any:
        data = section_input(data)
        if isinstance(data, dict):
            data.pop("simplifications", None)
            if isinstance(data.get("body"), str) and isinstance(data.get("heading"), str):
                data["body"] = _without_heading(data["body"], data["heading"])
            if isinstance(data.get("body"), str):
                data["body"] = tidy_placeholders(data["body"])
        return data

    keys: list[KeyQuote] = Field(default_factory=list, description="从正文原样摘出的段落关键句，连起来能读出主线")


def _without_heading(body: str, heading: str) -> str:
    """The note writes `heading` above the body: the same heading again as the body's first line
    (live run) would show twice."""
    first, _, rest = body.lstrip().partition("\n")
    return rest.lstrip("\n") if first.lstrip("#").strip() == heading.strip() and first.startswith("#") else body


class WriteSectionTool:
    def __init__(self, ws: Workspace):
        self._ws = ws
        self.spec = spec("write_section", "写一段正文（改写已有段，或插入新段）。确认题段（role=check）由系统单独保存，不要用此工具写。"
                         "同一 section_id 再写会覆盖草稿。",
                         WriteSectionArgs, "read", "draft")

    def run(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        # A protected check cannot be written even if the caller changes its role or body.
        sid = args.get("section_id")
        if self._ws.plan and isinstance(sid, str) and (why := self._ws.placement_problem(sid, allow_new=True)):
            return draft_error(why)
        return run_guarded(WriteSectionArgs, args, self._run)

    def _run(self, a: WriteSectionArgs) -> ToolResult:
        from evowiki.agent.text_visuals import has_character_diagram
        # the text written before the loop goes in as it is; only a later call may correct it
        done = self._ws.sections.get(a.section_id)
        ready = self._ws.ready.get(a.section_id, "") if done is None else "" if a.body.strip() else done.body
        if not ready and not a.body.strip():
            return draft_error(f"段 {a.section_id} 没有写好的正文，body 必填")
        if not ready and has_character_diagram(a.body):
            return fail("不要用字符拼示意图；使用 draw_visual 画示意图，或用 find_image/place_image 配真实图片。代码、公式和表格照常写。")
        ws = self._ws
        if ws.plan is None:
            return fail(NO_PLAN)
        old = ws.outline_section(a.section_id)
        cells = tuple(a.cells) if a.cells or old is None else old.cells
        body = ready or a.body
        try:
            s = RefinedSection(section_id=a.section_id, after=None if old else a.after,
                               heading=old.heading if ready and old is not None else a.heading, role=SectionRole(a.role), depth=a.depth,
                               cells=cells, cue=a.cue, answer=a.answer,
                               body=body,
                               keys=tuple(a.keys))
        except ValidationError as e:
            return draft_error(f"段 {a.section_id} 不合法：{validation_errors(e)}")
        if why := ws.section_problem(s):
            return draft_error(why)
        ws.sections[s.section_id] = s
        ws.finished = None
        ws.changed(s.section_id)
        kind = ("新段" if old is None else
                "改写" if ws.page is not None and s.section_id in ws.page.texts else "写好")
        kept = ("；用的是写好的原文，你给的 body 没有放进去，确实要改这一段就再调用一次"
                if ready and a.body.strip() not in ("", ready.strip()) else "")
        left = ws.missing()
        todo = f"；还没写：{', '.join(left)}" if left else ""
        return ToolResult(content=f"已写入草稿：{s.section_id}（{kind}，{len(s.body)} 字）{kept}{todo}{_conflict_note(ws, s)}")


def _conflict_note(ws: Workspace, s: RefinedSection) -> str:
    """After a section with an open text/picture disagreement is revised, re-check only that
    conflict (no legacy visual_first auto-decide dual track)."""
    if ws.visual is None or s.section_id not in ws.open_conflicts:
        return ""
    sid = s.section_id
    block = ws.blocks.get(ws.drawn_sections.get(sid, ""))
    drawn = "" if block is None else block.block.body.get("html") or block_json(block.block)
    left = ws.visual.conflict_left(s.body, ws.open_conflicts[sid], drawn)
    if left:
        ws.open_conflicts[sid] = left
        return f"\n正文和图仍然对不上：{left}"
    del ws.open_conflicts[sid]
    return "\n正文和图对上了。"


def _without_placeholder(ws: Workspace, sid: str, bid: str) -> None:
    s = ws.sections[sid]
    body = "\n".join(ln for ln in s.body.splitlines() if block_placeholder(bid) not in ln)
    ws.sections[sid] = s.model_copy(update={"body": body or s.body})


def _place_drawn(ws: Workspace, sid: str, bid: str, got: Drawn, why: str) -> None:
    """A finished picture goes into the workspace (either route, or a library component)."""
    ws.failed_why.pop(sid, None)
    ws.drawn_sections[sid] = bid
    if got.interactive is not None and got.component is not None:
        ws.blocks.pop(bid, None)
        ws.interactives[bid] = got.interactive
        ws.placements[bid] = (got.component, why)
    else:
        assert got.block is not None
        ws.interactives.pop(bid, None)
        for m in got.images:
            ws.images[m.image_id] = m
            ws.drawn_images.add(m.image_id)
        ws.blocks[bid] = got.block
        ws.block_checks[bid] = (block_json(got.block.block), got.check)
    if got.conflict:
        ws.open_conflicts[sid] = got.conflict
    else:
        ws.open_conflicts.pop(sid, None)
    ws.finished = None
    ws.changed(sid)


def draw_waiting(ws: Workspace) -> str:
    """Draws what the page is waiting for, side by side, on the text as it now stands (`VisualStep.draw_many`): what draw_visual
    queued. Returns what the writer has to know, "" when nothing waited.
    A finished picture lands in its section at once: at the end of it, unless the writer left a placeholder elsewhere."""
    if ws.visual is None:
        return ""
    waiting = dict(ws.queued)
    if not waiting:
        return ""
    briefs = []
    for sid in page_order(ws.outline_ids(), ws.sections):
        if sid in waiting:
            bid, w = waiting[sid]
            s = ws.sections[sid]
            briefs.append(Brief(block_id=bid, section_id=sid, heading=s.heading, body=s.body, invisible=w.invisible, draw=w.show,
                                touch=w.touch, photos=w.photos if ws.image_search is not None else (),
                                tried=ws.failed_why.get(sid, "")))
    if not briefs:
        ws.queued.clear()
        return ""

    landed: set[str] = set()

    def land(b: Brief, got: Drawn) -> None:
        landed.add(b.section_id)
        s = ws.sections[b.section_id]
        if not re.search(rf"\{{\{{(?:block|interactive):{re.escape(b.block_id)}\}}\}}", s.body):
            place = placeholder(b.block_id) if got.component is not None else block_placeholder(b.block_id)
            ws.sections[b.section_id] = s.model_copy(update={"body": f"{s.body.rstrip()}\n\n{place}"})
        _place_drawn(ws, b.section_id, b.block_id, got, b.invisible[:200] or b.heading)

    results = ws.visual.draw_many(briefs, land)
    ws.queued.clear()
    lines = []
    for b in briefs:
        got = results[b.section_id]
        if isinstance(got, str):
            ws.failed_draws[b.section_id] = ws.failed_draws.get(b.section_id, 0) + 1
            ws.failed_why[b.section_id] = got
            _without_placeholder(ws, b.section_id, b.block_id)
            ws.finished = None
            ws.changed(b.section_id)
            lines.append(f"{b.section_id}：这张图没有画成（{got}）。这一段用文字讲清楚。")
            continue
        if b.section_id not in landed:      # a durable replay did not run `land` during the step
            land(b, got)
        if got.conflict:
            lines.append(f"{b.section_id}：图画好了（{b.block_id}），但和正文对不上：{got.conflict}。不能两边各写各的：正文错了就用 "
                         f"write_section 改这一段（改完会再核对）；图错了就调用 draw_visual（section_id={b.section_id}，revise=要改什么）。")
        else:
            lines.append(f"{b.section_id}：{b.block_id} 图上画的：{got.design}")
    return ("这一页的图画完了，都已放进各段：\n" + "\n".join(lines)
            + "\n正文对图的说法要和上面一致，要改就用 write_section；没有要改的就再调用 finish。")


# ---- place_component ----

class PlaceComponentArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    component_id: str = Field(description="组件库里的组件 id（见「可用的交互组件」清单）")
    section_id: str = Field(description="放在哪一段（正文里写 {{interactive:<placement_id>}}）")
    why: str = Field(min_length=1, max_length=300,
                     description="为什么选这个组件：帮学习者练熟或辨析什么，一句话")
    config: dict[str, Any] | None = Field(
        default=None, description="[可配置] 组件必填：按 title 是这个组件 id 的那一项格式写这一页主题的内容；"
                                  "[固定内容] 组件给 null")
    placement_id: PlacedId | None = Field(
        default=None, description="同一个组件在一页里放第二次时给一个新 id（小写字母、数字、连字符）")


def place_component_schema(components: Mapping[str, LibraryComponent]) -> dict[str, Any]:
    """`PlaceComponentArgs`' JSON Schema typed for this library: `component_id` an enum of its ids,
    `config` null or one configurable component's own `config_schema` (each branch titled with its
    component id), so the model reads every config's fields, types, enums and descriptions as JSON
    Schema (the live run could not decode the old one-line shape notation). Not strict on
    either provider: `instantiate` still validates the config against the chosen component's schema."""
    out = PlaceComponentArgs.model_json_schema()
    if not components:
        return out
    props = out["properties"]
    props["component_id"] = {"type": "string", "enum": list(components),
                             "description": props["component_id"]["description"]}
    branches = [{**c.config_schema, "title": cid} for cid, c in components.items()
                if c.config_schema is not None]
    props["config"] = {"description": props["config"]["description"],
                       "anyOf": [{"type": "null"}, *branches]}
    return out


class PlaceComponentTool:
    """Places a library component on a section. Only ids in the library are accepted; the same
    component placed again moves to the new section. With a `checker` the placement is render-checked
    at once and the result says how it went (a failure is a tool error, the component
    stays placed for the writer to fix or drop). The tool's schema is this library's
    (`place_component_schema`): a workspace without one (the harness's empty build) gets the plain args."""

    def __init__(self, ws: Workspace, checker: "Checker | None" = None):
        self._ws, self._checker = ws, checker
        base = spec("place_component",
                    "从交互组件库选一个组件放到某一段（只能用库里已有的；帮学习者看懂的图走配图 / draw_visual 流程），放好后自动运行渲染检查。"
                    "同一 placement_id（默认等于 component_id）再放会覆盖；同页多次放置同一组件需指定不同的 placement_id。",
                    PlaceComponentArgs, "read", "draft")
        comps = ws.components if ws is not None else {}
        self.spec = base.model_copy(update={"parameters": place_component_schema(comps)})

    def run(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        return run_guarded(PlaceComponentArgs, args, self._run)

    def _run(self, a: PlaceComponentArgs) -> ToolResult:
        if self._ws.unplanned():
            return fail(NO_PLAN)
        c = self._ws.components.get(a.component_id)
        if c is None:
            return draft_error(f"组件库里没有 {clip(a.component_id, 120)}。可用 component_id：{', '.join(self._ws.components)}")
        pid = a.placement_id or c.component_id
        if why := self._ws.placement_problem(a.section_id):
            return draft_error(f"组件 {pid}：{why}")
        if pid in self._ws.blocks or pid in self._ws.images:
            return fail(f"组件 {a.component_id} 的 placement_id={pid} 已被块或图片使用。换一个未使用的 placement_id")
        try:
            html, probes, title, question = instantiate(c, a.config)
        except ConfigInvalid as e:
            return draft_error(f"组件 {pid} 的 config 不合法，没有放置。按 config 参数里 title 为 {c.component_id} 的那一项改好再放：{e}")
        if problems := cell_problems(a.config, self._ws.page_cells):
            return fail(f"组件 {pid} 的 config 不合法，没有放置：" + "；".join(problems))
        try:
            d = InteractiveDraft(interactive_id=pid, section_id=a.section_id, title=title,
                                 learning_question=question, html=html, height=c.height,
                                 probes=probes)
        except ValidationError as e:
            return draft_error(f"组件 {pid} 不合法：{validation_errors(e)}")
        self._ws.interactives[d.interactive_id] = d
        self._ws.placements[d.interactive_id] = (c.component_id, a.why)
        self._ws.finished = None
        self._ws.changed(d.section_id)
        head = f"已放置组件：{d.interactive_id}《{d.title}》。" + (
            "" if self._ws.practice else f"正文里单独一行放 {placeholder(d.interactive_id)}。")
        if self._checker is None:
            return ToolResult(content=head)
        return checked(head, check(self._ws, self._checker, d))


# ---- render_check ----

class RenderCheckArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    interactive_id: PlacedId = Field(description="组件的 placement id 或 EvoUI 块的 block_id")


def check_text(c: RenderCheck) -> str:
    head = "通过" if c.ok else "没通过"
    parts = [f"{c.interactive_id}：{head}；试操作 {c.probes_passed}/{c.probes_total}"]
    if c.console_errors:
        parts.append("控制台报错：" + " | ".join(c.console_errors))
    if c.page_errors:
        parts.append("页面异常：" + " | ".join(c.page_errors))
    if c.network_requests:
        parts.append(f"网络请求 {c.network_requests} 次（交互必须离线）")
    if c.overflow_px:
        parts.append(f"横向溢出 {c.overflow_px}px")
    if c.detail:
        parts.append(c.detail)
    if c.readings:
        parts.append("屏幕读数（第一行是初始文字，之后是每次试操作时会变的那些行）：\n" + "\n".join(c.readings)
                     + "\n对照你写的结论和数字，都成立吗？对不上就改块或正文。")
    return "\n".join(parts)


class RenderCheckTool:
    def __init__(self, ws: Workspace, checker: "Checker"):
        self._ws, self._checker = ws, checker
        self.spec = spec("render_check", "复查已放置的组件或 EvoUI 块（放好时已自动检查过）："
                                         "检查窄屏与宽屏渲染报错、联网、横向溢出和控件响应，并返回试操作后的屏幕读数。", RenderCheckArgs, "read", "draft")

    def run(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        return run_guarded(RenderCheckArgs, args, self._run)

    def _run(self, a: RenderCheckArgs) -> ToolResult:
        b = self._ws.blocks.get(a.interactive_id)
        d = self._ws.interactives.get(a.interactive_id)
        if b is not None:
            result = check_block(self._ws, self._checker, b)
        elif d is not None:
            result = self._ws.valid_check(d.interactive_id) or check(self._ws, self._checker, d)
        else:
            return fail(f"没有交互或块 {a.interactive_id}。可检查的 id："
                        f"{', '.join([*self._ws.interactives, *self._ws.blocks]) or '无，请先放置组件或块'}")
        return ToolResult(content=clip(check_text(result), 4000),
                          error=None if result.ok else "render check failed")


def checked(head: str, c: RenderCheck) -> ToolResult:
    """A placement's result with its render check (a failure is a tool error)."""
    return ToolResult(content=clip(f"{head}\n渲染检查：{check_text(c)}", 4000),
                      error=None if c.ok else "render check failed")


def check(ws: Workspace, checker: RenderChecker, d: InteractiveDraft) -> RenderCheck:
    """Runs (or reuses) the check of this exact draft. A pass is remembered; a failure is not: the
    html is the library's and cannot be edited, so only a re-run (the browser may have flaked) can
    change the outcome."""
    if (got := ws.valid_check(d.interactive_id)) is not None:
        return got
    result = checker.check(d)
    if result.ok:
        ws.checks[d.interactive_id] = (check_key(d), result)
    return result


def check_block(ws: Workspace, checker: BlockChecker, b: BlockDraft) -> RenderCheck:
    """Runs (or reuses) the check of this exact block; a pass is remembered."""
    if (got := ws.valid_block_check(b.block_id)) is not None:
        return got
    pictures = {im["id"]: ws.images[im.get("asset") or im["id"]].data_b64 for im in block_images(b.block)
                if (im.get("asset") or im.get("id")) in ws.images}
    result = checker.check_block(b.block_id, b.block, pictures) if pictures else checker.check_block(b.block_id, b.block)
    if result.ok:
        ws.block_checks[b.block_id] = (block_json(b.block), result)
    return result


class Checker(RenderChecker, BlockChecker, Protocol):
    """What refine's render step needs: components and EvoUI blocks."""


# ---- write_block ----

class WriteBlockArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    block_id: PlacedId = Field(description="页内唯一，小写字母、数字、连字符；正文里单独一行写 {{block:<block_id>}}")
    section_id: str = Field(description="放在哪一段")
    why: str = Field(min_length=1, max_length=300,
                     description="它的用处，一句话：练熟、辨析、轻量补充（时间线、计算器、「深入一点」），或学习者明确要求的测验。帮学习者看懂的图走配图 / draw_visual 流程")
    block: dict[str, Any] | None = Field(
        default=None, description="EvoUI 块 JSON 对象（与 markup 二选一，不能同时提供或都为空）。",
    )
    markup: str | None = Field(
        default=None, description="EvoUI 简写标记文本（与 block 二选一，不能同时提供或都为空）。",
    )
    title: str | None = Field(default=None, max_length=120, description="使用 markup 时的块标题（省略则用 why）")
    question: str | None = Field(default=None, max_length=200, description="使用 markup 时的引导问题")
    fallback: str | None = Field(default=None, max_length=400, description="使用 markup 时的静态回退说明")

    @field_validator("block", mode="before")
    @classmethod
    def _decoded(cls, v: Any) -> Any:
        if isinstance(v, str):
            try:
                return json.loads(v)
            except json.JSONDecodeError as exc:
                raise ValueError(f"直接传 JSON 对象；这个字符串在第 {exc.pos + 1} 个字符有 JSON 错误：{exc.msg}") from exc
        return v

    @model_validator(mode="after")
    def _exclusive_block_or_markup(self) -> "WriteBlockArgs":
        has_block = self.block is not None
        has_markup = self.markup is not None and bool(self.markup.strip())
        if has_block == has_markup:
            raise ValueError("必须且只能提供 block 或 markup 其中之一，不能同时提供或都为空")
        return self


MAX_BLOCK_ERRORS = 8


def _draws_a_picture(node: Any) -> bool:
    if not isinstance(node, dict):
        return False
    if node.get("kind") in ("plot", "chart"):
        return True
    kids = [*(node.get("children") or ()), node.get("then"), node.get("else")]
    return any(_draws_a_picture(k) for k in kids)


class WriteBlockTool:
    """Composes an EvoUI block. The block must pass the validator (the same rules as the renderer);
    the problems go back to the model and nothing is stored until it does. A stored block is
    render-checked at once when there is a `checker`, as place_component does."""

    def __init__(self, ws: Workspace, checker: "Checker | None" = None):
        self._ws, self._checker = ws, checker
        self.spec = spec("write_block",
                         "写一个声明式 EvoUI 交互块放到某一段（用于练熟、辨析或时间线 / 计算器 / 深入一点等轻量补充；"
                         "正文默认不出选择题，仅在学习者明确要求加选择题时可用 quiz；帮学习者看懂的图走配图 / draw_visual 流程）。"
                         "放好后自动运行渲染检查，同一 block_id 再写会覆盖。", WriteBlockArgs, "read", "draft")

    def run(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        return run_guarded(WriteBlockArgs, args, self._run)

    def _run(self, a: WriteBlockArgs) -> ToolResult:
        ws = self._ws
        if ws.unplanned():
            return fail(NO_PLAN)
        if why := ws.placement_problem(a.section_id):
            return draft_error(f"块 {a.block_id}：{why}")
        if a.markup is not None:
            from evowiki.deep.evoui.markup import MarkupError, compile_markup

            try:
                block_data = compile_markup(
                    a.markup,
                    title=(a.title or a.why)[:120],
                    question=(a.question or a.why)[:200],
                    fallback=(a.fallback or a.why)[:400],
                )
            except MarkupError as exc:
                return draft_error(f"块 {a.block_id}（段 {a.section_id}）标记编译失败：{exc}")
        else:
            assert a.block is not None
            block_data = a.block
        if a.block_id in ws.interactives or a.block_id in ws.images:
            return fail(f"{a.block_id} 已被组件或图片使用，换一个未使用的 block_id")
        problems = validate_block(block_data)
        if any((im.get("asset") or im.get("id")) not in ws.drawn_images for im in block_images(block_data)):
            problems.append("小程序的 images 只能由 draw_visual 放")
        foreign = sorted(c for c in quiz_cells(block_data) if c not in ws.page_cells)
        if foreign:          # a quiz answer / flashcard rating / app item becomes K evidence: only this page's cells
            problems.append(f"交互中的 cell 只能用这一页的格子（可用：{', '.join(sorted(ws.page_cells)) or '无'}），"
                            f"不能用 {', '.join(foreign)}；没有对应格子时省略 cell")
        if problems:
            more = f"（还有 {len(problems) - MAX_BLOCK_ERRORS} 处）" if len(problems) > MAX_BLOCK_ERRORS else ""
            return draft_error(f"块 {a.block_id}（段 {a.section_id}）不合法。用 read_ref 查看 evoui/core 或对应类别参考，"
                               f"改好后用同一 block_id 重试：{'；'.join(problems[:MAX_BLOCK_ERRORS])}{more}")
        try:
            draft = BlockDraft(block_id=a.block_id, section_id=a.section_id, why=a.why,
                               block=EvoUIBlock.model_validate(block_data))
        except ValidationError as e:
            return draft_error(f"块 {a.block_id} 不合法：{validation_errors(e)}")
        ws.blocks[draft.block_id] = draft
        ws.finished = None
        ws.changed(draft.section_id)
        head = f"已写入块：{draft.block_id}《{draft.block.title}》。" + (
            "" if ws.practice else f"正文里单独一行放 {block_placeholder(draft.block_id)}。")
        if self._checker is None:
            return ToolResult(content=head)
        return checked(head, check_block(ws, self._checker, draft))


# ---- find_image / place_image ----

class FindImageArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    query: str = Field(min_length=1, max_length=120,
                       description="图库里的检索词，用英文效果最好（例如 human heart anatomy diagram）")
    purpose: str = Field(min_length=1, max_length=200,
                         description="这张图要让学习者看见什么、帮他懂哪一点，一句话")
    limit: int = Field(default=5, ge=1, le=8, description="最多返回几张候选")


FIND_IMAGE_DESCRIPTION = (
    "在开放授权图库中搜索真实照片或示意图，返回带缩略图、标题、说明及授权信息的候选。"
    "挑选真正切合 purpose 的图再用 place_image 放入页面；都不合适就不放。")


class FindImageTool:
    def __init__(self, ws: Workspace):
        self._ws = ws
        self.spec = spec("find_image", FIND_IMAGE_DESCRIPTION, FindImageArgs, "network")

    def run(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        return run_guarded(FindImageArgs, args, self._run)

    def _run(self, a: FindImageArgs) -> ToolResult:
        ws = self._ws
        if ws.image_search is None:
            return fail("这次写作不能找图")
        hits = ws.image_search.search(a.query, a.limit)
        if not hits:
            return ToolResult(content=f"没有找到可以转载的图片：{a.query}。换一个检索词，或者不放图。")
        lines = [f"找到 {len(hits)} 张可以转载的图片（{a.purpose}），能看到缩略图的按这个顺序附在后面："]
        thumbs: list[ImagePart] = []
        for c in hits:
            cid = f"img{len(ws.image_candidates) + 1}"
            ws.image_candidates[cid] = c
            if (t := ws.image_search.thumbnail(c)) is not None:
                thumbs.append(ImagePart(media_type=MIME, sha256=hashlib.sha256(t.data).hexdigest(),
                                        data_b64=t.data_b64, name=cid))
            size = f"{c.width}×{c.height}" if c.width and c.height else "尺寸未知"
            desc = f" — {clip(c.description, 160)}" if c.description else ""
            lines.append(f"[{cid}] {c.title}{desc} | 作者 {c.author or '未署名'} | {c.license} | "
                         f"{size} | {PROVIDER_NAMES[c.provider]}")
        lines.append("用 place_image 放其中一张（candidate 填方括号里的 id）；图和说明对不上这一段要讲的就不要放。")
        return ToolResult(content=clip("\n".join(lines), 4000), images=tuple(thumbs))


class PlaceImageArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    candidate: str = Field(description="find_image 返回的候选 id（如 img2）")
    image_id: str = Field(description="页内唯一，小写字母、数字、连字符；正文里单独一行写 {{image:<image_id>}}")
    section_id: str = Field(description="放在哪一段")
    alt: str = Field(min_length=1, max_length=200,
                     description="说清图里有什么（供无障碍阅读和图片加载失败时显示），一句话")


class PlaceImageTool:
    """Downloads the chosen candidate (provider host only), re-encodes it and keeps it in the draft.
    The attribution comes from the library's metadata, never from the model."""

    def __init__(self, ws: Workspace):
        self._ws = ws
        self.spec = spec("place_image",
                         "把 find_image 找到的一张图放到某一段。图下面会自动用小字写上来源、作者和授权，"
                         "正文里不用再写。同一 image_id 再放一次会替换。", PlaceImageArgs, "network", "draft")

    def run(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        return run_guarded(PlaceImageArgs, args, self._run)

    def _run(self, a: PlaceImageArgs) -> ToolResult:
        ws = self._ws
        if ws.plan is None:
            return fail(NO_PLAN)
        c = ws.image_candidates.get(a.candidate)
        if ws.image_search is None or c is None:
            return fail(f"没有候选 {a.candidate}。用 find_image 找图，或选已有候选：{', '.join(ws.image_candidates) or '无'}")
        if a.image_id in ws.interactives or a.image_id in ws.blocks:
            return fail(f"{a.image_id} 已经是一个交互或块的 id，换一个 image_id")
        if why := ws.placement_problem(a.section_id):
            return draft_error(f"图片 {a.image_id}：{why}")
        try:
            img = ws.image_search.fetch(c)
        except ImageRejected as e:
            return fail(f"这张图不能用：{e}。换一张候选，或者不放图")
        try:
            d = ImageDraft(image_id=a.image_id, section_id=a.section_id, alt=a.alt, title=c.title,
                           author=c.author, license=c.license, license_url=c.license_url,
                           source=PROVIDER_NAMES[c.provider], source_url=c.source_url,
                           width=img.width, height=img.height, data_b64=img.data_b64)
        except ValidationError as e:
            return draft_error(f"图片 {a.image_id} 不合法：{validation_errors(e)}")
        ws.images[d.image_id] = d
        ws.finished = None
        ws.changed(d.section_id)
        return ToolResult(content=f"已放置图片：{d.image_id}《{d.title}》（{d.width}×{d.height}，"
                                  f"{d.license}）。记得在段 {d.section_id} 的正文里单独一行放 "
                                  f"{image_placeholder(d.image_id)}，并在前后用一句话告诉学习者看图里的什么。")


# ---- draw_visual ----

class DrawVisualArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    block_id: PlacedId = Field(description="页内唯一，小写字母、数字、连字符；正文里单独一行写 {{block:<block_id>}}")
    section_id: str = Field(description="放在哪一段（先写好这一段）")
    invisible: str = Field(default="", max_length=400, description="（建议，可不填）这段内容里看不见的是什么")
    draw: str = Field(default="", max_length=400, description="（建议，可不填）想让他在屏幕上看到什么")
    touch: str = Field(default="", max_length=400, description="（建议，可不填）他动手时什么跟着变")
    photos: list[str] = Field(default_factory=list, max_length=3, description="（建议，可不填）图库检索词")
    revise: str = Field(default="", max_length=600, description=(
        "这一段的图已经画好、要改时写要改什么（比如让图按正文的数字来）；不从零重画，已放的图片留着"))


MAX_FAILED_DRAWS = 2                  # per section


class DrawVisualTool:
    """Hands one 看懂 picture to the visualization step (`deep.visual`), which writes, checks and looks at it."""

    def __init__(self, ws: Workspace):
        self._ws = ws
        self.spec = spec("draw_visual",
                         "把看不见的结构、过程或变化画出来，让他看着图、动手试就懂。write_section 的返回已说这一段会配图的，不用再调用。"
                         "写页面时图在调用 finish 时一起画好；加练习时、用 revise 改已画好的图时当场画。一段只画一次。",
                         DrawVisualArgs, "network", "draft")

    def run(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        return run_guarded(DrawVisualArgs, args, self._run)

    def _run(self, a: DrawVisualArgs) -> ToolResult:
        ws = self._ws
        if ws.unplanned():
            return fail(NO_PLAN)
        if ws.visual is None:
            return fail("这次写作不能画图")
        if a.block_id in ws.images:
            return fail(f"{a.block_id} 已经是一张图片的 id，换一个 block_id")
        sec = ws.sections.get(a.section_id)
        old = ws.outline_section(a.section_id)
        if why := ws.placement_problem(a.section_id):
            return draft_error(f"图 {a.block_id}：{why}")
        if sec is None and not ws.practice:
            return fail(f"段 {a.section_id} 还没写：先用 write_section 写这一段")
        done = ws.drawn_sections.get(a.section_id)
        if a.revise and done is None:
            return fail(f"段 {a.section_id} 还没有画过，没有可改的")
        if done is not None and not a.revise:
            marker = placeholder(done) if done in ws.interactives else block_placeholder(done)
            return fail(f"段 {a.section_id} 已经画过（{done}），一段只画一次。正文里放 {marker}。"
                        + ("这是预制组件，请保留现有图。" if done in ws.interactives else "要改就用 revise 说改什么。"))
        if a.revise and done not in ws.blocks:
            return fail(f"{done} 是预制组件，不能用 revise 修改；请保留现有组件，或用 write_section 调整正文使其与组件一致")
        if ws.failed_draws.get(a.section_id, 0) >= MAX_FAILED_DRAWS:
            return fail("这一段的图已经试过了，没有画成。用文字讲清楚，正文里不要放它的占位符。")
        wanted = Wanted(invisible=a.invisible, show=a.draw, touch=a.touch, photos=tuple(a.photos))
        queued = ws.queued.get(a.section_id)
        if not a.revise and not ws.practice:
            block_id = queued[0] if queued else a.block_id
            ws.queued[a.section_id] = (block_id, wanted)
            ws.finished = None
            return ToolResult(content=f"排上了：调用 finish 时和其他图一起画，放在这一段末尾；想放在别处，正文里单独一行写 {block_placeholder(block_id)}。")
        heading = sec.heading if sec is not None else (old.heading if old is not None else a.section_id)
        body = sec.body if sec is not None else section_text_of(ws, a.section_id)
        block_id = done or a.block_id
        brief = Brief(block_id=block_id, section_id=a.section_id, heading=heading, body=body,
                      invisible=wanted.invisible, draw=wanted.show, touch=wanted.touch,
                      photos=wanted.photos if ws.image_search is not None else (),
                      tried=ws.failed_why.get(a.section_id, ""))
        try:
            if a.revise:
                used = {im["id"]: (ws.images[im.get("asset") or im["id"]], im) for im in block_images(ws.blocks[block_id].block)
                        if (im.get("asset") or im.get("id")) in ws.images}
                got = ws.visual.revise(brief, ws.blocks[block_id], a.revise, used)
            else:
                got = ws.visual.draw(brief)
        except VisualFailed as e:
            ws.failed_why[a.section_id] = str(e)
            if a.revise:
                return fail(f"没有改成（{e}），原来的图还在。")
            ws.failed_draws[a.section_id] = ws.failed_draws.get(a.section_id, 0) + 1
            return fail(f"这张图没有画成（{e}）。这一段用文字讲清楚，正文里不要放它的占位符。")
        _place_drawn(ws, a.section_id, block_id, got, wanted.invisible[:200] or heading)
        if got.interactive is not None and got.component is not None:
            where = "" if ws.practice else f"正文里单独一行放 {placeholder(block_id)}。"
            return ToolResult(content=clip(f"已放置组件 {got.component}：{block_id}。{where}\n图上画的：{got.design}\n"
                                           f"渲染检查：{check_text(got.check)}\n正文对这张图的说法要和上面一致。", 4000))
        place = "" if ws.practice else f"正文里单独一行放 {block_placeholder(block_id)}。"
        if got.conflict:
            return ToolResult(content=clip(
                f"图画好了，但和正文对不上：{got.conflict}\n{place}\n"
                f"不能两边各写各的，二选一：正文错了就用 write_section 改段 {a.section_id}（改完会再核对）；"
                f"图错了就调用 draw_visual（section_id={a.section_id}，revise=要改什么）。解决前不能 finish。", 4000),
                error="the picture and the text disagree")
        return ToolResult(content=clip(f"已画好：{block_id}。{place}\n图上画的：{got.design}\n"
                                       f"渲染检查：{check_text(got.check)}\n"
                                       + "\n".join(got.notes)
                                       + "\n正文对这张图的说法要和上面一致。", 4000))


def section_text_of(ws: Workspace, sid: str) -> str:
    """The stored text of a written page's section (a practice run writes none of its own)."""
    if ws.page is None:
        return ""
    t = ws.page.texts.get(sid)
    return t.body if t is not None else ""


# ---- finish ----

MAX_CONFLICT_REFUSALS = 2
BUILTIN_TEXT = {c.id: c.text for c in CHECKLIST}


def check_rules(teaching: TeachingSpec) -> dict[str, str]:
    """Every rule the self-check covers: the builtin keys (is it right, is anything missing), then the
    rules the learner made his own. The default way of telling it is not ticked off point by point:
    a page written to satisfy every line of it reads like a form."""
    return {**{r: BUILTIN_TEXT[r] for r in BUILTIN_REVIEW_RULES},
            **{i.item_id: writing_item_text(i) for i in teaching.items if i.authority == "user"}}


class SelfCheckArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    rule: str = Field(min_length=1, max_length=80, description="规则 id（自查清单里的一条，每条一项）")
    ok: bool = Field(description="整页都满足这条规则")
    section_id: str | None = Field(default=None, description="不满足或改过的段")
    note: str = Field(default="", max_length=500, description="怎么满足的，或改了什么、还差什么")


class SeriesArgs(BaseModel):
    """The page's series update as the writer states it; the limits live in `SeriesUpdate`, so a
    too-long field comes back as a refusal the writer can fix."""
    model_config = ConfigDict(extra="forbid")

    example: str = Field(default="", description="贯穿全系列的例子：第一页选定，之后沿用；没有就留空")
    terms: list[str] = Field(default_factory=list, description="这一页新讲的术语（第一次出现的正式名称）")
    notation: list[str] = Field(default_factory=list, description="这一页用的记号约定")
    summary: str = Field(description="这一页讲了什么，一句话")


class PageCardArgs(BaseModel):
    """Structured 5-field page card emitted at `finish` for `page_fit` Listwise screening."""

    model_config = ConfigDict(extra="forbid")

    written_for: str = Field(max_length=80, description="这一页是为哪个学习目标或语境写的")
    generality: Literal["general", "domain_bound", "object_bound"] = Field(
        description="通用性：general（通用原理）、domain_bound（绑定特定学科或框架）、object_bound（绑定具体对象或案例）",
    )
    bound_object: str = Field(default="", max_length=60, description="绑定的具体对象、框架或案例（通用页留空字符串）")
    core_question: str = Field(max_length=120, description="这一页回答的核心问题（一句话）")
    headings: list[str] = Field(default_factory=list, max_length=8, description="本页一级小节标题骨架（最多 8 条）")


class FinishArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    self_check: list[SelfCheckArgs] = Field(
        description="写完后按自查清单逐条检查的结果，每条规则一项；发现问题先用工具改好再填")
    series: SeriesArgs | None = Field(
        default=None, description="这一页给整个系列留下的笔记（例子、新术语、记号、一句话概括）")
    page_card: PageCardArgs | None = Field(
        default=None,
        description="本页结构化 5 字段索引卡（written_for/generality/bound_object/core_question/headings），供目录展示与 page_fit 复用粗筛",
    )


def finish_schema(rules: Mapping[str, str]) -> dict[str, Any]:
    """`FinishArgs`' JSON Schema with `self_check[].rule` an enum of this run's rule ids
    (`check_rules(teaching)`: the builtin rules plus the spec items in force, so it follows the spec;
    the live run mixed up two id series and was refused twice). No rules (the harness's
    empty build): the plain string. Pydantic metadata `title` keys are stripped via
    `strip_schema_titles()`."""
    out = strip_schema_titles(FinishArgs.model_json_schema())
    if rules:
        rule = out["$defs"]["SelfCheckArgs"]["properties"]["rule"]
        for k in ("minLength", "maxLength"):
            rule.pop(k, None)
        rule["enum"] = list(rules)
    return out


_VISUAL_PREF_POS = re.compile(
    r"视觉|配图|插图|示意图|组件|图解|可视化|diagram|visual|illustration", re.IGNORECASE
)
_VISUAL_PREF_NEG = re.compile(r"不要|无需|不需要|禁止|避免|without|no visual", re.IGNORECASE)


def _has_visual_preference(snapshot: str) -> bool:
    """Inspect unified `<memory_snapshot>` lines for an explicit visual/diagram preference.
    Later sections (`topic.md` after `MEMORY.md`) override earlier ones (`topic > global`)."""
    if not snapshot:
        return False
    preferred = False
    for raw_line in snapshot.splitlines():
        line = raw_line.strip()
        if not line or line.startswith((
            "<",
            "#",
            "[",
            "记忆冲突裁决优先级",
            "【记忆与指令优先级",
            "当前主题记忆（",
            "可用主题记忆",
        )):
            continue
        if _VISUAL_PREF_POS.search(line):
            preferred = not bool(_VISUAL_PREF_NEG.search(line))
    return preferred


class FinishTool:
    """Freezes the draft. The self-check must name every rule once (a format check, so the
    writer actually goes through the list); what it says is recorded, never a reason to refuse."""

    def __init__(self, ws: Workspace, page_id: str, plan: object, rules: Mapping[str, str]):
        # `plan` is unused (the plan is `ws.plan`, set by plan_page); the four-argument form stays
        # because the frozen harness (harness/improver.deep_tool_texts) builds the tool with it
        del plan
        self._ws, self._page_id, self._rules = ws, page_id, dict(rules)
        base = spec("finish", "草稿写完并自查过了：提交草稿和逐条自查结果。有问题会返回原因，改完再调用。",
                    FinishArgs, "read", "draft")
        self.spec = base.model_copy(update={"parameters": finish_schema(self._rules)})

    def run(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        return run_guarded(FinishArgs, args, self._run)

    def _run(self, a: FinishArgs) -> ToolResult:
        ws = self._ws
        if ws.plan is None:
            return fail(NO_PLAN)
        if ws.open_conflicts:
            ws.conflict_refusals += 1
            if ws.conflict_refusals <= MAX_CONFLICT_REFUSALS:
                return draft_error("这些段的正文和图对不上，改正文或用 revise 改图之后再提交："
                                   + "；".join(f"{sid}：{c}" for sid, c in ws.open_conflicts.items()))
            for sid in list(ws.open_conflicts):      # never both: the text stays, the picture goes
                log.warning("page %s section %s: picture dropped, it disagrees with the text: %s",
                            self._page_id, sid, ws.open_conflicts[sid])
                ws.drop_drawn(sid)
        try:
            draft = ws.draft(self._page_id)
        except ValueError as e:
            msg = e.errors(include_url=False)[0]["msg"] if isinstance(e, ValidationError) else str(e)
            return draft_error(f"草稿还不能提交：{msg.removeprefix('Value error, ')}")
        if left := ws.missing():
            return draft_error(f"这些段还没写，写完再提交：{', '.join(left)}")
        if told := draw_waiting(ws):      # the gate: a page is not submitted before its pictures are drawn
            return ToolResult(content=clip(told, 6000))
        if (not ws.visual_reminded and ws.memory_snapshot and not draft.needs_assets
                and not any("```evoui" in s.body for s in draft.sections)
                and _has_visual_preference(ws.memory_snapshot)):
            ws.visual_reminded = True
            return ToolResult(content="学习者有配图偏好，本页还没有图。可用 draw_visual 补一张核心概念图，"
                                      "文字已足够清楚也可直接再次 finish。")
        markers = {placeholder(i) for i in ws.interactives}
        markers.update(block_placeholder(b) for b in ws.blocks)
        markers.update(image_placeholder(m) for m in ws.images)
        for sec in draft.sections:
            for marker in PLACED.finditer(sec.body):
                if marker[0] not in markers:
                    return draft_error(f"段 {sec.section_id} 的正文引用了不存在的交互、块或图片：{marker[1]}。"
                                       f"用 write_section 删除或替换 {marker[0]}。"
                                       f"已放置的占位符：{', '.join(sorted(markers)) or '无'}")
        named = [c.rule for c in a.self_check]
        if extra := [r for r in dict.fromkeys(named) if r not in self._rules]:
            return draft_error(f"自查里有清单外的规则：{', '.join(extra)}。可用规则：{', '.join(self._rules)}")
        if missing := [r for r in self._rules if r not in named]:
            return draft_error(f"自查还缺这些规则（每条一项）：{', '.join(missing)}")
        first = {}
        for c in a.self_check:
            first.setdefault(c.rule, c)
        ws.self_check = tuple(ReviewFinding(rule=r, ok=first[r].ok, section_id=first[r].section_id,
                                            note=first[r].note) for r in self._rules)
        update = None
        if a.series is not None:
            try:
                update = SeriesUpdate(example=a.series.example, terms=tuple(a.series.terms),
                                      notation=tuple(a.series.notation), summary=a.series.summary)
            except ValidationError as e:
                return draft_error(f"series 不合法：{validation_errors(e)}")
        if update is not None:      # a finish without `series` keeps an earlier finish's update in this run
            ws.series_update = update
        page_card: PageCard | None = None
        if a.page_card is not None:
            headings = tuple(h.strip() for h in a.page_card.headings if h.strip())[:8]
            if not headings:
                headings = tuple(s.heading for s in draft.sections)[:8]
            page_card = PageCard(
                written_for=a.page_card.written_for.strip()[:80],
                generality=a.page_card.generality,
                bound_object=a.page_card.bound_object.strip()[:60],
                core_question=a.page_card.core_question.strip()[:120],
                headings=headings,
            )
        raw_summary = (
            (page_card.compact_summary() if page_card is not None else "")
            or (update.summary if update is not None else "")
            or ""
        ).strip()
        updates: dict[str, Any] = {}
        if page_card is not None:
            updates["page_card"] = page_card
        if raw_summary:
            updates["summary"] = raw_summary[:320]
        if updates:
            draft = draft.model_copy(update=updates)
        ws.finished = draft
        return ToolResult(content="已提交。")


class SubmitArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    interactive_id: PlacedId = Field(description="要提交的组件 placement id 或块的 block_id")


class SubmitTool:
    """A practice run's `finish` (`deep.agent.practice`): submits ONE placed interactive (a
    component or a block) on a written, non-check section of the page, once its render check has
    passed. Nothing else is in the draft: the text is not touched."""

    def __init__(self, ws: Workspace):
        self._ws = ws
        self.spec = spec("finish", "交互放好、渲染检查通过后调用：提交这一个交互。", SubmitArgs, "read", "draft")

    def run(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        return run_guarded(SubmitArgs, args, self._run)

    def _run(self, a: SubmitArgs) -> ToolResult:
        ws = self._ws
        d = ws.interactives.get(a.interactive_id)
        b = ws.blocks.get(a.interactive_id)
        if d is None and b is None:
            return draft_error(f"没有交互或块 {a.interactive_id}。可提交的 id："
                               f"{', '.join([*ws.interactives, *ws.blocks]) or '无，请先放置组件或块'}")
        sid = d.section_id if d is not None else b.section_id  # type: ignore[union-attr]
        if why := ws.placement_problem(sid):
            return fail(f"{a.interactive_id}：{why}")
        ok = ws.valid_check(a.interactive_id) if d is not None else ws.valid_block_check(a.interactive_id)
        if ok is None:
            return fail(f"{a.interactive_id} 的渲染检查还没通过，用 render_check 查看问题，改好后再提交")
        ws.submitted = a.interactive_id
        return ToolResult(content="已提交。")


def _read_ref(ws: Workspace, guidance: Mapping[str, str] | None) -> Tool:
    """The write-page skill's read_ref (deep@v32); the pack's H8 templates are the workspace's."""
    from evowiki.deep.skill import read_ref_tool
    return read_ref_tool(lambda: ws.evoui_extra, guidance=guidance)


def practice_tools(ws: Workspace, *, user_id: str, page_id: str, title: str, kview: KView,
                   names: Mapping[str, str], teaching: TeachingSpec, checker: Checker,
                   guidance: Mapping[str, str] | None = None) -> list[Tool]:
    """A practice run's tools: the same reads, place_component (with a library), write_block and
    render_check as a write round, and `finish` = `SubmitTool`. No plan_page, no write_section."""
    pages = DraftPageStore(ws, user_id, page_id, title)
    place: list[Tool] = [PlaceComponentTool(ws, checker)] if ws.components else []
    # real pictures reach a practice run through draw_visual: an image alone is not something it can submit
    return [ReadKTool(kview, names), ReadPageTool(pages), ReadSpecTool(teaching), *place,
            _read_ref(ws, guidance), DrawVisualTool(ws), WriteBlockTool(ws, checker), RenderCheckTool(ws, checker),
            SubmitTool(ws)]


def placed_ids(body: str) -> list[str]:
    """Ids placed in a body as `{{interactive:<id>}}`, `{{block:<id>}}` or `{{image:<id>}}`, in order."""
    return PLACED.findall(body)


class DraftPageStore:
    """read_page's pages in the writer: the current page as the draft reads now (every section
    write_section accepted, merged as the commit will merge it, placeholders as written), the
    other pages as stored. Built per call, so a write is readable right after it."""

    def __init__(self, ws: Workspace, user_id: str, page_id: str, title: str,
                 others: Sequence[WikiPage] = ()):
        self._ws, self._user, self._page_id, self._title = ws, user_id, page_id, title
        self._others = InMemoryPageStore({user_id: others})

    def _now(self) -> WikiPage | None:
        """None while the page has no outline yet (plan_page sets it)."""
        page = self._ws.page
        if page is None:
            return None
        if self._ws.sections:
            page, _ = merge_sections(page, self._ws.sections, lambda s: SectionText(
                section_id=s.section_id, cue=s.cue, answer=s.answer, body=s.body,
                reading_annotations=annotate(s.section_id, s.heading, s.body, s.keys),
                cache_key=f"draft:{s.section_id}"))
        return WikiPage(page_id=self._page_id, title=self._title, page=page)

    def get(self, user_id: str, page_id: str) -> WikiPage | None:
        if user_id == self._user and page_id == self._page_id:
            return self._now()
        return self._others.get(user_id, page_id)

    def all(self, user_id: str) -> Sequence[WikiPage]:
        if user_id != self._user:
            return ()
        now = self._now()
        return (*([now] if now is not None else []), *self._others.all(user_id))


def build_tools(ws: Workspace, *, user_id: str, page_id: str, title: str, kview: KView,
                names: Mapping[str, str], teaching: TeachingSpec, checker: Checker,
                known: str, setup: OutlineSetup | None = None,
                on_outline: Outlined | None = None, other_pages: Sequence[WikiPage] = (),
                sources: "SourceReader | None" = None,
                guidance: Mapping[str, str] | None = None) -> list[Tool]:
    """plan_page first (`known`, `setup`, `on_outline`: `PlanPageTool`); place_component only with
    a non-empty library; write_block and render_check always (a placement is render-checked when it
    is made; render_check runs a check again) (the writer composes interactives
    only as EvoUI blocks, never as HTML). `sources`: the user's materials — list_sources /
    read_source / search_source (shared read tools; the loop fences their results as
    material); None = none of them."""
    from evowiki.sources.agent_tools import ListSourcesTool, ReadSourceTool, SearchSourceTool
    ws.teaching_spec = teaching
    pages = DraftPageStore(ws, user_id, page_id, title, other_pages)
    place: list[Tool] = [PlaceComponentTool(ws, checker)] if ws.components else []
    material: list[Tool] = ([ListSourcesTool(sources), ReadSourceTool(sources),
                             SearchSourceTool(sources)] if sources is not None else [])
    images: list[Tool] = ([FindImageTool(ws), PlaceImageTool(ws)] if ws.image_search is not None
                          else [])
    return [PlanPageTool(ws, known=known, setup=setup, on_outline=on_outline),
            ReadKTool(kview, names), ReadPageTool(pages), ReadSpecTool(teaching), *material,
            *images, WriteSectionTool(ws), *place, _read_ref(ws, guidance), DrawVisualTool(ws), WriteBlockTool(ws, checker),
            RenderCheckTool(ws, checker),
            FinishTool(ws, page_id, None, check_rules(teaching))]


def without_interactives(draft: RefineDraft, ids: Collection[str]) -> RefineDraft:
    """`draft` without these interactives, blocks or images: their placeholder lines leave the bodies
    (a body that would be left empty keeps one line saying the interactive was left out)."""
    gone = set(ids)
    # the pictures inside a dropped block go with it
    gone |= {im.get("asset") or im.get("id") for b in draft.blocks if b.block_id in ids for im in block_images(b.block)}

    def body(text: str) -> str:
        lines = []
        for line in text.splitlines():
            if not set(placed_ids(line)) & gone:
                lines.append(line)
                continue
            rest = PLACED.sub(lambda m: "" if m[1] in gone else f"\n{m[0]}\n", line)
            lines.extend(part.strip() for part in rest.splitlines() if part.strip())
        out = "\n".join(lines)
        return out.strip() or "（这里原本有一个交互，没通过检查，已去掉。）"

    return RefineDraft(
        page_id=draft.page_id, plan=draft.plan,
        sections=tuple(s.model_copy(update={"body": body(s.body)}) for s in draft.sections),
        interactives=tuple(i for i in draft.interactives if i.interactive_id not in gone),
        blocks=tuple(b for b in draft.blocks if b.block_id not in gone),
        images=tuple(m for m in draft.images if m.image_id not in gone))
