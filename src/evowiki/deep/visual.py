"""The visualization step behind draw_visual: a section of a tutorial -> a picture the reader gets the idea from.

Runs on the page writer's configured `page` role model; optional screenshot LOOK uses explicit `vision` role only. Block markup first (`deep.scene`: nothing
the model writes runs as code); a section that wants real photos, or whose markup keeps failing, gets a small program in its
own short conversation:

  1. the author reads the section and the writer's three answers (what is invisible, what to draw, what changes when
     touched); it may first ask for real pictures (`<search>`) and then see candidate thumbnails;
  2. the program is validated and render-checked; a failure goes back once;
  3. look once: the author sees real screenshots (opening, after each of its probes, narrow, dark) and writes one
     revision. A revision that fails the check is dropped: the version that passed stands.

The block is an `app` node. Fail closed: anything that leaves no passing version (too big, keeps failing, the model is
unavailable) raises `VisualFailed` and the writer explains in text. A spending limit or a cancel is not a failure of the
picture: those propagate and end the run."""

import contextvars
import hashlib
import json
import logging
import os
import re
from collections.abc import Callable, Collection, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field, replace
from functools import cache
from threading import Event
from typing import Any, Literal, Protocol

from pydantic import TypeAdapter, ValidationError

from evowiki.agent.skills import load_skill
from evowiki.deep.components import ConfigInvalid, cell_problems, instantiate
from evowiki.deep.contracts import (
    AppProbe,
    BlockLook,
    ImageDraft,
    InteractiveDraft,
    LibraryComponent,
    RenderCheck,
    RenderChecker,
)
from evowiki.deep.contracts import (
    BlockChecker as _BlockChecker,
)
from evowiki.deep.evoui.contracts import MAX_APP_HTML, MAX_FALLBACK_CHARS, BlockDraft, EvoUIBlock
from evowiki.deep.evoui.validate import validate as validate_block
from evowiki.deep.images import PROVIDER_NAMES, ImageCandidate, ImageRejected, ImageSearch
from evowiki.deep.language import messages_in_language
from evowiki.deep.library import catalog_text
from evowiki.goals.language import Language
from evowiki.llm.budget import BudgetExceededError
from evowiki.llm.chat import ChatMessage, ChatRequest, ImagePart, ImagesNotSupported
from evowiki.llm.deadline import DeadlineExceeded, RequestCancelled
from evowiki.llm.gateway import Gateway, ProviderOutputError, ProviderUnavailableError
from evowiki.llm.models import LLMCall
from evowiki.llm.usage import Account, ModelUnavailableError
from evowiki.llm.usage_control import UnsupportedReasoning

log = logging.getLogger("evowiki.deep.visual")

PURPOSE = "deep.visual"
RECHECK_PURPOSE = "deep.visual.recheck"
PROMPT_VERSION = "visual@v9"   # v9: the language rule is a trailing message, not appended to the last one; v8: the look may keep the picture, recheck has its own short system, the language rule only at the end; v7: draw-visual says the 292px narrow check, a control that changes the picture, image id rules; v6: decide only judges 看懂 pictures, says what show/invisible hold; a skipped section tells the writer not to call draw_visual
MAX_QUERIES = 3
CANDIDATES_PER_QUERY = 4
MAX_PROBES = 3
MAX_DRAWING = 4                          # pictures of one page drawn at once (each opens its own browser for its checks)

VISUAL_GUIDE = """⟦g:visual_guide⟧只在文字难以讲清结构、过程或变化时配图；正文已经讲明白的内容不必重复画。
形式服从内容，让没学过的人一看就能看出关键关系，不把文字换个样式当成图，也不用装饰或单纯读数代替解释。
需要动手时，让操作前后的变化说明一个明确的道理；不需要动手就做好一张清楚的图。⟦/g⟧"""

LOOK = ("上面是你写的小程序的真实渲染：依次是刚打开、做完 probes 每一步、窄屏、深色模式。\n{notes}\n"
        "只看图判断：把文字遮住，一个没学过的人能看出这个概念吗？动手前后的变化说明问题吗？哪里挤、哪里被裁、哪里看不清、"
        "哪里其实只是把文字换个样子或堆读数？图上画的和教程一致吗？这个形式适合这个主题吗？字和线是不是太大、配色是不是太闹？\n"
        "<review>里写判断（需要改时写清改哪里）</review>；已经够好就只再写 <keep/>，不用重写；"
        "不够好就按原来的格式输出修改后的完整几段（不用再写 <search>，已用的 <images> 要保留）。")
LOOK_COMPONENT = ("上面是这个组件的真实渲染（刚打开、操作后、窄屏）。\n{notes}\n"
                  "只看图判断：它真的让人看懂这一段要讲的东西吗？动手前后的变化说明问题吗？窄屏有没有被裁或太挤？"
                  "够好就只回 <keep/>；不够好就不用这个组件，按原来的格式现写一个小程序，写出完整的几段。")
