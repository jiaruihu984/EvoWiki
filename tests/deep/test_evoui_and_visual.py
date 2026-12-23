"""G4.4a tests: EvoUI drawing NaN/Infinity/negative attribute guard (live Chromium),
write_block XOR (block vs markup), and draw_visual routes + explicit optional LOOK."""

from __future__ import annotations

import base64
from dataclasses import dataclass
from typing import Any

import pytest
from pydantic import ValidationError

from evowiki.agent.tools import ToolContext
from evowiki.deep.contracts import BlockLook, RenderCheck
from evowiki.deep.evoui.contracts import EvoUIBlock
from evowiki.deep.evoui.markup import compile_markup
from evowiki.deep.render import PlaywrightChecker
from evowiki.deep.tools import Workspace, WriteBlockArgs, WriteBlockTool
from evowiki.deep.visual import LOOK_PURPOSE, Brief, VisualFailed, VisualStep
from evowiki.goals.contracts import OutlineSection, PageOutline
from evowiki.goals.fold import Page, states_for
from evowiki.llm.chat import ChatTurn, ImagesNotSupported
from evowiki.llm.models import ModelRef
from evowiki.llm.usage import Account, ModelUnavailableError


@pytest.fixture(scope="module")
def checker():
    try:
        from playwright.sync_api import sync_playwright

        with sync_playwright() as pw:
            pw.chromium.launch(headless=True).close()
    except Exception as exc:  # noqa: BLE001
        pytest.skip(f"chromium not available ({type(exc).__name__})")
    return PlaywrightChecker()


def _make_svg_block(markup: str, *, title: str = "绘图", question: str = "看变化") -> EvoUIBlock:
    data = compile_markup(markup, title=title, question=question, fallback="文字说明")
    return EvoUIBlock.model_validate(data)


# ---------------------------------------------------------------------------
# 1. Live Chromium Playwright tests for EvoUI drawing attrOut guards
# ---------------------------------------------------------------------------

def test_evoui_svg_missing_prop_nan_radius_renders_without_console_error(checker: PlaywrightChecker):
    """Reproduces real NaN bug: `r={4 + p.w * s}` where `p.w` is undefined."""
    markup = """{@state s = 2}{@state pts = [{"x": 10, "y": 20}, {"x": 30, "y": 40}]}
<box>
  <slider bind="s" min=0 max=5 step=1 label="系数" />
  <svg viewBox="0 0 100 60">
    {#each pts as p}
      <circle cx={p.x + s * 2} cy={p.y} r={4 + p.w * s} fill="blue" />
    {/each}
  </svg>
</box>"""
    block = _make_svg_block(markup)
    res = checker.check_block("g44-nan-prop", block)
    assert res.ok, res
    assert res.console_errors == (), res.console_errors
    assert res.page_errors == (), res.page_errors


def test_evoui_svg_div_zero_nan_infinity_and_negative_length_guarded(checker: PlaywrightChecker):
    """Covers s/s (NaN), 1/s (Infinity), 2-s (negative), and static negative/finite attrs."""
    markup = """{@state s = 0}
<box>
  <slider bind="s" min=0 max=4 step=1 label="参数 s" />
  <svg viewBox="0 0 120 60">
    <circle cx={20 + s * 5} cy=30 r={s / s} fill="blue" />
    <circle cx={50 + s * 5} cy=30 r={1 / s} fill="blue" />
    <circle cx={80 + s * 5} cy=30 r={2 - s} fill="blue" />
    <rect x=5 y=5 width={-5} height={s + 4} fill="gray" />
  </svg>
</box>"""
    block = _make_svg_block(markup)
    res = checker.check_block("g44-edge-nums", block)
    assert res.ok, res
    assert res.console_errors == (), res.console_errors
    assert res.page_errors == (), res.page_errors


def test_evoui_svg_reactive_finite_radius_and_attr_dom_values(checker: PlaywrightChecker):
    """Verify DOM attributes directly in Chromium: NaN/Infinity omitted, negative clamped to 0, finite kept."""
    from playwright.sync_api import sync_playwright

    from evowiki.deep.evoui import JS_PATH

    markup = """{@state s = 0}
<box>
  <slider bind="s" min=0 max=4 step=1 label="s" />
  <svg viewBox="0 0 120 60">
    <circle cx=20 cy=30 r={s / s} fill="blue" />
    <circle cx=50 cy=30 r={1 / s} fill="blue" />
    <circle cx=80 cy=30 r={2 - s} fill="blue" />
    <circle cx=100 cy=30 r={6 + s * 2} fill="blue" />
  </svg>
</box>"""
    block = _make_svg_block(markup).model_dump(mode="json")
    errors: list[str] = []
    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True)
        page = browser.new_page()
        page.on("console", lambda m: errors.append(m.text) if m.type == "error" else None)
        page.on("pageerror", lambda e: errors.append(str(e)))
        page.set_content("<!doctype html><meta charset=utf-8><div id=m></div>")
        page.add_script_tag(content=JS_PATH.read_text(encoding="utf-8"))
        page.evaluate("b => EvoUI.render(b, document.getElementById('m'))", block)

        # s = 0: c0 -> NaN (omitted), c1 -> Infinity (omitted), c2 -> 2, c3 -> 6
        radii_s0 = page.evaluate(
            "Array.from(document.querySelectorAll('svg circle')).map(c => c.getAttribute('r'))"
        )
        assert radii_s0 == [None, None, "2", "6"]

        # Change slider to s = 4: c0 -> 1, c1 -> 0.25, c2 -> -2 clamped to 0, c3 -> 14
        page.locator("input[type=range]").fill("4")
        page.locator("input[type=range]").dispatch_event("input")
        radii_s4 = page.evaluate(
            "Array.from(document.querySelectorAll('svg circle')).map(c => c.getAttribute('r'))"
        )
        assert radii_s4 == ["1", "0.25", "0", "14"]
        browser.close()
    assert errors == [], errors


