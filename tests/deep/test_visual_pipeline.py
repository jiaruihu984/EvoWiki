"""Card B2 regression tests: F-02, F-03, F-27, F-18 across VisualStep and SceneStep."""

from __future__ import annotations

import base64
import json
from dataclasses import dataclass, field
from typing import Any

import pytest

from evowiki.deep.contracts import BlockLook, RenderCheck
from evowiki.deep.evoui.contracts import EvoUIBlock
from evowiki.deep.images import ImageCandidate, PreparedImage
from evowiki.deep.scene import SceneStep
from evowiki.deep.visual import LOOK_PURPOSE, Brief, Drawn, VisualFailed, VisualStep
from evowiki.llm.chat import ChatTurn, ImagePart, ImagesNotSupported
from evowiki.llm.models import ModelRef
from evowiki.llm.usage import Account, ModelUnavailableError
from evowiki.llm.usage_control import UnsupportedReasoning

BRIEF = Brief(
    block_id="b1",
    section_id="s1",
    heading="波动",
    body="振幅变化时曲线高度变化。",
    invisible="振幅如何改变曲线",
    draw="一条可调振幅的曲线",
    touch="拖动振幅滑块",
)

APP_HTML = (
    "<svg viewBox='0 0 100 40'><circle id='a' cx='20' cy='20' r='10'/></svg>"
    "<script>evowiki.ready()</script>"
)
APP_HTML_REVISED = APP_HTML.replace("r='10'", "r='18'")


def app_reply(html: str = APP_HTML, extra: str = "") -> str:
    return (
        f"<design>小程序</design><html>{html}</html>"
        f"<probes>[{{\"target\":\"#a\",\"action\":\"click\",\"see\":\"变色\"}}]</probes>"
        f"<fallback>文字版</fallback>{extra}"
    )


SCENE_OK = (
    '<design>初版曲线</design>'
    '<block title="振幅" question="振幅怎么变">'
    '{@state a = 1}<box><slider bind="a" min=1 max=5 step=1 label="a" /><text>{a}</text></box>'
    '</block><fallback>文字说明</fallback>'
)
SCENE_REVISED = (
    '<design>修订曲线</design>'
    '<block title="振幅修订" question="振幅怎么变">'
    '{@state a = 2}<box><slider bind="a" min=1 max=8 step=1 label="振幅" /><text>{a}</text></box>'
    '</block><fallback>文字说明</fallback>'
)


class _Gallery:
    def __init__(self) -> None:
        self.hit = ImageCandidate(
            provider="commons",
            title="Mitosis cell",
            license="CC BY 4.0",
            author="Bio",
            source_url="https://commons.example/mitosis",
            file_url="https://upload.wikimedia.org/x/mitosis.jpg",
        )

    def search(self, query: str, limit: int) -> list[ImageCandidate]:
        return [self.hit]

    def thumbnail(self, c: ImageCandidate) -> PreparedImage:
        return PreparedImage(data=b"thumb-bytes", width=32, height=24)

    def fetch(self, c: ImageCandidate) -> PreparedImage:
        return PreparedImage(data=b"full-bytes", width=320, height=240)


class _Checker:
    def __init__(self, *, shots: tuple[tuple[str, str], ...] = (), fail_html: str | None = None,
                 fail_from: int | None = None) -> None:
        self._shots = shots
        self._fail_html = fail_html
        self._fail_from = fail_from
        self.check_calls = 0
        self.look_calls = 0
        self.look_interactive_calls = 0

    def check_block(self, block_id: str, block: EvoUIBlock, images: Any = None, touch: Any = ()) -> RenderCheck:
        self.check_calls += 1
        if self._fail_from is not None and self.check_calls >= self._fail_from:
            return RenderCheck(interactive_id=block_id, ok=False, detail="修订渲染失败")
        html = block.body.get("html", "") if isinstance(block.body, dict) else ""
        if self._fail_html and self._fail_html in html:
            return RenderCheck(interactive_id=block_id, ok=False, detail="HTML 有误")
        return RenderCheck(interactive_id=block_id, ok=True)

    def check(self, d: Any) -> RenderCheck:
        return RenderCheck(interactive_id=d.interactive_id, ok=True)

    def look_interactive(self, d: Any) -> BlockLook:
        self.look_interactive_calls += 1
        return BlockLook(shots=self._shots)

    def look_block(self, block_id: str, block: EvoUIBlock, probes: Any, images: Any = None) -> BlockLook:
        self.look_calls += 1
        return BlockLook(shots=self._shots, notes=("操作 1：画面变了",))