VISION_LOOK_SYSTEM = (
    "你是教程配图的只读审图员。你只看截图给出客观审图结论，不编写代码，也不输出 <html> 或 <block>。"
    "\n\n" + VISUAL_GUIDE
)
VISION_LOOK = (
    "上面是这一段配图的真实渲染截图（刚打开、交互操作后、窄屏、深色模式）。\n"
    "段落主题：{heading}\n"
    "{points}{notes}\n"
    "只看图判断：把文字遮住，一个没学过的人能看出这个概念吗？动手前后的变化说明问题吗？"
    "哪里挤、哪里被裁、哪里字压着线或看不清、哪里只是把文字换个样子或堆读数？"
    "图上画的和教程要点一致吗？字和线是不是太大、配色是不是太闹？\n"
    "如果已经够好、不需要修改，只输出 <review>简短肯定</review><keep/>（或只输出 <keep/>）。\n"
    "如果需要修改，只输出 <review>具体、可执行的修改点（逐条说明改哪里、怎么改）</review>，"
    "不要编写任何 <html>、<block> 或代码。"
)
VISION_LOOK_COMPONENT = (
    "上面是这个预制组件的真实渲染截图（刚打开、操作后、窄屏）。\n"
    "段落主题：{heading}\n"
    "{points}{notes}\n"
    "只看图判断：它真的让人看懂这一段要讲的东西吗？动手前后的变化说明问题吗？窄屏有没有被裁或太挤？\n"
    "如果已经够好、不需要修改，只输出 <review>简短肯定</review><keep/>（或只输出 <keep/>）。\n"
    "如果不合适或需要改写，只输出 <review>具体问题与改写建议</review>，不要编写任何代码。"
)
VISION_REVISE = (
    "审图员查看了你刚画出的真实渲染截图，给出了以下修改意见：\n<review>{review}</review>\n"
    "请根据这些具体修改点修改你的小程序，保留已有的图片和用图方式，按原来的格式输出修改后的完整几段"
    "（不用再写 <search>，已用的 <images> 要保留）。"
)
VISION_REVISE_COMPONENT = (
    "审图员查看了这个预制组件的真实渲染截图，给出了以下意见：\n<review>{review}</review>\n"
    "如果现有组件已够好就只回 <keep/>；不够好就不用这个组件，按原来的格式现写一个小程序，写出完整的几段。"
)
NO_CONFIG = "组件 {cid} 的 config 格式：\n{schema}\n{why}按此格式写出 <component>{{\"id\":\"{cid}\",\"config\":{{...}}}}</component>，或者不用它、按原来的格式现写小程序。"
BAD_COMPONENT = "组件用不了：{why}\n改好后重新写出 <component>，或者不用它、按原来的格式现写小程序。"
REVISE = ("这是这一段现在的小程序：\n<current>{html}</current>\n写页面的人要改的：{change}\n"
          "只改需要改的地方，已有的图片和用图方式留着，按原来的格式输出完整的几段"
          "（不用写 <search> 或 <component>；如果仍有和正文对不上的地方再写 <conflict>）。")
RECHECK_SYSTEM = "你核对修改后的教程正文与图示是否还存在不一致。只做核对，不重画。"
RECHECK = ("这一段的正文改过了：\n{body}\n\n之前发现的不一致：{conflict}\n\n图示内容：\n{html}\n\n"
           "只核对修改后的正文和图示现在是否一致：对上了只回 <ok/>；"
           "还对不上只回 <conflict>正文说什么；图示里是什么</conflict>。")
REPAIR = "渲染检查没过：{why}\n改好后按原来的格式输出完整的几段。"
TRIED = "\n\n上一次画这一段没有成功：{why}\n这次避开这个问题，必要时换一种画法。"
TOO_BIG = "（小程序最多 {n} 字，这次太长了，砍掉不必要的部分。）"


class VisualFailed(Exception):
    """No version passed; the text is for the writer."""


@cache
def system_text() -> str:
    return load_skill("draw-visual").body + "\n\n" + VISUAL_GUIDE


VisualRoute = Literal["component", "scene", "app"]
LookStatus = Literal["ran", "skipped_deterministic", "skipped_no_vision", "failed"]
LookTarget = Literal["primary", "vision", "skipped_no_vision", "failed"]
LOOK_PURPOSE = "deep.visual.look"


@dataclass(frozen=True)
class Wanted:
    """What the writer asked of one section's picture."""

    invisible: str = ""
    show: str = ""
    touch: str = ""
    photos: tuple[str, ...] = ()


@dataclass
class _SceneChecker:
    """SceneStep asks for screenshots only after a successful deterministic check."""

    checker: _BlockChecker
    checked: RenderCheck | None = None

    def check_block(self, *args, **kwargs) -> RenderCheck:
        self.checked = self.checker.check_block(*args, **kwargs)
        return self.checked

    def skip_look_deterministic(self) -> bool:
        check = self.checked
        return bool(
            check and check.ok and not check.overflow_px and not check.detail
            and not check.console_errors and not check.page_errors
        )

    def look_block(self, *args, **kwargs) -> BlockLook:
        if self.skip_look_deterministic():
            return BlockLook()
        return self.checker.look_block(*args, **kwargs)


class VisualChecker(RenderChecker, _BlockChecker, Protocol):
    def look_interactive(self, draft: InteractiveDraft) -> BlockLook: ...


@dataclass(frozen=True)
class Brief:
    """What the author is told. The three answers are the writer's."""

    block_id: str
    section_id: str
    heading: str
    body: str
    invisible: str
    draw: str
    touch: str
    photos: tuple[str, ...] = ()              # what to look for in the image libraries before drawing
    tried: str = ""                           # why the last try at this picture failed (the request must not repeat)
    route: VisualRoute | None = None          # None: a scene, an app when photos are wanted


@dataclass(frozen=True)
class Drawn:
    block: BlockDraft | None
    images: tuple[ImageDraft, ...]
    check: RenderCheck
    design: str
    review: str
    notes: tuple[str, ...]
    component: str | None = None              # a library component instead of `block`
    interactive: InteractiveDraft | None = None
    conflict: str = ""                        # where the picture and the section's text disagree
    route: VisualRoute = "app"                # separately tracked visual route
    look_status: LookStatus = "skipped_deterministic"  # explicit optional LOOK status


_DRAWN = TypeAdapter(Drawn)


@dataclass
class _Reply:
    raw: str
    echo: Any
    design: str
    html: str
    probes: tuple[AppProbe, ...]
    fallback: str
    review: str
    search: tuple[str, ...]
    images: tuple[dict[str, str], ...]
    component: dict[str, Any] | None = None
    keep: bool = False
    conflict: str = ""