# ---------------------------------------------------------------------------
# 2. write_block XOR tests (block vs markup)
# ---------------------------------------------------------------------------

class _StubBlockChecker:
    def __init__(self, *, ok: bool = True, detail: str = "") -> None:
        self.ok = ok
        self.detail = detail
        self.seen_ids: list[str] = []

    def check_block(self, block_id: str, block: EvoUIBlock, images: Any = None, touch: Any = ()) -> RenderCheck:
        self.seen_ids.append(block_id)
        return RenderCheck(interactive_id=block_id, ok=self.ok, detail=self.detail)

    def look_block(self, *args: Any, **kwargs: Any) -> BlockLook:
        return BlockLook()


def _workspace() -> Workspace:
    outline = PageOutline(
        page_id="p1",
        title="函数图像",
        goal="理解图像变化",
        concepts=("c1",),
        targets=("c1",),
        sections=(OutlineSection(id="s1", heading="斜率", role="explain"),),
    )
    page = Page(outline=outline, states=states_for(outline, {}))
    ws = Workspace(page)
    ws.plan = object()  # type: ignore[assignment]
    return ws


def test_write_block_args_xor_rejects_both_and_neither():
    with pytest.raises(ValidationError):
        WriteBlockArgs(block_id="b1", section_id="s1", why="图解")

    with pytest.raises(ValidationError):
        WriteBlockArgs(
            block_id="b1",
            section_id="s1",
            why="图解",
            block={"type": "evoui"},
            markup="<box><text>hi</text></box>",
        )


def test_write_block_markup_compiles_validates_and_checks():
    ws = _workspace()
    chk = _StubBlockChecker(ok=True)
    tool = WriteBlockTool(ws, chk)  # type: ignore[arg-type]

    res = tool.run(
        {
            "block_id": "b1",
            "section_id": "s1",
            "why": "看清变化",
            "title": "线性变化",
            "question": "滑块如何影响点位？",
            "fallback": "文字回退",
            "markup": '{@state x = 1}<box><slider bind="x" min=0 max=5 step=1 label="x" /><text>{x}</text></box>',
        },
        ToolContext(user_id="u1", session_id="sess1"),
    )
    assert res.error is None, res.content
    assert "b1" in ws.blocks
    assert chk.seen_ids == ["b1"]
    assert ws.blocks["b1"].block.title == "线性变化"


def test_write_block_invalid_markup_returns_draft_error():
    ws = _workspace()
    chk = _StubBlockChecker(ok=True)
    tool = WriteBlockTool(ws, chk)  # type: ignore[arg-type]

    res = tool.run(
        {
            "block_id": "b1",
            "section_id": "s1",
            "why": "看清变化",
            "markup": "<unknown-tag-xyz />",
        },
        ToolContext(user_id="u1", session_id="sess1"),
    )
    assert res.error is not None and "标记编译失败" in res.error
    assert "b1" not in ws.blocks
    assert chk.seen_ids == []


def test_write_block_raw_block_still_works():
    ws = _workspace()
    chk = _StubBlockChecker(ok=True)
    tool = WriteBlockTool(ws, chk)  # type: ignore[arg-type]

    raw = compile_markup(
        '{@state x = 1}<box><slider bind="x" min=0 max=5 step=1 label="x" /><text>{x}</text></box>',
        title="原生块",
        question="q",
        fallback="fb",
    )
    res = tool.run(
        {"block_id": "b1", "section_id": "s1", "why": "原生", "block": raw},
        ToolContext(user_id="u1", session_id="sess1"),
    )
    assert res.error is None, res.content
    assert "b1" in ws.blocks
    assert chk.seen_ids == ["b1"]


# ---------------------------------------------------------------------------
# 3. draw_visual routes & explicit optional LOOK tests
# ---------------------------------------------------------------------------

