"""The writer's EvoUI templates (examples.json, EvoUI v2): each one is a {name, use, block} that
passes both validators (Python here; the JS one also in Chromium, and in `test_evoui_parity.py`) and
the block render check (headless Chromium, skipped saying why without it); the prompt text carries them
in the order that `max_examples` relies on (most broadly useful first, the tier-4 app last)."""

import pytest

from evowiki.deep.evoui import JS_PATH, node_keys, templates, validate
from evowiki.deep.evoui.contracts import EvoUIBlock
from evowiki.deep.render import PlaywrightChecker

NAMES = ["参数实验室", "闪卡", "步骤动画", "播放参数扫描", "计算器",
         "情景切换 + 时序图", "练习翻页", "限时练习", "选择学习方式", "时间线", "深入一点",
         "交互小程序"]


def kinds(block) -> set[str]:
    out: set[str] = set()

    def walk(n) -> None:
        if isinstance(n, dict):
            if "kind" in n:
                out.add(n["kind"])
            for c in n.get("children") or ():
                walk(c)
            walk(n.get("then"))
            walk(n.get("else"))

    walk(block["body"])
    return out


def _walk(n, kind):
    if isinstance(n, dict):
        if n.get("kind") == kind:
            yield n
        for c in n.get("children") or ():
            yield from _walk(c, kind)
        yield from _walk(n.get("then"), kind)
        yield from _walk(n.get("else"), kind)


def by_name() -> dict[str, dict]:
    return {t["name"]: t["block"] for t in templates()}


def test_every_template_is_name_use_block_and_valid():
    ts = templates()
    assert [t["name"] for t in ts] == NAMES
    for t in ts:
        assert set(t) == {"name", "use", "block", "group"} and t["use"].strip(), t["name"]
        assert validate(t["block"]) == [], (t["name"], validate(t["block"]))
        EvoUIBlock.model_validate(t["block"])
        assert t["block"]["question"].strip() and t["block"]["fallback"].strip(), t["name"]


def test_the_templates_cover_the_chatgpt_patterns():
    b = by_name()
    # practice and 辨析 in page bodies are not multiple choice (user)
    assert all(not ({"quiz", "fill-blank"} & kinds(t["block"])) for t in templates())
    assert "flashcards" in kinds(b["闪卡"])
    # write_block refuses chart / plot while a visualization step exists (the default): no template draws with them
    assert all(not ({"chart", "plot"} & kinds(t["block"])) for t in templates())
    assert {"player", "svg", "each", "reveal"} <= kinds(b["步骤动画"])
    assert sum(1 for _ in _walk(b["步骤动画"]["body"], "player")) == 1
    timer_badge = next(_walk(b["限时练习"]["body"], "badge"))["text"]
    assert "时间到" in timer_badge and "超时" not in timer_badge   # a bound countdown stops at its seconds
    assert {"player", "slider", "svg"} <= kinds(b["播放参数扫描"])
    assert {"pager", "sentence", "input", "reveal"} <= kinds(b["练习翻页"])
    assert {"timer", "pager", "input"} <= kinds(b["限时练习"])
    route = next(x for x in node_keys(b["选择学习方式"]).values() if x["kind"] == "route")
    assert route["preference"] == "teaching_mode" and all(o["next"] for o in route["options"])
    app = [n for n in node_keys(b["交互小程序"]).values() if n["kind"] == "app"]
    assert len(app) == 1 and "evowiki.ready()" in app[0]["html"] and "evowiki.item(" in app[0]["html"]
    assert all("app" not in kinds(t["block"]) for t in templates()[:-1])     # tier 4 only in the last one




@pytest.fixture(scope="module")
def checker():
    try:
        from playwright.sync_api import sync_playwright
        with sync_playwright() as pw:
            pw.chromium.launch(headless=True).close()
    except Exception as exc:  # noqa: BLE001
        pytest.skip(f"chromium not available ({type(exc).__name__}); "
                    "uv sync --extra deep && uv run playwright install chromium")
    return PlaywrightChecker()


@pytest.mark.parametrize("name", NAMES)
def test_every_template_passes_the_render_check(checker, name):
    r = checker.check_block("template", EvoUIBlock.model_validate(by_name()[name]))
    assert r.ok, r
    assert (r.network_requests, r.overflow_px, r.page_errors, r.console_errors) == (0, 0, (), ())
    assert r.probes_passed == r.probes_total


def test_every_template_passes_the_js_validator(checker):
    from playwright.sync_api import sync_playwright
    with sync_playwright() as pw:
        br = pw.chromium.launch(headless=True)
        page = br.new_page()
        page.set_content("<!doctype html><meta charset=utf-8><body></body>")
        page.add_script_tag(content=JS_PATH.read_text(encoding="utf-8"))
        got = page.evaluate("ts => ts.map(t => EvoUI.validate(t.block))", templates())
        br.close()
    assert got == [[] for _ in NAMES], got