def _tag(text: str, tag: str) -> str:
    got = re.findall(rf"<{tag}>(.*?)</{tag}>", text, flags=re.DOTALL)
    return got[-1].strip() if got else ""


def tried_note(b: Brief) -> str:
    """The gateway answers a repeated request from its call log, so a try after a failure has to say what failed."""
    return TRIED.format(why=b.tried) if b.tried else ""


def _no_placeholders(body: str) -> str:
    """A section as read: a placeholder the writer left is its wish, and the judgment should not take it as a picture."""
    return re.sub(r"\{\{(?:block|interactive|image):[^}]*\}\}\n?", "", body)


def _program(text: str) -> str:
    """The program: from the first <html> to the last </html> (it may mention its own tags). The model often leaves
    the closing tag out: then it ends where the next section starts."""
    a = text.find("<html>")
    if a < 0:
        return ""
    b = text.rfind("</html>")
    if b < a:
        ends = [i for i in (text.find(t, a) for t in ("<probes>", "<fallback>")) if i >= 0]
        b = min(ends) if ends else -1
    return text[a + len("<html>"):b].strip() if b > a else ""


def _embedded_json(text: str, opening: str) -> Any:
    # raw_decode matches nested containers and respects escaped quotes in strings.
    decoder = json.JSONDecoder()
    for match in re.finditer(re.escape(opening), text):
        try:
            return decoder.raw_decode(text, match.start())[0]
        except ValueError:
            continue
    return None


def _json_list(text: str) -> list[Any]:
    return _embedded_json(text, "[") or []


def _component(text: str) -> dict[str, Any] | None:
    got = _embedded_json(text, "{")
    return got if isinstance(got, dict) and isinstance(got.get("id"), str) else None


def _keep(raw: str) -> bool:
    outside = re.sub(r"<(review|html|design|code)\b[^>]*>.*?</\1\s*>", "", raw, flags=re.IGNORECASE | re.DOTALL)
    return bool(re.search(r"<keep\s*/?>", outside, re.IGNORECASE))


def _parse(raw: str, echo: Any) -> _Reply:
    probes = []
    for p in _json_list(_tag(raw, "probes"))[:MAX_PROBES]:
        try:
            probes.append(AppProbe.model_validate({k: v for k, v in p.items() if k in AppProbe.model_fields}))
        except (ValidationError, AttributeError):
            continue
    return _Reply(raw=raw, echo=echo, design=_tag(raw, "design"), html=_program(raw), probes=tuple(probes),
                  fallback=_tag(raw, "fallback"), review=_tag(raw, "review"),
                  search=tuple(str(q)[:120] for q in _json_list(_tag(raw, "search")))[:MAX_QUERIES],
                  images=tuple(x for x in _json_list(_tag(raw, "images")) if isinstance(x, dict)),
                  component=_component(_tag(raw, "component")), keep=_keep(raw), conflict=_tag(raw, "conflict"))


def _carried(new: _Reply, old: _Reply) -> _Reply:
    """A later version keeps what the one before declared: its pictures, and a disagreement it has not said is gone."""
    if not new.images:
        new.images = old.images
    if not new.conflict:
        new.conflict = old.conflict
    return new


def _image_id(block_id: str, name: str) -> str:
    return re.sub(r"[^a-z0-9-]", "-", f"{block_id}-{name}".lower())[:64].strip("-")


def _node_entry(name: str, m: ImageDraft) -> dict[str, str]:
    """An app's image while it is a draft: `asset` names the ImageDraft (stored: `wikiapp.refine_apply`)."""
    entry = {"id": name, "title": m.title[:120], "license": m.license[:120], "source": m.source,
             "source_url": m.source_url[:600], "asset": m.image_id, "alt": m.alt[:120]}
    if m.author:
        entry["author"] = m.author[:120]
    if m.license_url:
        entry["license_url"] = m.license_url[:600]
    return entry


def _ref_supports_images(ref: Any) -> bool:
    """Whether a routed ModelRef can accept image inputs according to catalog + live hints."""
    from evowiki.llm import live_models
    from evowiki.llm.catalog import supports_images

    provider = getattr(ref, "provider", "")
    model = getattr(ref, "model", "")
    if not provider or not model:
        return True
    if supports_images(provider, model, os.environ):
        return True
    hints = live_models.load(os.environ).get("hints", {})
    return hints.get(f"{provider}/{model}", {}).get("vision") is True


def _look_capability(gw: Any, account: Account | None, purpose: str) -> LookTarget:
    """Determine BEFORE invoking Playwright screenshots whether primary writer or explicit
    `vision` can inspect them."""
    route_ref = getattr(gw, "route_ref", None)
    if not callable(route_ref):
        return "primary"
    try:
        ref = route_ref("generator", account, purpose)
    except (ModelUnavailableError, UnsupportedReasoning):
        return "primary"
    if _ref_supports_images(ref):
        return "primary"
    if account is None:
        return "skipped_no_vision"
    from evowiki.sources.vision_pages import _explicit_vision_routable

    try:
        ok_vis, _ = _explicit_vision_routable(gw, account.user_id)
    except (UnsupportedReasoning, ModelUnavailableError, ImagesNotSupported) as exc:
        log.warning("visual look routing failed for %s: %s", account.user_id, exc)
        return "failed"
    return "vision" if ok_vis else "skipped_no_vision"


def _vision_review_prompt(b: Brief, notes: Sequence[str], *, template: str = VISION_LOOK) -> str:
    points = [x for x in (
        f"看不见的：{b.invisible}" if b.invisible else "",
        f"画什么：{b.draw}" if b.draw else "",
        f"动手：{b.touch}" if b.touch else "",
    ) if x]
    points_text = ("图示要点：" + "；".join(points) + "\n") if points else ""
    return template.format(heading=b.heading, points=points_text, notes="\n".join(notes))