class _FakeEyes:
    def __init__(self, *, shots: tuple[tuple[str, str], ...] = ()) -> None:
        self._shots = shots
        self.look_calls = 0

    def check_block(self, block_id: str, block: EvoUIBlock, images: Any = None, touch: Any = ()) -> RenderCheck:
        return RenderCheck(interactive_id=block_id, ok=True)

    def check(self, d: Any) -> RenderCheck:
        return RenderCheck(interactive_id=d.interactive_id, ok=True)

    def look_interactive(self, d: Any) -> BlockLook:
        self.look_calls += 1
        return BlockLook(shots=self._shots)

    def look_block(self, block_id: str, block: EvoUIBlock, probes: Any, images: Any = None) -> BlockLook:
        self.look_calls += 1
        return BlockLook(shots=self._shots, notes=("检查完成",))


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
class _ScriptedGateway:
    answers: list[Any]
    picks: dict[tuple[str, str], str | None] | None = None
    vision_ref: ModelRef | None = None
    requests: list[tuple[Any, Any]] | None = None

    def __post_init__(self) -> None:
        self.requests = []
        self._usage = _FakeUsage(self.picks or {})

    def route_ref(self, role: str, account: Account | None, purpose: str) -> ModelRef:
        if account is not None and account.group == "vision":
            if self.vision_ref is None:
                raise ModelUnavailableError("vision not configured")
            return self.vision_ref
        return ModelRef(provider="deepseek", model="deepseek-chat")

    def converse(self, role: str, request: Any, *, account: Any = None) -> tuple[ChatTurn, Any]:
        assert self.requests is not None
        self.requests.append((request, account))
        ans = self.answers.pop(0)
        if isinstance(ans, Exception):
            raise ans
        return ChatTurn(text=ans), object()


BRIEF = Brief(
    block_id="b1",
    section_id="s1",
    heading="波动",
    body="振幅变化时曲线高度变化。",
    invisible="振幅如何改变曲线",
    draw="一条可调振幅的曲线",
    touch="拖动振幅滑块",
)

SCENE_OK = (
    '<design>曲线图</design>'
    '<block title="振幅" question="振幅怎么变">'
    '{@state a = 1}<box><slider bind="a" min=1 max=5 step=1 label="a" /><text>{a}</text></box>'
    '</block><fallback>文字说明</fallback>'
)

APP_OK = (
    "<design>小程序</design>"
    "<html><svg viewBox='0 0 100 40'><circle id='a' cx='20' cy='20' r='10'/></svg>"
    "<script>evowiki.ready()</script></html>"
    "<probes>[{\"target\":\"#a\",\"action\":\"click\",\"see\":\"变色\"}]</probes>"
    "<fallback>文字版</fallback>"
)


def test_scene_clean_deterministic_check_skips_look():
    eyes = _FakeEyes(shots=(("刚打开", base64.b64encode(b"img").decode()),))
    gw = _ScriptedGateway([SCENE_OK])
    step = VisualStep(gw=gw, account=Account(user_id="u1", group="page"), checker=eyes, images=None,  # type: ignore[arg-type]
                      page_id="p1", title="波", goal="理解波", known="入门")
    drawn = step.draw(BRIEF)
    assert drawn.route == "scene"
    assert drawn.look_status == "skipped_deterministic"
    assert eyes.look_calls == 0
    assert len(gw.requests or []) == 1


def test_app_text_only_without_explicit_vision_marks_skipped_no_vision_with_zero_extra_calls(
    monkeypatch: pytest.MonkeyPatch,
):
    class _NoScene:
        def draw(self, b: Any) -> Any:
            raise VisualFailed("force app")

    monkeypatch.setattr(VisualStep, "_scene", lambda self: _NoScene())
    eyes = _FakeEyes(shots=(("刚打开", base64.b64encode(b"img").decode()),))
    gw = _ScriptedGateway([APP_OK], picks={})
    step = VisualStep(gw=gw, account=Account(user_id="u1", group="page"), checker=eyes, images=None,  # type: ignore[arg-type]
                      page_id="p1", title="波", goal="理解波", known="入门")
    drawn = step.draw(BRIEF)
    assert drawn.route == "app"
    assert drawn.look_status == "skipped_no_vision"
    # primary is text-only and no explicit vision is configured -> 0 screenshots and 0 extra calls!
    assert eyes.look_calls == 0
    assert len(gw.requests or []) == 1


def test_app_text_only_with_explicit_vision_runs_look_billed_to_vision_role(
    monkeypatch: pytest.MonkeyPatch,
):
    class _NoScene:
        def draw(self, b: Any) -> Any:
            raise VisualFailed("force app")

    monkeypatch.setattr(VisualStep, "_scene", lambda self: _NoScene())
    eyes = _FakeEyes(shots=(("刚打开", base64.b64encode(b"img").decode()),))
    gw = _ScriptedGateway(
        [APP_OK, "<review>布局清楚</review><keep/>"],
        picks={("u1", "vision"): "gpt-4o-mini"},
        vision_ref=ModelRef(provider="openai", model="gpt-4o-mini"),
    )
    step = VisualStep(gw=gw, account=Account(user_id="u1", group="page"), checker=eyes, images=None,  # type: ignore[arg-type]
                      page_id="p1", title="波", goal="理解波", known="入门")
    drawn = step.draw(BRIEF)
    assert drawn.route == "app"
    assert drawn.look_status == "ran"
    assert drawn.review == "布局清楚"
    assert eyes.look_calls == 1
    assert gw.requests is not None and len(gw.requests) == 2
    look_req, look_acct = gw.requests[1]
    assert look_req.purpose == LOOK_PURPOSE
    assert look_acct == Account(user_id="u1", group="vision")


