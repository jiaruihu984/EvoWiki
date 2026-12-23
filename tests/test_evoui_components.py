"""built-in interactive components and the EvoUI image walk.

Static checks on the component files, and a few real-browser checks of the fixes
(long graph-walk labels, function-explorer bounds, English hot switch, keyboard removal, host theme)."""

import json

import pytest

from evowiki.deep.components import instantiate
from evowiki.deep.contracts import LibraryComponent
from evowiki.deep.library_seed import REPO_ROOT, load_component, load_seed, seed_html

DIR = REPO_ROOT / "src/evowiki/deep/components"
FIXED = ("pairing-builder", "pairing-lab", "pairing-practice", "replication-lab", "replication-sim")
CONFIGURABLE = sorted(p.stem for p in DIR.glob("*.json"))


def test_no_locale_string_fromcharcode():
    for p in DIR.glob("*.html"):
        assert "EvoWikiLocale.string.fromCharCode" not in p.read_text(encoding="utf-8"), p.name


@pytest.mark.parametrize("cid", FIXED)
def test_fixed_components_follow_the_host_theme_and_report_their_height(cid):
    html = (DIR / f"{cid}.html").read_text(encoding="utf-8")
    assert "--evowiki-bg" in html and "--evowiki-tx" in html
    assert "evowikiFrameHeight" in html
    assert "@media(prefers-color-scheme:dark)" not in html.replace(" ", "")


@pytest.mark.parametrize("cid", CONFIGURABLE)
def test_configurable_components_take_status_colours_from_the_host(cid):
    html = (DIR / f"{cid}.html").read_text(encoding="utf-8")
    for token in ("--evowiki-good", "--evowiki-warn", "--evowiki-bad", "--evowiki-accent-tx", "--evowiki-scheme"):
        assert token in html, token


# ---- real browser ----

def _example(cid: str, n: int = 0, config: dict | None = None) -> str:
    c = load_component(DIR / f"{cid}.json")
    shell = LibraryComponent.model_construct(
        component_id=c.component_id, name=c.name, learning_question=c.learning_question,
        html=seed_html(c, REPO_ROOT), height=c.height, probes=c.probes, config_schema=c.config_schema)
    return instantiate(shell, config or c.example_configs[n])[0]


def _eval(html: str, script: str, width: int = 900):
    from playwright.sync_api import sync_playwright
    with sync_playwright() as pw:
        b = pw.chromium.launch()
        page = b.new_page(viewport={"width": width, "height": 900})
        errors: list[str] = []
        page.on("pageerror", lambda e: errors.append(str(e)))
        page.set_content(html)
        page.wait_for_timeout(250)
        out = page.evaluate(script)
        b.close()
    assert errors == []
    return out


def test_graph_walk_long_labels_keep_every_edge_finite():
    cfg = json.loads((DIR / "graph-walk.json").read_text(encoding="utf-8"))["example_configs"][0]
    long = "非常非常非常长的节点名称" * 4
    for n in cfg["nodes"]:
        n["label"] = long + n["id"]
        n["x"], n["y"] = 0.5, 0.5          # every node on one spot: d = 0, the NaN case
    out = _eval(_example("graph-walk", config=cfg), """() => [...document.querySelectorAll('line.eg')].map(l =>
        ['x1','y1','x2','y2'].map(a => l.getAttribute(a)).join(','))""", width=375)
    assert out and not any("NaN" in s for s in out)


def test_function_explorer_buttons_stop_at_the_bounds():
    out = _eval(_example("function-explorer"), """() => {
        const inc = document.getElementById('p0-inc'), dec = document.getElementById('p0-dec'), r = document.getElementById('p0');
        r.value = r.max; r.dispatchEvent(new Event('input', {bubbles: true}));
        const atMax = [inc.disabled, dec.disabled, r.value];
        inc.click();
        r.value = r.min; r.dispatchEvent(new Event('input', {bubbles: true}));
        return [atMax, [inc.disabled, dec.disabled, r.value], r.min];
    }""")
    (at_max, at_min, lo) = out
    assert at_max[0] is True and at_max[1] is False
    assert at_min[0] is False and at_min[1] is True and float(at_min[2]) == float(lo)


def test_graph_walk_step_text_follows_a_hot_switch_to_english():
    out = _eval(_example("graph-walk"), """() => {
        for (let i = 0; i < 3; i++) document.getElementById('step').click();
        EvoWikiLocale.setLanguage('en');
        return document.getElementById('result').textContent;
    }""")
    assert "Remove" in out and "取出" not in out, out      # node names are the config's own words


def test_sort_match_returns_a_placed_item_by_keyboard():
    out = _eval(_example("sort-match"), """() => {
        document.querySelector('[data-probe=item-0]').click();
        document.querySelector('[data-probe=cat-0]').click();
        const placed = document.querySelectorAll('#targets [data-item]').length;
        document.querySelector('[data-probe=back-0]').click();
        return [placed, document.querySelectorAll('#targets [data-item]').length, document.querySelectorAll('#pool [data-item]').length];
    }""")
    assert out[0] == 1 and out[1] == 0 and out[2] >= 1


def test_pairing_builder_slot_removes_with_the_keyboard():
    out = _eval(seed_html(next(c for c in load_seed() if c.component_id == "pairing-builder")), """() => {
        const filled = () => [...document.querySelectorAll('#svg g.slot')].filter(g => /已放|placed/.test(g.getAttribute('aria-label'))).length;
        document.getElementById('answer').click();
        const before = filled();
        document.querySelector('#svg g.slot').dispatchEvent(new KeyboardEvent('keydown', {key: 'Delete', bubbles: true}));
        return [before, filled()];
    }""")
    assert out[0] > 0 and out[1] == out[0] - 1


def test_fixed_component_paints_the_host_background_under_a_light_system():
    from playwright.sync_api import sync_playwright
    html = ("<style>:root{--evowiki-bg:#1e1e1e;--evowiki-tx:#dadada;--evowiki-scheme:dark;color-scheme:dark}</style>"
            + seed_html(next(c for c in load_seed() if c.component_id == "pairing-practice")))
    with sync_playwright() as pw:
        b = pw.chromium.launch()
        page = b.new_page(color_scheme="light")
        page.set_content(html)
        bg = page.evaluate("getComputedStyle(document.body).backgroundColor")
        b.close()
    assert bg == "rgb(30, 30, 30)"


def test_distribution_line_survives_an_unlabelled_point():
    cfg = json.loads((DIR / "distribution-line.json").read_text(encoding="utf-8"))["example_configs"][0]
    for p in cfg["points"]:
        p["label"] = ""
    out = _eval(_example("distribution-line", config=cfg), "() => document.body.innerText.length")
    assert out > 0