class _FakeTiers:
    def __init__(self, picks: dict[tuple[str, str], str | None]) -> None:
        self._picks = picks

    def model_pick(self, account: Account) -> tuple[str | None, str | None]:
        return self._picks.get((account.user_id, account.group)), None


class _FakeUsage:
    def __init__(self, picks: dict[tuple[str, str], str | None]) -> None:
        self.tiers = _FakeTiers(picks)
        self.model_configs: dict[str, Any] = {}


@dataclass
class _Gateway:
    answers: list[Any]
    primary_ref: ModelRef = field(default_factory=lambda: ModelRef(provider="deepseek", model="deepseek-chat"))
    picks: dict[tuple[str, str], str | None] | None = None
    vision_ref: ModelRef | Exception | None = None
    reject_primary_images: bool = True
    requests: list[tuple[Any, Any]] | None = None

    def __post_init__(self) -> None:
        self.requests = []
        self._usage = _FakeUsage(self.picks or {})

    def route_ref(self, role: str, account: Account | None, purpose: str) -> ModelRef:
        if account is not None and account.group == "vision":
            if isinstance(self.vision_ref, Exception):
                raise self.vision_ref
            if self.vision_ref is None:
                raise ModelUnavailableError("vision not configured")
            return self.vision_ref
        return self.primary_ref

    def converse(self, role: str, request: Any, *, account: Any = None) -> tuple[ChatTurn, Any]:
        assert self.requests is not None
        self.requests.append((request, account))
        is_vision = account is not None and account.group == "vision"
        has_images = any(isinstance(p, ImagePart) for m in request.messages for p in m.parts)
        if not is_vision and self.reject_primary_images and has_images:
            raise ImagesNotSupported("deepseek text-only")
        ans = self.answers.pop(0)
        if isinstance(ans, Exception):
            raise ans
        return ChatTurn(text=ans), object()

    def durable_step(self, name: str, account: Any, run: Any) -> Any:
        return json.loads(json.dumps({**run(), "charged": 0.0}))


def _shot() -> tuple[tuple[str, str], ...]:
    return (("刚打开", base64.b64encode(b"fake-jpg").decode()),)


# ---------------------------------------------------------------------------
# Text-only page writer with photo candidates & draw() exception safety
# ---------------------------------------------------------------------------

def test_f02_text_only_page_writer_degrades_photo_candidates_to_text_only_and_draws():
    gw = _Gateway([app_reply()])
    checker = _Checker(shots=_shot())
    step = VisualStep(
        gw=gw,
        account=Account(user_id="u1", group="page"),
        checker=checker,
        images=_Gallery(),
        page_id="p1",
        title="细胞分裂",
        goal="理解分裂过程",
        known="入门",
    )
    b = Brief(**{**BRIEF.__dict__, "photos": ("细胞分裂",), "route": "app"})
    results = step.draw_many([b], lambda _b, _d: None)
    drawn = results["s1"]
    assert isinstance(drawn, Drawn)
    assert drawn.block is not None and drawn.block.block.body["kind"] == "app"
    # Second request succeeded with text-only descriptions (no ImagePart).
    assert gw.requests is not None
    last_req, _ = gw.requests[-1]
    assert not any(isinstance(p, ImagePart) for m in last_req.messages for p in m.parts)
    assert "Mitosis cell" in last_req.messages[0].text


def test_f02_text_only_page_writer_degrades_search_thumbnails_to_text_only():
    gw = _Gateway([
        '<design>找图</design><search>["细胞分裂"]</search>',
        app_reply(),
    ])
    checker = _Checker(shots=_shot())
    step = VisualStep(
        gw=gw,
        account=Account(user_id="u1", group="page"),
        checker=checker,
        images=_Gallery(),
        page_id="p1",
        title="细胞分裂",
        goal="理解分裂过程",
        known="入门",
    )
    b = Brief(**{**BRIEF.__dict__, "route": "app"})
    drawn = step.draw(b)
    assert drawn.block is not None and drawn.block.block.body["kind"] == "app"
    assert gw.requests is not None
    last_req, _ = gw.requests[-1]
    assert not any(isinstance(p, ImagePart) for m in last_req.messages for p in m.parts)
    assert "Mitosis cell" in last_req.messages[-2].text