# ---------------------------------------------------------------------------
# 4. P1-06: Real gateway LOOK model selection, shared JobMeter, failure preservation
# ---------------------------------------------------------------------------

def _seed_user(pool, user_id: str, now) -> None:
    from evowiki.schema import Lang
    from evowiki.store.users import UserRow, create_user

    with pool.connection() as conn:
        create_user(conn, UserRow(user_id=user_id, background="none", condition="S2", lang=Lang.ZH, created_at=now))


def test_page_look_real_gateway_unconfigured_skips_and_fails_closed(pool, tmp_path):
    from datetime import UTC

    import tests.sources.test_explicit_vision as f
    from evowiki.deep.llm import DeepLLM
    from evowiki.service.wiring.llm_wiring import user_model
    from evowiki.sources.vision_pages import _explicit_vision_routable
    from evowiki.store.usage import PgUsageMeter

    _seed_user(pool, "u1", f.T0)
    meter = PgUsageMeter(pool, clock=lambda: f.T0, tz=UTC)
    ds = f.GatewayConfig(generator=f.DS, verifier=f.DS, allow_single_provider=True)
    vis_ref = ModelRef(provider="openai", model="gpt-5.2")
    va = f.GatewayConfig(generator=vis_ref, verifier=vis_ref, allow_single_provider=True)
    tiers = {
        "openai/gpt-5.2": va,
        "deepseek/deepseek-chat": ds,
    }

    def ds_respond(model, req):
        if any(isinstance(part, f.ImagePart) for msg in req.messages for part in msg.parts):
            raise ImagesNotSupported("deepseek text-only")
        return f.ChatTurn(text=APP_OK)

    ds_prov = f.ScriptedChatProvider("deepseek", ds_respond)
    oa_prov = f.ScriptedChatProvider("openai", lambda m, r: f.ChatTurn(text="<review>should not run</review>"))
    deep = DeepLLM(
        config=ds,
        providers={"deepseek": ds_prov, "openai": oa_prov},
        log=f.CallLog(tmp_path / "gw.jsonl"),
        prices=f.load_prices(),
        meter=meter,
        model_tiers=tiers,
        writers={"openai/gpt-5.2": va, "deepseek/deepseek-chat": ds},
        pick=user_model(pool, tiers, "deepseek/deepseek-chat", "page"),
    )
    gws, _ = deep.gateways(None, "u1")
    assert _explicit_vision_routable(gws[0], "u1") == (False, "")
    with pytest.raises(ModelUnavailableError):
        gws[0].route_ref("generator", Account(user_id="u1", group="vision"), LOOK_PURPOSE)

    eyes = _FakeEyes(shots=(("opened", base64.b64encode(b"img").decode()),))
    step = VisualStep(
        gw=gws[0],
        account=Account(user_id="u1", group="page"),
        checker=eyes,
        images=None,
        page_id="p1",
        title="波",
        goal="理解波",
        known="入门",
    )
    drawn = step.draw(Brief(**{**BRIEF.__dict__, "route": "app"}))
    assert drawn.route == "app"
    assert drawn.look_status == "skipped_no_vision"
    assert drawn.block is not None and drawn.block.block.body["kind"] == "app"
    assert len(oa_prov.chat_calls) == 0
    assert all(req.purpose != LOOK_PURPOSE for req in ds_prov.chat_calls)


