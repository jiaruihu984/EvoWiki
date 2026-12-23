"""讲课 and 要点 on the real reading post-processor (src/wiki/reading/post-processor.ts), laid out by Chromium in an
Obsidian-like reading view (`.markdown-preview-view.evowiki-page > .markdown-preview-sizer`).

The page (harness entry.ts mountLecture) has 14 paragraphs; the key `**一句话总结**：…` is split over a <strong> and the
text after it, and one step of the talk points at words that run over both.
"""

from __future__ import annotations

from itertools import pairwise

import pytest

STATE_JS = """() => {
  const v = document.querySelector('.evowiki-lecture-stage'), vr = v.getBoundingClientRect();
  const strip = v.querySelector('.evowiki-lecture-narration');
  const reading = [...v.querySelectorAll('.evowiki-lecture-in'), strip].map(e => e.getBoundingClientRect());
  const boxes = (sel) => [...v.querySelectorAll(sel)].flatMap(e => [...e.getClientRects()]).map(r => ({ x: r.left, r: r.right, b: r.bottom }));
  return { step: v.querySelector('.evowiki-lecture-step').textContent, scroll: v.scrollTop, lines: boxes('.evowiki-lecture-mark'),
    words: boxes('.evowiki-key'), at: (Math.min(...reading.map(r => r.top)) - vr.top) / vr.height,
    end: (Math.max(...reading.map(r => r.bottom)) - vr.top) / vr.height };
}"""


def button(page, text: str):
    return page.locator(".evowiki-points-controls button", has_text=text)


def settle(page) -> None:
    """Smooth scrolling runs on frames: wait until the scroll position stops moving."""
    last = None
    for _ in range(40):
        page.wait_for_timeout(60)
        now = page.evaluate("() => document.querySelector('.evowiki-lecture-stage').scrollTop")
        if now == last:
            return
        last = now


@pytest.mark.parametrize("motion", ["reduce", "no-preference"])
@pytest.mark.parametrize("width", [360, 720])
@pytest.mark.parametrize("dark", [False, True], ids=["light", "dark"])
def test_only_the_pointed_words_are_underlined_and_what_is_said_stays_in_view(open_page, dark, width, motion):
    p = open_page(width=width, height=800, dark=dark, motion=motion)
    page = p.page
    page.evaluate("() => e2e.mountLecture()")
    button(page, "讲课").click()
    states = []
    for left in range(8, -1, -1):
        settle(page)
        page.wait_for_function("() => document.querySelector('.evowiki-lecture-stage').getAnimations({ subtree: true }).every(a => a.playState !== 'running')")
        states.append(page.evaluate(STATE_JS))
        if left:
            button(page, "下一步").click()
    assert states[-1]["step"] == "9 / 9"
    pointed = [s for s in states if s["lines"]]
    assert [s["step"] for s in pointed] == ["8 / 9"]
    # one line under each row of the words, though they are split over the <strong> and the text after it
    for line in pointed[0]["lines"]:
        row = [w for w in pointed[0]["words"] if abs(w["b"] - line["b"]) < 8]
        assert abs(min(w["x"] for w in row) - line["x"]) <= 1 and abs(max(w["r"] for w in row) - line["r"]) <= 1, (line, row)
    assert any(b["scroll"] != a["scroll"] for a, b in pairwise(states)), "the page is too short to test scrolling"
    for s in states:
        assert s["at"] >= 0.05 and s["end"] <= 0.95, s
    assert p.errors == [] and p.blocked == []


@pytest.mark.parametrize("dark", [False, True], ids=["light", "dark"])
def test_points_right_after_leaving_the_lecture_hides_the_non_key_paragraphs_at_once(open_page, dark):
    p = open_page(width=720, dark=dark)
    page = p.page
    page.evaluate("() => e2e.mountLecture()")
    button(page, "讲课").click()
    for _ in range(3):
        button(page, "下一步").click()
    button(page, "退出").click()
    assert page.locator(".evowiki-lecture-stage").count() == 0
    # click 要点 and read the layout in the same task: nothing may wait for a frame, a transition or a redraw
    shown = page.evaluate("""() => {
      [...document.querySelectorAll('.evowiki-points-mode')].find(b => b.textContent === '要点').click();
      const blocks = e2e.lecture().blocks;
      return blocks.map(b => ({ key: !!b.querySelector('.evowiki-key'), display: getComputedStyle(b.querySelector('p')).display,
        h: b.getBoundingClientRect().height,
        keyVisible: [...b.querySelectorAll('.evowiki-key')].every(k => getComputedStyle(k).visibility === 'visible' && k.getBoundingClientRect().height > 0) }));
    }""")
    plain = [s for s in shown if not s["key"]]
    keyed = [s for s in shown if s["key"]]
    assert len(keyed) == 2 and len(plain) == 12
    assert all(s["display"] == "none" or s["h"] <= 1 for s in plain), plain
    assert all(s["keyVisible"] and s["h"] > 10 for s in keyed), keyed
    assert page.evaluate("() => [...document.querySelectorAll('.evowiki-points-mode')].map(b => b.getAttribute('aria-pressed'))") == ["false", "true"]
    # and back to 全文: every paragraph again
    button(page, "全文").click()
    assert page.evaluate("() => e2e.lecture().blocks.every(b => b.getBoundingClientRect().height > 10)")
    assert p.errors == [] and p.blocked == []