@pytest.mark.parametrize(
    "exc",
    [
        ImagesNotSupported("no images"),
        ModelUnavailableError("model down"),
        UnsupportedReasoning("bad effort"),
    ],
)
def test_f02_draw_converts_model_errors_to_visual_failed_so_draw_many_survives(exc: Exception):
    b_fail = Brief(**{**BRIEF.__dict__, "block_id": "b1", "section_id": "s1", "route": "app"})
    b_ok = Brief(**{**BRIEF.__dict__, "block_id": "b2", "section_id": "s2", "route": "app"})

    class _PerBriefGateway(_Gateway):
        def converse(self, role: str, request: Any, *, account: Any = None) -> tuple[ChatTurn, Any]:
            assert self.requests is not None
            self.requests.append((request, account))
            if "FAIL_MARKER" in request.messages[0].text:
                raise exc
            return ChatTurn(text=app_reply()), object()

    b_fail = Brief(**{**b_fail.__dict__, "heading": "FAIL_MARKER"})
    gw = _PerBriefGateway([])
    step = VisualStep(
        gw=gw,
        account=Account(user_id="u1", group="page"),
        checker=_Checker(),
        images=None,
        page_id="p1",
        title="波",
        goal="理解波",
        known="入门",
    )
    with pytest.raises(VisualFailed):
        step.draw(b_fail)
    out = step.draw_many([b_fail, b_ok], lambda _b, _d: None)
    assert isinstance(out["s1"], str) and out["s1"]
    assert isinstance(out["s2"], Drawn)


# ---------------------------------------------------------------------------
# SceneStep _explicit_vision_routable inside try/except preserves draft
# ---------------------------------------------------------------------------

def test_f03_scene_bad_vision_reasoning_sets_look_failed_and_preserves_draft():
    gw = _Gateway(
        [SCENE_OK],
        picks={("u1", "vision"): "openai/gpt-5.4"},
        vision_ref=UnsupportedReasoning("gpt-5.4 rejects reasoning=low"),
    )
    checker = _Checker(shots=_shot())
    step = SceneStep(
        gw=gw,
        account=Account(user_id="u1", group="page"),
        checker=checker,
        page_id="p1",
        title="波",
        goal="理解波",
        known="入门",
    )
    drawn = step.draw(BRIEF)
    assert drawn.route == "scene"
    assert drawn.look_status == "failed"
    assert drawn.block is not None and drawn.design == "初版曲线"


def test_f03_scene_runtime_images_not_supported_catches_vision_route_unsupported_reasoning():
    """Even when primary LOOK is attempted at runtime (e.g. gw without route_ref pre-check),
    UnsupportedReasoning from _explicit_vision_routable must not escape SceneStep.draw."""

    class _NoRouteRefGw:
        def __init__(self) -> None:
            self.calls = 0

        def converse(self, role: str, request: Any, *, account: Any = None) -> tuple[ChatTurn, Any]:
            self.calls += 1
            if any(isinstance(p, ImagePart) for m in request.messages for p in m.parts):
                raise ImagesNotSupported("primary text-only")
            return ChatTurn(text=SCENE_OK), object()

        def route_ref(self, role: str, account: Account | None, purpose: str) -> ModelRef:
            if account is not None and account.group == "vision":
                raise UnsupportedReasoning("bad vision reasoning")
            # Claims vision on primary so pre-check lets runtime ImagesNotSupported path execute
            return ModelRef(provider="openai", model="gpt-5.2")

    gw = _NoRouteRefGw()
    step = SceneStep(
        gw=gw,  # type: ignore[arg-type]
        account=Account(user_id="u1", group="page"),
        checker=_Checker(shots=_shot()),
        page_id="p1",
        title="波",
        goal="理解波",
        known="入门",
    )
    drawn = step.draw(BRIEF)
    assert drawn.route == "scene"
    assert drawn.look_status == "failed"
    assert drawn.block is not None and drawn.design == "初版曲线"


# ---------------------------------------------------------------------------
# Skip look_block (0 screenshots!) when neither primary nor vision sees
# ---------------------------------------------------------------------------

def test_f27_visual_app_skips_look_block_when_no_vision_available():
    gw = _Gateway([app_reply()], picks={})
    checker = _Checker(shots=_shot())
    step = VisualStep(
        gw=gw,
        account=Account(user_id="u1", group="page"),
        checker=checker,
        images=None,
        page_id="p1",
        title="波",
        goal="理解波",
        known="入门",
    )
    drawn = step.draw(Brief(**{**BRIEF.__dict__, "route": "app"}))
    assert drawn.route == "app"
    assert drawn.look_status == "skipped_no_vision"
    assert checker.look_calls == 0
    assert len(gw.requests or []) == 1