def test_page_look_real_gateway_configured_uses_chosen_model_and_shared_job_meter(pool, tmp_path):
    from datetime import UTC

    import tests.sources.test_explicit_vision as f
    from evowiki.deep.llm import DeepLLM
    from evowiki.service.wiring.llm_wiring import user_model
    from evowiki.sources.vision_pages import _explicit_vision_routable
    from evowiki.store.usage import PgUsageMeter, set_model_choice

    _seed_user(pool, "u1", f.T0)
    meter = PgUsageMeter(pool, clock=lambda: f.T0, tz=UTC)
    with pool.connection() as conn:
        set_model_choice(conn, "u1", ["vision"], "openai/gpt-5.2", "low", now=f.T0)

    ds_ref = ModelRef(provider="deepseek", model="deepseek-v4-pro")
    ds = f.GatewayConfig(generator=ds_ref, verifier=ds_ref, allow_single_provider=True)
    vis_ref = ModelRef(provider="openai", model="gpt-5.2")
    va = f.GatewayConfig(generator=vis_ref, verifier=vis_ref, allow_single_provider=True)
    tiers = {
        "openai/gpt-5.2": va,
        "deepseek/deepseek-v4-pro": ds,
    }

    def ds_respond(model, req):
        if any(isinstance(part, f.ImagePart) for msg in req.messages for part in msg.parts):
            raise ImagesNotSupported("deepseek text-only")
        return f.ChatTurn(text=APP_OK, input_tokens=1000, output_tokens=200)

    def oa_respond(model, req):
        return f.ChatTurn(text="<review>布局清楚</review><keep/>", input_tokens=500, output_tokens=50)

    ds_prov = f.ScriptedChatProvider("deepseek", ds_respond)
    oa_prov = f.ScriptedChatProvider("openai", oa_respond)
    deep = DeepLLM(
        config=ds,
        providers={"deepseek": ds_prov, "openai": oa_prov},
        log=f.CallLog(tmp_path / "gw.jsonl"),
        prices=f.load_prices(),
        meter=meter,
        model_tiers=tiers,
        writers={"openai/gpt-5.2": va, "deepseek/deepseek-v4-pro": ds},
        pick=user_model(pool, tiers, "deepseek/deepseek-v4-pro", "page"),
    )
    gws, job_meter = deep.gateways(limit_usd=5.0, user_id="u1")
    assert _explicit_vision_routable(gws[0], "u1") == (True, "openai/gpt-5.2")
    routed_vis = gws[0].route_ref("generator", Account(user_id="u1", group="vision"), LOOK_PURPOSE)
    assert routed_vis == ModelRef(provider="openai", model="gpt-5.2", reasoning_effort="low")
    # Page calls keep their own writer config (not hijacked by vision pick).
    assert gws[0].route_ref("generator", Account(user_id="u1", group="page"), "deep.visual") == ds_ref

    eyes = _FakeEyes(shots=(("opened", base64.b64encode(b"img").decode()),))
    step = VisualStep(
        gw=gws[0],
        account=Account(user_id="u1", group="page"),
        checker=eyes,
        images=None,
        page_id="p1",
        title="波",
        goal="理解波",
        known="入门",
    )
    drawn = step.draw(Brief(**{**BRIEF.__dict__, "route": "app"}))
    assert drawn.route == "app"
    assert drawn.look_status == "ran"
    assert drawn.review == "布局清楚"
    assert len(oa_prov.chat_calls) == 1
    assert oa_prov.chat_calls[0].purpose == LOOK_PURPOSE
    # Shared JobMeter accumulated cost from both DeepSeek draw and OpenAI vision LOOK.
    prices = f.load_prices()
    ds_cost = prices.cost("deepseek", "deepseek-v4-pro", 1000, 200) or 0.0
    oa_cost = prices.cost("openai", "gpt-5.2", 500, 50) or 0.0
    assert ds_cost > 0 and oa_cost > 0
    assert job_meter.spent == pytest.approx(ds_cost + oa_cost, rel=1e-6)
    assert job_meter.spent > ds_cost


@pytest.mark.parametrize("failure_kind", ["unavailable", "images_not_supported", "unsupported_reasoning"])
def test_page_look_real_gateway_vision_failure_preserves_valid_app(pool, tmp_path, failure_kind):
    from datetime import UTC

    import tests.sources.test_explicit_vision as f
    from evowiki.deep.llm import DeepLLM
    from evowiki.llm.gateway import ProviderUnavailableError
    from evowiki.service.wiring.llm_wiring import user_model
    from evowiki.store.usage import PgUsageMeter, set_model_choice

    _seed_user(pool, "u1", f.T0)
    meter = PgUsageMeter(pool, clock=lambda: f.T0, tz=UTC)
    if failure_kind == "unsupported_reasoning":
        vis_model = "openai/gpt-5.4"
        vis_ref = ModelRef(provider="openai", model="gpt-5.4")
    else:
        vis_model = "openai/gpt-5.2"
        vis_ref = ModelRef(provider="openai", model="gpt-5.2")
    with pool.connection() as conn:
        set_model_choice(conn, "u1", ["vision"], vis_model, "low", now=f.T0)

    ds = f.GatewayConfig(generator=f.DS, verifier=f.DS, allow_single_provider=True)
    va = f.GatewayConfig(generator=vis_ref, verifier=vis_ref, allow_single_provider=True)
    tiers = {vis_model: va, "deepseek/deepseek-chat": ds}

    def ds_respond(model, req):
        if any(isinstance(part, f.ImagePart) for msg in req.messages for part in msg.parts):
            raise ImagesNotSupported("deepseek text-only")
        return f.ChatTurn(text=APP_OK)

    def oa_respond(model, req):
        if failure_kind == "images_not_supported":
            raise ImagesNotSupported("configured vision model rejected image")
        raise ProviderUnavailableError("openai down")

    deep = DeepLLM(
        config=ds,
        providers={
            "deepseek": f.ScriptedChatProvider("deepseek", ds_respond),
            "openai": f.ScriptedChatProvider("openai", oa_respond),
        },
        log=f.CallLog(tmp_path / "gw.jsonl"),
        prices=f.load_prices(),
        meter=meter,
        model_tiers=tiers,
        writers={vis_model: va, "deepseek/deepseek-chat": ds},
        pick=user_model(pool, tiers, "deepseek/deepseek-chat", "page"),
    )
    gws, _ = deep.gateways(None, "u1")
    eyes = _FakeEyes(shots=(("opened", base64.b64encode(b"img").decode()),))
    step = VisualStep(
        gw=gws[0],
        account=Account(user_id="u1", group="page"),
        checker=eyes,
        images=None,
        page_id="p1",
        title="波",
        goal="理解波",
        known="入门",
    )
    drawn = step.draw(Brief(**{**BRIEF.__dict__, "route": "app"}))
    assert drawn.route == "app"
    assert drawn.look_status == "failed"
    assert drawn.block is not None and drawn.block.block.body["kind"] == "app"


