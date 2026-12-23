"""M-13 (1): the 18 built-in interactive components, really rendered in their sandboxed frames (html-frame.ts) inside a
wiki note, under light/dark x 280/360/720 px x zh/en.

Per component: 0 console / page errors (the frames' included), 0 NaN / Infinity / undefined in any SVG attribute, the
FRAME_HEIGHT handshake reported a positive height and the frame took it (no content clipped by the first height), no
horizontal overflow in the frame or the note, and text contrast at WCAG AA (4.5:1, 3:1 for large text).
"""

from __future__ import annotations

import pytest
from conftest import component_pages
from probes import COMPONENT_JS

WIDTHS = (280, 360, 720)
_PAGES: dict[str, list[dict]] = {}


def pages(lang: str) -> list[dict]:
    if lang not in _PAGES:
        _PAGES[lang] = component_pages(lang)
    return _PAGES[lang]


def test_there_are_18_components():
    assert len(pages("zh")) == 18


def content_frame(page):
    """The component's own document: main window > gate frame > content frame (frame-sandbox.ts)."""
    for f in page.frames:
        if f.parent_frame is not None and f.parent_frame.parent_frame is page.main_frame:
            return f
    return None


def measure(p, comp: dict) -> dict:
    page = p.page
    page.evaluate("c => e2e.mountComponent({ html: c.html, title: c.id, height: c.height })", comp)
    # the handshake: the content's ResizeObserver posts its body height; wait for it, then for the layout to settle
    page.wait_for_function("() => e2e.frameRun.heights.length > 0", timeout=10_000)
    page.wait_for_timeout(150)
    frame = content_frame(page)
    assert frame is not None, "no content frame"
    frame.wait_for_load_state()
    base = page.evaluate("() => getComputedStyle(document.querySelector('.evowiki-page')).backgroundColor")
    m = frame.evaluate(COMPONENT_JS, base)
    m["reported"] = page.evaluate("() => e2e.frameRun.heights.slice()")
    m["frameH"] = page.evaluate("() => document.querySelector('iframe.evowiki-embed-frame').getBoundingClientRect().height")
    m["noteOverflow"] = page.evaluate("""() => { const v = document.querySelector('.markdown-preview-view');
        return v.scrollWidth - v.clientWidth; }""")
    m["navigated"] = page.evaluate("() => e2e.frameRun.navigated")
    return m


# Defects inside the component files themselves (src/evowiki/deep/components/*.html, Track A's; this suite may not edit
# them). Each is matched narrowly, so anything else in the same component still fails. Remove an entry once it is fixed.
KNOWN_WIDE: dict[str, str] = {}
KNOWN_DIM: dict[str, str] = {}
SEEN_KNOWN: set[str] = set()


def drop_known(cid: str, m: dict) -> None:
    """Takes this component's known defects out of the measurement (and notes that they were seen)."""
    if cid in KNOWN_WIDE and m["wide"]:
        rest = [w for w in m["wide"] if not any(k in w for k in ("label.", "span.", KNOWN_WIDE[cid]))]
        if len(rest) < len(m["wide"]) and not rest:
            SEEN_KNOWN.add(f"{cid}: wide {KNOWN_WIDE[cid]}")
            m["wide"], m["scrollW"] = [], m["clientW"]
    if cid in KNOWN_DIM:
        rest = [c for c in m["lowContrast"] if not (c["dimmed"] and c["tag"].startswith(KNOWN_DIM[cid]))]
        if len(rest) < len(m["lowContrast"]):
            SEEN_KNOWN.add(f"{cid}: dimmed {KNOWN_DIM[cid]}")
        m["lowContrast"] = rest


def problems(m: dict) -> list[str]:
    out = []
    if m["nan"]:
        out.append(f"NaN SVG attributes: {m['nan'][:3]}")
    if not m["reported"] or min(m["reported"]) <= 0:
        out.append(f"no positive FRAME_HEIGHT: {m['reported']}")
    if m["frameH"] + 1 < m["scrollH"]:
        out.append(f"clipped: frame {m['frameH']}px < content {m['scrollH']}px (reported {m['reported']})")
    if m["scrollW"] > m["clientW"] + 1 or m["wide"]:
        out.append(f"horizontal overflow: {m['scrollW']} > {m['clientW']} {m['wide'][:3]}")
    if m["noteOverflow"] > 1:
        out.append(f"note overflows by {m['noteOverflow']}px")
    if m["lowContrast"]:
        out.append(f"low contrast: {m['lowContrast'][:4]}")
    if m["navigated"]:
        out.append("frame navigated")
    return out


@pytest.mark.parametrize("lang", ["zh", "en"])
@pytest.mark.parametrize("width", WIDTHS)
@pytest.mark.parametrize("dark", [False, True], ids=["light", "dark"])
def test_component_matrix(open_page, dark, width, lang):
    p = open_page(width=width, height=800, dark=dark, lang=lang)
    failures: dict[str, list[str]] = {}
    for comp in pages(lang):
        before = len(p.errors)
        m = measure(p, comp)
        drop_known(comp["id"], m)
        bad = problems(m)
        if len(p.errors) > before:
            bad.append(f"console: {p.errors[before:][:3]}")
        if m["texts"] == 0:
            bad.append("no text measured")
        if bad:
            failures[comp["id"]] = bad
    assert p.blocked == [], p.blocked
    assert not failures, "\n".join(f"{k}: {v}" for k, v in failures.items())


BROKEN = """<!doctype html><html><body style="margin:0;background:#fff">
<div style="width:900px;color:#cccccc">faint and too wide</div>
<svg width="100" height="40"><line x1="NaN" y1="0" x2="10" y2="10" stroke="black"/></svg>
<div style="height:700px"></div>
<script>console.error('broken component')</script></body></html>"""


def test_the_probes_catch_a_broken_component(open_page):
    """The sweep is only as good as its probes: a component with every defect it looks for is caught on each count,
    including a console error raised inside the sandboxed content frame, and a missing height report (the frame keeps
    the block's first height and clips)."""
    p = open_page(width=360)
    p.page.evaluate("html => e2e.mountComponent({ html, title: 'broken', height: 240 })", BROKEN)
    p.page.wait_for_timeout(600)
    frame = content_frame(p.page)
    base = p.page.evaluate("() => getComputedStyle(document.querySelector('.evowiki-page')).backgroundColor")
    m = frame.evaluate(COMPONENT_JS, base)
    m["reported"] = p.page.evaluate("() => e2e.frameRun.heights.slice()")
    m["frameH"] = p.page.evaluate("() => document.querySelector('iframe.evowiki-embed-frame').getBoundingClientRect().height")
    m["noteOverflow"], m["navigated"] = 0, False
    text = " | ".join(problems(m))
    for needle in ("NaN SVG attributes", "no positive FRAME_HEIGHT", "clipped: frame 240", "horizontal overflow", "low contrast"):
        assert needle in text, (needle, text)
    assert any("broken component" in e for e in p.errors), p.errors


def test_known_component_defects_are_still_there():
    """Runs after the matrix (file order): an entry in KNOWN_* that the matrix never met is stale and must go."""
    if not SEEN_KNOWN:
        pytest.skip("the matrix did not run in this session")
    expected = {f"{k}: wide {v}" for k, v in KNOWN_WIDE.items()} | {f"{k}: dimmed {v}" for k, v in KNOWN_DIM.items()}
    assert SEEN_KNOWN == expected