def test_f27_scene_skips_look_block_when_no_vision_available():
    gw = _Gateway([SCENE_OK], picks={})
    checker = _Checker(shots=_shot())
    step = SceneStep(
        gw=gw,
        account=Account(user_id="u1", group="page"),
        checker=checker,
        page_id="p1",
        title="波",
        goal="理解波",
        known="入门",
    )
    drawn = step.draw(BRIEF)
    assert drawn.route == "scene"
    assert drawn.look_status == "skipped_no_vision"
    assert checker.look_calls == 0
    assert len(gw.requests or []) == 1


def test_f27_component_skips_look_interactive_when_no_vision_available():
    from tests.deep.fakes import component

    comp = component("walk")
    gw = _Gateway(['<design>预制组件</design><component>{"id":"walk"}</component>'], picks={})
    checker = _Checker(shots=_shot())
    step = VisualStep(
        gw=gw,
        account=Account(user_id="u1", group="page"),
        checker=checker,
        images=None,
        page_id="p1",
        title="波",
        goal="理解波",
        known="入门",
        components={comp.component_id: comp},
    )
    drawn = step.draw(Brief(**{**BRIEF.__dict__, "route": "component"}))
    assert drawn.route == "component"
    assert drawn.look_status == "skipped_deterministic"
    assert checker.look_interactive_calls == 0
    assert len(gw.requests or []) == 1

    # Even when LOOK is forced for a component, missing vision still skips look_interactive cleanly.
    gw2 = _Gateway(['<design>预制组件</design><component>{"id":"walk"}</component>'], picks={})
    step2 = VisualStep(
        gw=gw2,
        account=Account(user_id="u1", group="page"),
        checker=checker,
        images=None,
        page_id="p1",
        title="波",
        goal="理解波",
        known="入门",
        components={comp.component_id: comp},
        look_components=True,
    )
    drawn2 = step2.draw(Brief(**{**BRIEF.__dict__, "route": "component"}))
    assert drawn2.route == "component"
    assert drawn2.look_status == "skipped_no_vision"
    assert checker.look_interactive_calls == 0


# ---------------------------------------------------------------------------
# Explicit vision read-only review + 1-pass revision by text page writer
# ---------------------------------------------------------------------------

def test_f18_visual_explicit_vision_review_feeds_back_to_text_writer_and_adopts_valid_revision():
    gw = _Gateway(
        [
            app_reply(APP_HTML),
            "<review>圆太小且看不清，请把圆半径从 10 增大到 18</review>",
            app_reply(APP_HTML_REVISED),
        ],
        picks={("u1", "vision"): "openai/gpt-5.2"},
        vision_ref=ModelRef(provider="openai", model="gpt-5.2"),
    )
    checker = _Checker(shots=_shot())
    step = VisualStep(
        gw=gw,
        account=Account(user_id="u1", group="page"),
        checker=checker,
        images=None,
        page_id="p1",
        title="波",
        goal="理解波",
        known="入门",
    )
    drawn = step.draw(Brief(**{**BRIEF.__dict__, "route": "app"}))
    assert drawn.route == "app"
    assert drawn.look_status == "ran"
    assert drawn.review == "圆太小且看不清，请把圆半径从 10 增大到 18"
    assert drawn.block is not None and "r='18'" in drawn.block.block.body["html"]

    assert gw.requests is not None and len(gw.requests) == 3
    vis_req, vis_acct = gw.requests[1]
    assert vis_req.purpose == LOOK_PURPOSE
    assert vis_acct == Account(user_id="u1", group="vision")
    # Vision gets read-only review prompt (not asking it to write HTML/code)
    assert "不编写" in vis_req.system or "不要编写" in vis_req.messages[0].text
    assert "输出修改后的完整几段" not in vis_req.messages[0].text

    rev_req, rev_acct = gw.requests[2]
    assert rev_acct == Account(user_id="u1", group="page")
    assert not any(isinstance(p, ImagePart) for m in rev_req.messages for p in m.parts)
    assert "请把圆半径从 10 增大到 18" in rev_req.messages[-2].text