def _run_vision_look(
    gw: Any,
    account: Account | None,
    calls: list[LLMCall],
    *,
    page_id: str,
    block_id: str,
    language: Language,
    prompt_version: str,
    parts: tuple[ImagePart, ...],
    prompt_text: str,
    cancel: Event | None = None,
) -> tuple[LookStatus, str, bool]:
    """Read-only screenshot review via explicit `vision` role.
    Never discards a valid drawing: returns (look_status, review, keep)."""
    if account is None:
        return "skipped_no_vision", "", True
    from evowiki.sources.vision_pages import _explicit_vision_routable

    try:
        ok_vis, _ = _explicit_vision_routable(gw, account.user_id)
    except (UnsupportedReasoning, ModelUnavailableError, ImagesNotSupported) as exc:
        log.warning("visual %s/%s: vision look routing failed: %s", page_id, block_id, exc)
        return "failed", "", True
    if not ok_vis:
        return "skipped_no_vision", "", True
    if cancel is not None and cancel.is_set():
        raise RequestCancelled("the run was cancelled")
    vis_account = Account(user_id=account.user_id, group="vision")
    try:
        vis_turn, vis_call = gw.converse(
            "generator",
            ChatRequest(
                purpose=LOOK_PURPOSE,
                prompt_version=prompt_version,
                subject=page_id,
                system=VISION_LOOK_SYSTEM,
                messages=messages_in_language((
                    ChatMessage(role="user", parts=parts, text=prompt_text),
                ), language),
            ),
            account=vis_account,
        )
        calls.append(vis_call)
        keep = _keep(vis_turn.text)
        review = _tag(vis_turn.text, "review") or ("" if keep else vis_turn.text.strip()[:400])
        return "ran", review, keep
    except (ImagesNotSupported, ModelUnavailableError, UnsupportedReasoning,
            ProviderOutputError, ProviderUnavailableError, DeadlineExceeded) as exc:
        log.warning("visual %s/%s: vision look failed: %s", page_id, block_id, type(exc).__name__)
        return "failed", "", True


def _component_deterministic_green(check: RenderCheck) -> bool:
    """True when a pre-built library component passes all deterministic checks with zero issues
    (green prefab components skip multimodal LOOK by default)."""
    return (
        check.ok
        and not check.console_errors
        and not check.page_errors
        and check.network_requests == 0
        and check.overflow_px == 0
        and check.probes_passed >= check.probes_total
    )


def _with_component_should_look(check: RenderCheck, *, force_look: bool = False) -> bool:
    return force_look or not _component_deterministic_green(check)