# ---------------------------------------------------------------------------
# 5. P1-07: Wanted -> Brief -> draw_waiting -> VisualStep.draw routing
# ---------------------------------------------------------------------------

def _draw_waiting_workspace(section_id: str, wanted: Any, step: VisualStep):
    from evowiki.deep.contracts import RefinedSection
    from evowiki.goals.contracts import SectionRole

    ws = _workspace()
    ws.visual = step
    ws.sections[section_id] = RefinedSection(
        section_id=section_id,
        heading="波动",
        role=SectionRole.EXPLAIN,
        depth="quick",
        cells=(),
        cue="振幅是什么？",
        answer="决定高度",
        body="振幅变化时曲线高度变化。",
    )
    ws.queued[section_id] = (f"viz-{section_id}", wanted)
    return ws


def test_draw_route_scene_first_call_is_deep_scene_and_downgrade_notes_reason():
    from evowiki.deep.tools import draw_waiting
    from evowiki.deep.visual import Wanted

    class _DurableScripted(_ScriptedGateway):
        def durable_step(self, name: str, account: Any, run: Any) -> Any:
            return run()

    # Happy path: scene first and final route is scene.
    gw_ok = _DurableScripted([SCENE_OK])
    step_ok = VisualStep(
        gw=gw_ok, account=Account(user_id="u1", group="page"), checker=_FakeEyes(shots=()),
        images=None, page_id="p1", title="波", goal="理解波", known="入门",  # type: ignore[arg-type]
    )
    ws_ok = _draw_waiting_workspace("s1", Wanted(show="曲线"), step_ok)
    assert "这一页的图画完了" in draw_waiting(ws_ok)
    assert gw_ok.requests is not None and len(gw_ok.requests) == 1
    assert gw_ok.requests[0][0].purpose == "deep.scene"
    assert ws_ok.blocks["viz-s1"].block.body["kind"] == "box"

    # Downgrade path: scene fails twice -> downgrades to app with explicit note.
    gw_fb = _ScriptedGateway(["无块", "还是无块", APP_OK])
    step_fb = VisualStep(
        gw=gw_fb, account=Account(user_id="u1", group="page"), checker=_FakeEyes(shots=()),
        images=None, page_id="p1", title="波", goal="理解波", known="入门",  # type: ignore[arg-type]
    )
    drawn = step_fb.draw(Brief(**{**BRIEF.__dict__, "route": "scene"}))
    assert drawn.route == "app"
    assert gw_fb.requests is not None
    assert gw_fb.requests[0][0].purpose == "deep.scene"
    assert gw_fb.requests[2][0].purpose == "deep.visual"
    assert any("scene 降级为 app" in note for note in drawn.notes)


def test_draw_route_component_places_component_or_downgrades_with_reason():
    from tests.deep.fakes import component

    class _DurableScripted(_ScriptedGateway):
        def durable_step(self, name: str, account: Any, run: Any) -> Any:
            return run()

    comp = component("walk")
    # 1) Component route with library -> first call is deep.visual (not deep.scene), final route is component.
    gw_c = _DurableScripted(['<design>预制组件</design><component>{"id":"walk"}</component>'])
    step_c = VisualStep(
        gw=gw_c, account=Account(user_id="u1", group="page"), checker=_FakeEyes(shots=()),
        images=None, page_id="p1", title="波", goal="理解波", known="入门",  # type: ignore[arg-type]
        components={comp.component_id: comp},
    )
    drawn_c = step_c.draw(Brief(**{**BRIEF.__dict__, "route": "component"}))
    assert drawn_c.route == "component" and drawn_c.component == "walk"
    assert gw_c.requests is not None and len(gw_c.requests) == 1
    assert gw_c.requests[0][0].purpose == "deep.visual"
    assert "walk" in gw_c.requests[0][0].messages[0].text

    # 2) Component route with library where author writes app HTML instead -> downgrades to app with explicit note.
    gw_ca = _ScriptedGateway([APP_OK])
    step_ca = VisualStep(
        gw=gw_ca, account=Account(user_id="u1", group="page"), checker=_FakeEyes(shots=()),
        images=None, page_id="p1", title="波", goal="理解波", known="入门",  # type: ignore[arg-type]
        components={comp.component_id: comp},
    )
    drawn_ca = step_ca.draw(Brief(**{**BRIEF.__dict__, "route": "component"}))
    assert gw_ca.requests is not None and gw_ca.requests[0][0].purpose == "deep.visual"
    assert drawn_ca.route == "app"
    assert any("component 降级为 app" in note for note in drawn_ca.notes)

    # 3) Component route with empty library -> downgrades to scene with explicit note.
    gw_empty = _ScriptedGateway([SCENE_OK])
    step_empty = VisualStep(
        gw=gw_empty, account=Account(user_id="u1", group="page"), checker=_FakeEyes(shots=()),
        images=None, page_id="p1", title="波", goal="理解波", known="入门",  # type: ignore[arg-type]
        components={},
    )
    drawn_empty = step_empty.draw(Brief(**{**BRIEF.__dict__, "route": "component"}))
    assert gw_empty.requests is not None and gw_empty.requests[0][0].purpose == "deep.scene"
    assert drawn_empty.route == "scene"
    assert any("component 降级" in note for note in drawn_empty.notes)