def test_f18_visual_explicit_vision_revision_failure_preserves_original_valid_draft():
    gw = _Gateway(
        [
            app_reply(APP_HTML),
            "<review>标签太小，放大字体</review>",
            app_reply("BROKEN_HTML"),
        ],
        picks={("u1", "vision"): "openai/gpt-5.2"},
        vision_ref=ModelRef(provider="openai", model="gpt-5.2"),
    )
    checker = _Checker(shots=_shot(), fail_html="BROKEN_HTML")
    step = VisualStep(
        gw=gw,
        account=Account(user_id="u1", group="page"),
        checker=checker,
        images=None,
        page_id="p1",
        title="波",
        goal="理解波",
        known="入门",
    )
    drawn = step.draw(Brief(**{**BRIEF.__dict__, "route": "app"}))
    assert drawn.look_status == "ran"
    assert drawn.review == "标签太小，放大字体"
    assert drawn.block is not None and drawn.block.block.body["html"] == APP_HTML
    assert gw.requests is not None and len(gw.requests) == 3


def test_f18_visual_explicit_vision_keep_makes_no_revision_call():
    gw = _Gateway(
        [
            app_reply(APP_HTML),
            "<review>很清晰</review><keep/>",
        ],
        picks={("u1", "vision"): "openai/gpt-5.2"},
        vision_ref=ModelRef(provider="openai", model="gpt-5.2"),
    )
    checker = _Checker(shots=_shot())
    step = VisualStep(
        gw=gw,
        account=Account(user_id="u1", group="page"),
        checker=checker,
        images=None,
        page_id="p1",
        title="波",
        goal="理解波",
        known="入门",
    )
    drawn = step.draw(Brief(**{**BRIEF.__dict__, "route": "app"}))
    assert drawn.look_status == "ran"
    assert drawn.review == "很清晰"
    assert gw.requests is not None and len(gw.requests) == 2


def test_f18_scene_explicit_vision_review_feeds_back_to_text_writer_and_adopts_valid_revision():
    gw = _Gateway(
        [
            SCENE_OK,
            "<review>滑块标签不够明确，请把 label 改为振幅</review>",
            SCENE_REVISED,
        ],
        picks={("u1", "vision"): "openai/gpt-5.2"},
        vision_ref=ModelRef(provider="openai", model="gpt-5.2"),
    )
    checker = _Checker(shots=_shot())
    step = SceneStep(
        gw=gw,
        account=Account(user_id="u1", group="page"),
        checker=checker,
        page_id="p1",
        title="波",
        goal="理解波",
        known="入门",
    )
    drawn = step.draw(BRIEF)
    assert drawn.route == "scene"
    assert drawn.look_status == "ran"
    assert drawn.review == "滑块标签不够明确，请把 label 改为振幅"
    assert drawn.design == "修订曲线"
    assert drawn.block is not None and drawn.block.block.title == "振幅修订"

    assert gw.requests is not None and len(gw.requests) == 3
    vis_req, vis_acct = gw.requests[1]
    assert vis_req.purpose == LOOK_PURPOSE
    assert vis_acct == Account(user_id="u1", group="vision")
    assert "输出修改后的完整几段" not in vis_req.messages[0].text

    rev_req, rev_acct = gw.requests[2]
    assert rev_acct == Account(user_id="u1", group="page")
    assert not any(isinstance(p, ImagePart) for m in rev_req.messages for p in m.parts)
    assert "请把 label 改为振幅" in rev_req.messages[-2].text


def test_f18_scene_explicit_vision_revision_failure_preserves_original_valid_draft():
    gw = _Gateway(
        [
            SCENE_OK,
            "<review>加大字号</review>",
            "<block title='坏'><unknown-tag/></block>",
        ],
        picks={("u1", "vision"): "openai/gpt-5.2"},
        vision_ref=ModelRef(provider="openai", model="gpt-5.2"),
    )
    checker = _Checker(shots=_shot())
    step = SceneStep(
        gw=gw,
        account=Account(user_id="u1", group="page"),
        checker=checker,
        page_id="p1",
        title="波",
        goal="理解波",
        known="入门",
    )
    drawn = step.draw(BRIEF)
    assert drawn.route == "scene"
    assert drawn.look_status == "ran"
    assert drawn.review == "加大字号"
    assert drawn.design == "初版曲线"
    assert drawn.block is not None and drawn.block.block.title == "振幅"
    assert gw.requests is not None and len(gw.requests) == 3