@dataclass
class VisualStep:
    """One page's visualization step: the gateway it runs on and what it needs from the page."""

    gw: Gateway
    account: Account | None
    checker: "VisualChecker"
    images: ImageSearch | None
    page_id: str
    title: str
    goal: str
    known: str
    language: Language = "zh"
    calls: list[LLMCall] = field(default_factory=list)
    cancel: Event | None = None
    components: Mapping[str, LibraryComponent] = field(default_factory=dict)
    page_cells: Collection[str] = ()
    look_components: bool = False

    def _ask(self, messages: list[ChatMessage]) -> _Reply:
        if self.cancel is not None and self.cancel.is_set():
            raise RequestCancelled("the run was cancelled")
        turn, call = self.gw.converse("generator", ChatRequest(
            purpose=PURPOSE, prompt_version=PROMPT_VERSION, subject=self.page_id, system=system_text(),
            messages=messages_in_language(messages, self.language)), account=self.account)
        self.calls.append(call)
        return _parse(turn.text, turn.echo)

    def _plain(self, purpose: str, system: str, messages: tuple[ChatMessage, ...]) -> Any:
        if self.cancel is not None and self.cancel.is_set():
            raise RequestCancelled("the run was cancelled")
        turn, call = self.gw.converse("generator", ChatRequest(
            purpose=purpose, prompt_version=PROMPT_VERSION, subject=self.page_id, system=system,
            messages=messages_in_language(messages, self.language)), account=self.account)
        self.calls.append(call)
        return turn

    def conflict_left(self, body: str, conflict: str, html: str) -> str:
        """After the text was corrected: what still disagrees ("" = nothing). No answer: it stays open."""
        try:
            raw = self._plain(RECHECK_PURPOSE, RECHECK_SYSTEM, (ChatMessage(
                role="user", text=RECHECK.format(body=_no_placeholders(body), conflict=conflict, html=html)),)).text
        except (ProviderOutputError, ProviderUnavailableError, DeadlineExceeded):
            return conflict
        return _tag(raw, "conflict") or ("" if "<ok" in raw else conflict)

    def _scene(self) -> Any:
        from evowiki.deep.scene import SceneStep  # it imports this module
        return SceneStep(gw=self.gw, account=self.account, checker=_SceneChecker(self.checker),
                         page_id=self.page_id, title=self.title,
                         goal=self.goal, known=self.known, language=self.language, calls=self.calls, cancel=self.cancel)

    def revise(self, b: Brief, current: BlockDraft, change: str, used: dict[str, tuple[ImageDraft, dict[str, str]]]) -> Drawn:
        """A change to a picture that exists: the author starts from it, its pictures stay. VisualFailed: nothing changes."""
        if current.block.body.get("kind") != "app":
            return self._scene().revise(b, current, change)
        try:
            msgs = [ChatMessage(role="user", text=self._prompt(b) + "\n\n"
                                + REVISE.format(html=current.block.body.get("html", ""), change=change))]
            r = self._ask(msgs)
            if not r.images:
                r.images = tuple({"id": name} for name in used)
            draft, check, why = self._version(b, r, used)
            if draft is None or check is None:
                r2 = self._ask([*msgs, ChatMessage(role="assistant", text=r.raw, echo=r.echo),
                                ChatMessage(role="user", text=REPAIR.format(why=why))])
                r = _carried(r2, r)
                draft, check, why = self._version(b, r, used)
            if draft is None or check is None:
                raise VisualFailed(why[:400])
            return self._look_once(b, msgs, r, draft, check, {}, used, ())
        except (BudgetExceededError, RequestCancelled):
            raise
        except (ProviderOutputError, ProviderUnavailableError, DeadlineExceeded,
                ImagesNotSupported, ModelUnavailableError, UnsupportedReasoning) as exc:
            raise VisualFailed(f"模型没有答复（{type(exc).__name__}）") from exc

    def _prompt(self, b: Brief) -> str:
        points = [x for x in (
            f"看不见的：{b.invisible}" if b.invisible else "",
            f"画什么：{b.draw}" if b.draw else "",
            f"动手：{b.touch}" if b.touch else "",
        ) if x]
        route_hint = ("\n\n路由：优先从上面的预制组件中选择最合适的一个并输出 <component>；确实都不适用时再改写小程序。"
                      if b.route == "component" and self.components else "")
        return (f"页面：{self.title}\n目标：{self.goal}\n学习者：{self.known}\n\n"
                f"这一段：{b.heading}\n{_no_placeholders(b.body)}"
                + ("\n\n图示要点：\n" + "\n".join(points) if points else "")
                + (f"\n\n预制组件：\n{catalog_text(list(self.components.values()))}" if self.components else "")
                + route_hint
                + tried_note(b))

    def _placed(self, b: Brief, r: _Reply) -> tuple[InteractiveDraft | None, RenderCheck | None, str]:
        """The reply's component, instantiated and render-checked: (draft, check, why not)."""
        spec = r.component or {}
        c = self.components.get(str(spec.get("id")))
        if c is None:
            return None, None, f"组件库里没有 {spec.get('id')}"
        config = spec.get("config")
        try:
            html, probes, title, question = instantiate(c, config)
        except ConfigInvalid as e:
            return None, None, f"config 不合法（{e}）"
        if problems := cell_problems(config, self.page_cells):
            return None, None, "；".join(problems)
        try:
            d = InteractiveDraft(interactive_id=b.block_id, section_id=b.section_id, title=title,
                                 learning_question=question, html=html, height=c.height, probes=probes)
        except ValidationError as e:
            return None, None, str(e.errors(include_url=False)[0]["msg"])
        check = self.checker.check(d)
        if not check.ok:
            from evowiki.deep.tools import check_text
            return None, None, check_text(check)[:1000]
        return d, check, ""

    def _with_component(self, b: Brief, msgs: list[ChatMessage], r: _Reply) -> tuple[Drawn | None, _Reply]:
        """The author picked a component: it gets its config's format once, is checked and looked at; the author keeps
        it or writes a program after all. (None, the reply to go on from) when it writes one."""
        c = self.components.get(str((r.component or {}).get("id")))
        if c is not None and c.config_schema is not None and (r.component or {}).get("config") is None:
            msgs += [ChatMessage(role="assistant", text=r.raw, echo=r.echo),
                     ChatMessage(role="user", text=NO_CONFIG.format(
                         cid=c.component_id, schema=json.dumps(c.config_schema, ensure_ascii=False), why=""))]
            r = self._ask(msgs)
            if r.component is None:
                return None, r
        d, check, why = self._placed(b, r)
        if d is None or check is None:
            msgs += [ChatMessage(role="assistant", text=r.raw, echo=r.echo),
                     ChatMessage(role="user", text=BAD_COMPONENT.format(why=why))]
            r = self._ask(msgs)
            if r.component is None:
                return None, r
            d, check, why = self._placed(b, r)
            if d is None or check is None:
                raise VisualFailed(why[:400])
        if not _with_component_should_look(check, force_look=self.look_components):
            return Drawn(block=None, images=(), check=check, design=r.design, review="", notes=(),
                         component=c.component_id if c is not None else None, interactive=d,
                         route="component", look_status="skipped_deterministic"), r
        cap = _look_capability(self.gw, self.account, PURPOSE)
        look_status: LookStatus = "skipped_deterministic"
        review = ""
        if cap in ("skipped_no_vision", "failed"):
            seen = BlockLook()
            look_status = cap
        else:
            seen = self.checker.look_interactive(d)
        if seen.shots:
            parts = tuple(ImagePart(media_type="image/jpeg", sha256=hashlib.sha256(data.encode()).hexdigest(),
                                    data_b64=data, name=name) for name, data in seen.shots)
            again: _Reply | None = None
            via_vision = False
            vis_keep = True
            if cap == "vision":
                look_status, review, vis_keep = self._vision_look(
                    b, parts, _vision_review_prompt(b, seen.notes, template=VISION_LOOK_COMPONENT)
                )
                via_vision = True
            else:
                comp_msgs = [*msgs, ChatMessage(role="assistant", text=r.raw, echo=r.echo),
                             ChatMessage(role="user", parts=parts, text=LOOK_COMPONENT.format(notes="\n".join(seen.notes)))]
                try:
                    again = self._ask(comp_msgs)
                    look_status = "ran"
                except ImagesNotSupported:
                    look_status, review, vis_keep = self._vision_look(
                        b, parts, _vision_review_prompt(b, seen.notes, template=VISION_LOOK_COMPONENT)
                    )
                    via_vision = True
                except (ProviderOutputError, ProviderUnavailableError, DeadlineExceeded) as exc:
                    log.warning("visual %s/%s: component look failed: %s", self.page_id, b.block_id, type(exc).__name__)
                    look_status = "failed"
            if via_vision and look_status == "ran" and not vis_keep and review:
                rev_msgs = [*msgs, ChatMessage(role="assistant", text=r.raw, echo=r.echo),
                            ChatMessage(role="user", text=VISION_REVISE_COMPONENT.format(review=review))]
                try:
                    again = self._ask(rev_msgs)
                except (ProviderOutputError, ProviderUnavailableError, DeadlineExceeded,
                        ImagesNotSupported, ModelUnavailableError, UnsupportedReasoning) as exc:
                    log.warning("visual %s/%s: component vision-guided revision failed: %s",
                                self.page_id, b.block_id, type(exc).__name__)
                    again = None
            if again is not None and again.html and not again.keep:
                return None, again
        return Drawn(block=None, images=(), check=check, design=r.design, review=review, notes=seen.notes,
                     component=c.component_id if c is not None else None, interactive=d,
                     route="component", look_status=look_status), r

    def _candidates(self, queries: tuple[str, ...]) -> tuple[list[ImagePart], dict[str, ImageCandidate], str]:
        """Thumbnails to look at, the candidates they show by label, and the words that go with them."""
        parts: list[ImagePart] = []
        found: dict[str, ImageCandidate] = {}
        seen: set[str] = set()
        lines = []
        for q in queries:
            for c in self.images.search(q, CANDIDATES_PER_QUERY) if self.images is not None else ():
                if c.source_url in seen:
                    continue
                seen.add(c.source_url)
                thumb = self.images.thumbnail(c) if self.images is not None else None
                if thumb is None:
                    continue
                label = f"c{len(found) + 1}"
                found[label] = c
                parts.append(ImagePart(media_type="image/webp", sha256=hashlib.sha256(thumb.data).hexdigest(),
                                       data_b64=thumb.data_b64, name=label))
                lines.append(f"[{label}] {c.title} | {c.license} | {c.width}×{c.height}")
        return parts, found, "\n".join(lines)

    def _picked(self, b: Brief, r: _Reply, found: Mapping[str, ImageCandidate],
                got: dict[str, tuple[ImageDraft, dict[str, str]]]) -> str:
        """Downloads what the reply declares (once each); what could not be used is told back."""
        problems = []
        for x in r.images:
            use, name = str(x.get("use", "")), str(x.get("id", ""))
            if name in got:
                continue
            c = found.get(use)
            if c is None or self.images is None or not re.fullmatch(r"[a-z0-9_-]{1,32}", name):
                problems.append(f"图片 {use} → {name} 不存在或 id 不合法")
                continue
            try:
                img = self.images.fetch(c)
            except ImageRejected as e:
                problems.append(f"图片 {use} 不能用：{e}")
                continue
            d = ImageDraft(image_id=_image_id(b.block_id, name), section_id=b.section_id,
                           alt=str(x.get("alt") or c.title)[:200], title=c.title, author=c.author, license=c.license,
                           license_url=c.license_url, source=PROVIDER_NAMES[c.provider], source_url=c.source_url,
                           width=img.width, height=img.height, data_b64=img.data_b64)
            got[name] = (d, _node_entry(name, d))
        return "；".join(problems)

    def _version(self, b: Brief, r: _Reply, used: Mapping[str, tuple[ImageDraft, dict[str, str]]]
                 ) -> tuple[BlockDraft | None, RenderCheck | None, str]:
        """The reply as a checked block: (block, check, why not)."""
        if not r.html:
            return None, None, "没有 <html>"
        node: dict[str, Any] = {"kind": "app", "id": "viz", "html": r.html}
        names = {x.get("id") for x in r.images}
        pics = [e for name, (_, e) in used.items() if name in names]
        if pics:
            node["images"] = pics
        raw = {"type": "evoui", "title": b.heading[:120] or self.title[:120], "question": (b.invisible or b.heading or self.title)[:300],
               "state": {}, "derived": {}, "body": node,
               "fallback": (r.fallback or b.body)[:MAX_FALLBACK_CHARS]}
        problems = validate_block(raw)
        if problems:
            big = TOO_BIG.format(n=MAX_APP_HTML) if len(r.html) > MAX_APP_HTML else ""
            return None, None, "；".join(problems[:6]) + big
        draft = BlockDraft(block_id=b.block_id, section_id=b.section_id, why=b.invisible[:300] or b.heading,
                           block=EvoUIBlock.model_validate(raw))
        pictures = {name: d.data_b64 for name, (d, _) in used.items() if name in names}
        check = self.checker.check_block(b.block_id, draft.block, pictures or None, r.probes)
        if not check.ok:
            from evowiki.deep.tools import check_text
            return None, None, check_text(check)[:1500]
        return draft, check, ""

    def draw(self, b: Brief) -> Drawn:
        route: VisualRoute = b.route if b.route is not None else ("app" if b.photos else "scene")
        downgrade_notes: list[str] = []
        if route == "component":
            if not self.components:
                log.warning("visual %s/%s: component route without library components; downgrading",
                            self.page_id, b.block_id)
                downgrade_notes.append("component 降级：当前无可用预制组件")
                route = "app" if b.photos else "scene"
            else:
                try:
                    drawn = self._draw(b)
                except (BudgetExceededError, RequestCancelled):
                    raise
                except (ProviderOutputError, ProviderUnavailableError, DeadlineExceeded,
                        ImagesNotSupported, ModelUnavailableError, UnsupportedReasoning) as exc:
                    log.warning("visual %s/%s: %s: %s", self.page_id, b.block_id, type(exc).__name__, exc)
                    raise VisualFailed(f"模型没有答复（{type(exc).__name__}）") from exc
                if isinstance(drawn, Drawn) and drawn.route != "component":
                    return replace(drawn, notes=(f"component 降级为 {drawn.route}：作者改写小程序", *drawn.notes))
                return drawn
        if route == "scene":
            if b.photos:
                log.warning("scene %s/%s: photos requested; downgrading to app", self.page_id, b.block_id)
                downgrade_notes.append("scene 降级为 app：需要实景照片")
            else:
                try:
                    drawn = self._scene().draw(b)
                except VisualFailed as exc:
                    log.warning("scene %s/%s: %s; drawing a program", self.page_id, b.block_id, exc)
                    downgrade_notes.append(f"scene 降级为 app：{exc}")
                else:
                    if isinstance(drawn, Drawn) and downgrade_notes:
                        return replace(drawn, notes=(*downgrade_notes, *drawn.notes))
                    return drawn
        try:
            drawn = self._draw(b)
        except (BudgetExceededError, RequestCancelled):
            raise
        except (ProviderOutputError, ProviderUnavailableError, DeadlineExceeded,
                ImagesNotSupported, ModelUnavailableError, UnsupportedReasoning) as exc:
            log.warning("visual %s/%s: %s: %s", self.page_id, b.block_id, type(exc).__name__, exc)
            raise VisualFailed(f"模型没有答复（{type(exc).__name__}）") from exc
        if isinstance(drawn, Drawn) and downgrade_notes:
            return replace(drawn, notes=(*downgrade_notes, *drawn.notes))
        return drawn

    def draw_many(self, briefs: Sequence[Brief], shown: Callable[[Brief, Drawn], None]) -> dict[str, Drawn | str]:
        """The page's pictures side by side, once its text stands: section id -> what was drawn, or why not. Fan-out inside ONE
        durable step: its threads run plain calls (model replies are logged, so a re-execution after a crash pays only for what
        was in flight) and the writer's next step sees a settled result, in any order they finished. `shown(brief, drawn)` runs
        on this thread as each one lands. A spending limit or a cancel ends the run, after what is running has returned."""
        def run() -> dict[str, Any]:
            from evowiki.llm.budget import is_constrained

            out: dict[str, Any] = {}
            if is_constrained(self.gw):
                for b in briefs:
                    try:
                        d = self.draw(b)
                    except VisualFailed as exc:
                        out[b.section_id] = str(exc)
                    else:
                        out[b.section_id] = _DRAWN.dump_python(d, mode="json")
                        shown(b, d)
                return {"drawn": out}
            stop: BaseException | None = None
            with ThreadPoolExecutor(max_workers=min(MAX_DRAWING, len(briefs)), thread_name_prefix="draw") as pool:
                # copy_context: the cancel scope and the step's charge list go along
                running = {pool.submit(contextvars.copy_context().run, self.draw, b): b for b in briefs}
                for f in as_completed(running):
                    b = running[f]
                    try:
                        d = f.result()
                    except VisualFailed as exc:
                        out[b.section_id] = str(exc)
                    except Exception as exc:  # noqa: BLE001 - raised below, once the others have returned
                        stop = stop or exc
                    else:
                        out[b.section_id] = _DRAWN.dump_python(d, mode="json")
                        shown(b, d)
            if stop is not None:
                raise stop
            return {"drawn": out}
        got = self.gw.durable_step("deep.draws", self.account, run)["drawn"]
        return {sid: v if isinstance(v, str) else _DRAWN.validate_python(v) for sid, v in got.items()}

    def _draw(self, b: Brief) -> Drawn:
        found: dict[str, ImageCandidate] = {}
        used: dict[str, tuple[ImageDraft, dict[str, str]]] = {}
        first_base = self._prompt(b)
        first = first_base
        shown: tuple[ImagePart, ...] = ()
        photo_words = ""
        if b.photos:
            parts, found, photo_words = self._candidates(b.photos[:MAX_QUERIES])
            if parts:
                shown = tuple(parts)
                first += f"\n\n图库里找到的候选（图在前面，按顺序对应方括号里的编号）：\n{photo_words}\n能用就用（在 <images> 里填对应编号），看不清就直接画。"
        msgs = [ChatMessage(role="user", text=first, parts=shown)]
        try:
            r = self._ask(msgs)
        except ImagesNotSupported:
            if not shown:
                raise
            text_first = (
                first_base
                + f"\n\n图库里找到的候选（当前模型不支持查看缩略图，仅提供文字说明）：\n{photo_words}\n"
                  "能判断适用就用（在 <images> 里填对应编号），拿不准就直接画。"
            )
            msgs = [ChatMessage(role="user", text=text_first)]
            r = self._ask(msgs)
        if r.search and not r.html:
            parts, more, words = self._candidates(r.search)
            found = {**found, **more}
            msgs += [ChatMessage(role="assistant", text=r.raw, echo=r.echo),
                     ChatMessage(role="user", parts=tuple(parts),
                                 text=(f"候选图片，方括号里是编号（按上面的顺序）：\n{words}\n选能用的，写出完整的几段（不要再写 <search>）。"
                                       if parts else "这些词没有找到能转载的图片。不用真实图片，直接画出来，写出完整的几段（不要再写 <search>）。"))]
            try:
                r = self._ask(msgs)
            except ImagesNotSupported:
                if not parts:
                    raise
                msgs[-1] = ChatMessage(
                    role="user",
                    text=(f"候选图片（当前模型不支持查看缩略图，仅提供文字说明）：\n{words}\n"
                          "能判断适用就选，拿不准就直接画，写出完整的几段（不要再写 <search>）。"),
                )
                r = self._ask(msgs)
        if r.component is not None and not r.html:
            drawn, r = self._with_component(b, msgs, r)
            if drawn is not None:
                return drawn
        problem = self._picked(b, r, found, used)
        draft, check, why = self._version(b, r, used)
        if draft is None or problem:
            msgs += [ChatMessage(role="assistant", text=r.raw, echo=r.echo),
                     ChatMessage(role="user", text=REPAIR.format(why="；".join(x for x in (why, problem) if x)))]
            r = _carried(self._ask(msgs), r)
            problem = self._picked(b, r, found, used)
            draft, check, why = self._version(b, r, used)
        if draft is None or check is None:
            raise VisualFailed(why[:400])
        notes = (problem,) if problem else ()
        return self._look_once(b, msgs, r, draft, check, found, used, notes)

    def _vision_look(self, b: Brief, parts: tuple[ImagePart, ...], prompt_text: str) -> tuple[LookStatus, str, bool]:
        """Optional read-only LOOK via explicit `vision` role when the page writer cannot accept images.
        Never discards a valid drawing: returns (look_status, review, keep)."""
        return _run_vision_look(
            self.gw,
            self.account,
            self.calls,
            page_id=self.page_id,
            block_id=b.block_id,
            language=self.language,
            prompt_version=PROMPT_VERSION,
            parts=parts,
            prompt_text=prompt_text,
            cancel=self.cancel,
        )

    def _look_once(self, b: Brief, msgs: list[ChatMessage], r: _Reply, draft: BlockDraft, check: RenderCheck,
                   found: Mapping[str, ImageCandidate], used: dict[str, tuple[ImageDraft, dict[str, str]]],
                   notes: tuple[str, ...]) -> Drawn:
        names = {x.get("id") for x in r.images}
        pictures = {name: d.data_b64 for name, (d, _) in used.items() if name in names}
        review = ""
        kept, best = draft, r
        look_status: LookStatus = "skipped_deterministic"
        cap = _look_capability(self.gw, self.account, PURPOSE)
        if cap in ("skipped_no_vision", "failed"):
            seen = BlockLook()
            look_status = cap
        else:
            seen = self.checker.look_block(b.block_id, draft.block, r.probes, pictures or None)
        if seen.shots:
            parts = tuple(ImagePart(media_type="image/jpeg", sha256=hashlib.sha256(data.encode()).hexdigest(),
                                    data_b64=data, name=name) for name, data in seen.shots)
            r2: _Reply | None = None
            via_vision = False
            vis_keep = True
            looked: list[ChatMessage] = []
            if cap == "vision":
                look_status, review, vis_keep = self._vision_look(b, parts, _vision_review_prompt(b, seen.notes))
                via_vision = True
            else:
                look_text = LOOK.format(notes="\n".join(seen.notes))
                looked = [*msgs, ChatMessage(role="assistant", text=r.raw, echo=r.echo),
                          ChatMessage(role="user", parts=parts, text=look_text)]
                try:
                    r2 = self._ask(looked)
                    look_status = "ran"
                except ImagesNotSupported:
                    r2 = None                     # a model without eyes: try explicit `vision` role if configured
                    look_status, review, vis_keep = self._vision_look(b, parts, _vision_review_prompt(b, seen.notes))
                    via_vision = True
                except (ProviderOutputError, ProviderUnavailableError, DeadlineExceeded) as exc:
                    log.warning("visual %s/%s: no revision: %s", self.page_id, b.block_id, type(exc).__name__)
                    r2 = None                     # a version already passed: it stands
                    look_status = "failed"
            if via_vision:
                if look_status == "ran" and not vis_keep and review:
                    revise_msgs = [
                        *msgs,
                        ChatMessage(role="assistant", text=r.raw, echo=r.echo),
                        ChatMessage(role="user", text=VISION_REVISE.format(review=review)),
                    ]
                    try:
                        rev = self._ask(revise_msgs)
                    except (ProviderOutputError, ProviderUnavailableError, DeadlineExceeded,
                            ImagesNotSupported, ModelUnavailableError, UnsupportedReasoning) as exc:
                        log.warning("visual %s/%s: vision-guided revision failed: %s",
                                    self.page_id, b.block_id, type(exc).__name__)
                    else:
                        if not (rev.keep and not rev.html):
                            rev = _carried(rev, r)
                            problem = self._picked(b, rev, found, used)
                            d2, c2, why = self._version(b, rev, used)
                            if d2 is not None and c2 is not None and not problem:
                                kept, check, best = d2, c2, rev
                            else:
                                log.warning("visual %s/%s: vision-guided revision dropped: %s",
                                            self.page_id, b.block_id, why or problem)
            else:
                if r2 is not None and r2.keep and not r2.html:
                    review = r2.review or review
                    r2 = None                     # the model looked and is content: nothing to repair
                if r2 is not None:
                    r2 = _carried(r2, r)
                    review = r2.review
                    problem = self._picked(b, r2, found, used)
                    d2, c2, why = self._version(b, r2, used)
                    if d2 is None or problem:              # the revision goes back once, like the first version
                        # the whole conversation: a reply's thinking is bound to what came before it
                        try:
                            r3 = self._ask([*looked, ChatMessage(role="assistant", text=r2.raw, echo=r2.echo),
                                            ChatMessage(role="user", text=REPAIR.format(why="；".join(x for x in (why, problem) if x)))])
                        except (ProviderOutputError, ProviderUnavailableError, DeadlineExceeded) as exc:
                            log.warning("visual %s/%s: no repair: %s", self.page_id, b.block_id, type(exc).__name__)
                        else:
                            problem = self._picked(b, r3, found, used)
                            d2, c2, why = self._version(b, r3, used)
                            r2 = _carried(r3, r2)
                    if d2 is not None and c2 is not None and not problem:
                        kept, check, best = d2, c2, r2
                    else:                                  # what passed stands; the writer has nothing to do about it
                        log.warning("visual %s/%s: the revision is dropped: %s", self.page_id, b.block_id, why or problem)
        names = {x.get("id") for x in best.images}
        return Drawn(block=kept, images=tuple(d for name, (d, _) in used.items() if name in names), check=check,
                     design=best.design, review=review, notes=(*notes, *seen.notes), conflict=best.conflict,
                     route="app", look_status=look_status)