# ---------------------------------------------------------------------------
# 6. P1-19: EvoUI negative CSS lengths & negative coordinate preservation
# ---------------------------------------------------------------------------

def test_evoui_attr_out_negative_css_lengths_clamped_and_negative_coords_preserved():
    import json
    import subprocess

    from evowiki.deep.evoui import JS_PATH

    source = JS_PATH.read_text(encoding="utf-8")
    snippet = source[source.index("const GEO = new Set") : source.index("/* A plot's rect:")]
    script = (
        "const COLOR_ATTRS=[], PATH_RE=/./, NUM=/-?\\d+(?:\\.\\d+)?/g;"
        + snippet
        + """
        const sc = {plot:false};
        const psc = {plot:true, X: x => 50 + x * 10, Y: y => 100 - y * 10};
        const out = {
          r_neg_px: attrOut("r", "-10px", {el:"circle"}, sc),
          r_neg_em: attrOut("r", "-5em", {el:"circle"}, sc),
          rx_neg_rem: attrOut("rx", "-.5rem", {el:"rect"}, sc),
          ry_neg_pct: attrOut("ry", "-3%", {el:"ellipse"}, sc),
          w_neg_px: attrOut("width", "-12.345px", {el:"rect"}, sc),
          h_neg_zero: attrOut("height", "-0px", {el:"rect"}, sc),
          sw_neg_pt: attrOut("stroke-width", "-2pt", {el:"line"}, sc),
          fs_neg_px: attrOut("font-size", "-14px", {el:"g"}, sc),
          r_pos_px: attrOut("r", "12px", {el:"circle"}, sc),
          r_inf_px: attrOut("r", "1e309px", {el:"circle"}, sc),
          r_blank: attrOut("r", "   ", {el:"circle"}, sc),
          x_neg_px: attrOut("x", "-10px", {el:"rect"}, sc),
          y_neg_pct: attrOut("y", "-25%", {el:"rect"}, sc),
          cx_neg_num: attrOut("cx", -10, {el:"circle"}, sc),
          cy_neg_em: attrOut("cy", "-.5em", {el:"circle"}, sc),
          plot_r_neg_px: attrOut("r", "-10px", {el:"circle"}, psc),
          plot_cx_neg: attrOut("cx", -2, {el:"circle"}, psc),
        };
        console.log(JSON.stringify(out));
        """
    )
    got = json.loads(subprocess.check_output(["node", "-e", script], text=True))
    assert got == {
        "r_neg_px": "0px",
        "r_neg_em": "0em",
        "rx_neg_rem": "0rem",
        "ry_neg_pct": "0%",
        "w_neg_px": "0px",
        "h_neg_zero": "0px",
        "sw_neg_pt": "0pt",
        "fs_neg_px": "0px",
        "r_pos_px": "12px",
        "r_inf_px": None,
        "r_blank": None,
        "x_neg_px": "-10px",
        "y_neg_pct": "-25%",
        "cx_neg_num": -10,
        "cy_neg_em": "-0.5em",
        "plot_r_neg_px": "0px",
        "plot_cx_neg": 30,
    }


def test_evoui_browser_negative_css_lengths_static_dynamic_plot_and_nonplot(checker: PlaywrightChecker):
    """Real Chromium render test across static SVG, dynamic SVG, <plot>, v2 plot, and app."""
    from playwright.sync_api import sync_playwright

    from evowiki.deep.evoui import JS_PATH

    markup = """{@state s = 0}
<box>
  <slider bind="s" min=0 max=10 step=1 label="偏移" />
  <svg viewBox="0 0 220 140">
    <circle id="static-neg" cx="-8" cy="-4" r="-10px" stroke-width="-2pt" fill="blue" />
    <rect id="static-rect" x="-10px" y="-5" width="-12px" height="-5em" rx="-.5rem" ry="-3%" fill="gray" />
    <circle id="dyn-circ" cx="60" cy="40" r="{(s - 5) + 'px'}" fill="green" />
    <plot x={[-5, 5]} y={[-5, 5]} left=30 top=10 width=160 height=100>
      <circle id="plot-circ" cx={-3} cy={-2} r="-10px" stroke-width="-2px" fill="red" />
    </plot>
  </svg>
</box>"""
    svg_block = _make_svg_block(markup)
    res_svg = checker.check_block("p119-svg", svg_block)
    assert res_svg.ok, res_svg
    assert res_svg.console_errors == (), res_svg.console_errors
    assert res_svg.page_errors == (), res_svg.page_errors

    # Also verify v2 plot block with negative coordinates and negative sizes renders cleanly.
    v2_plot = EvoUIBlock.model_validate({
        "type": "evoui",
        "title": "v2 plot",
        "question": "负坐标和负尺寸",
        "state": {},
        "derived": {},
        "body": {
            "kind": "plot",
            "xmin": -5,
            "xmax": 5,
            "ymin": -5,
            "ymax": 5,
            "items": [
                {"shape": "rect", "x": -2, "y": -2, "w": -1, "h": -1, "fill": True, "tone": "accent"},
                {"shape": "circle", "cx": -3, "cy": -1, "r": -1.5, "tone": "warning"},
            ],
        },
        "fallback": "plot fallback",
    })
    res_plot = checker.check_block("p119-v2-plot", v2_plot)
    assert res_plot.ok, res_plot
    assert res_plot.console_errors == (), res_plot.console_errors
    assert res_plot.page_errors == (), res_plot.page_errors

    # Also verify app block renders cleanly.
    app_block = EvoUIBlock.model_validate({
        "type": "evoui",
        "title": "app",
        "question": "app render",
        "state": {},
        "derived": {},
        "body": {
            "kind": "app",
            "id": "viz",
            "html": (
                "<button id='btn' onclick=\"document.getElementById('a').setAttribute('r','14')\">切换</button>"
                "<svg viewBox='0 0 100 40'><circle id='a' cx='20' cy='20' r='10'/></svg>"
                "<script>evowiki.ready()</script>"
            ),
        },
        "fallback": "app fallback",
    })
    res_app = checker.check_block("p119-app", app_block)
    assert res_app.ok, res_app
    assert res_app.console_errors == (), res_app.console_errors
    assert res_app.page_errors == (), res_app.page_errors

    # Verify exact DOM attributes in Chromium before and after slider interaction.
    errors: list[str] = []
    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True)
        page = browser.new_page()
        page.on("console", lambda m: errors.append(m.text) if m.type == "error" else None)
        page.on("pageerror", lambda e: errors.append(str(e)))
        page.set_content("<!doctype html><meta charset=utf-8><div id=m></div>")
        page.add_script_tag(content=JS_PATH.read_text(encoding="utf-8"))
        page.evaluate("b => EvoUI.render(b, document.getElementById('m'))", svg_block.model_dump(mode="json"))

        dom0 = page.evaluate("""() => {
            const g = id => document.getElementById(id);
            return {
                static_cx: g('static-neg').getAttribute('cx'),
                static_cy: g('static-neg').getAttribute('cy'),
                static_r: g('static-neg').getAttribute('r'),
                static_sw: g('static-neg').getAttribute('stroke-width'),
                rect_x: g('static-rect').getAttribute('x'),
                rect_y: g('static-rect').getAttribute('y'),
                rect_w: g('static-rect').getAttribute('width'),
                rect_h: g('static-rect').getAttribute('height'),
                rect_rx: g('static-rect').getAttribute('rx'),
                rect_ry: g('static-rect').getAttribute('ry'),
                dyn_r: g('dyn-circ').getAttribute('r'),
                plot_r: g('plot-circ').getAttribute('r'),
                plot_sw: g('plot-circ').getAttribute('stroke-width'),
                plot_cx: Number(g('plot-circ').getAttribute('cx')),
                plot_cy: Number(g('plot-circ').getAttribute('cy')),
            };
        }""")
        assert dom0["static_cx"] == "-8"
        assert dom0["static_cy"] == "-4"
        assert dom0["static_r"] == "0px"
        assert dom0["static_sw"] == "0pt"
        assert dom0["rect_x"] == "-10px"
        assert dom0["rect_y"] == "-5"
        assert dom0["rect_w"] == "0px"
        assert dom0["rect_h"] == "0em"
        assert dom0["rect_rx"] == "0rem"
        assert dom0["rect_ry"] == "0%"
        assert dom0["dyn_r"] == "0px"
        assert dom0["plot_r"] == "0px"
        assert dom0["plot_sw"] == "0px"
        # cx=-3 in [-5,5] on left=30, width=160 -> 30 + (2/10)*160 = 62
        assert dom0["plot_cx"] == pytest.approx(62.0)
        # cy=-2 in [-5,5] on top=10, height=100 -> 110 - (3/10)*100 = 80
        assert dom0["plot_cy"] == pytest.approx(80.0)

        page.locator("input[type=range]").fill("10")
        page.locator("input[type=range]").dispatch_event("input")
        assert page.evaluate("document.getElementById('dyn-circ').getAttribute('r')") == "5px"
        browser.close()
    assert errors == [], errors
