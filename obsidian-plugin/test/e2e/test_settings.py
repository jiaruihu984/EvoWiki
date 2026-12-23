"""M-13 (3): high-frequency UI in a narrow pane: the settings tab at 300/360 px (no text squeezed into a vertical column),
the provider API-key panel and the two-level model menu, 个性化 · 活动记录's "?" column, and a zh -> en hot switch."""

from __future__ import annotations

import re

import pytest

# A text element squeezed to about one character per line: narrower than 2 characters and taller than 2.5 lines.
COLLAPSE_JS = """(sel) => [...document.querySelector(sel).querySelectorAll('*')].filter(e => {
  const own = [...e.childNodes].filter(n => n.nodeType === 3).map(n => n.data.trim()).join('');
  if (own.length < 2) return false;
  const cs = getComputedStyle(e), r = e.getBoundingClientRect();
  if (r.width === 0 || cs.visibility !== 'visible') return false;
  const fs = parseFloat(cs.fontSize), lh = parseFloat(cs.lineHeight) || fs * 1.4;
  return r.width < fs * 2 && r.height > lh * 2.5;
}).map(e => e.className + ': ' + e.textContent.trim().slice(0, 20))"""

CJK = re.compile(r"[㐀-鿿　-〿＀-￯]")
TEXTS_JS = """(sel) => { const root = document.querySelector(sel), out = [];
  const w = document.createTreeWalker(root, NodeFilter.SHOW_TEXT);
  while (w.nextNode()) { const n = w.currentNode; const p = n.parentElement;
    if (n.data.trim() && p && !p.closest('style,script,option:not(:checked)')) out.push(n.data.trim()); }
  for (const e of root.querySelectorAll('[aria-label],[title],[placeholder]'))
    for (const a of ['aria-label', 'title', 'placeholder']) if (e.getAttribute(a)) out.push(e.getAttribute(a));
  return out; }"""


@pytest.mark.parametrize("width", [300, 360])
@pytest.mark.parametrize("dark", [False, True], ids=["light", "dark"])
def test_settings_tab_in_a_narrow_pane(open_page, dark, width):
    p = open_page(width=width, height=900, dark=dark)
    page = p.page
    page.evaluate("() => e2e.mountSettings()")
    page.wait_for_selector(".ew-pkey")
    sel = ".vertical-tab-content-container"
    assert page.evaluate(COLLAPSE_JS, sel) == []
    assert page.evaluate(f"() => {{ const c = document.querySelector('{sel}'); return c.scrollWidth - c.clientWidth; }}") <= 1
    # provider panel: 添加厂商 opens the dialog (provider select + password field), a provider can be chosen, 取消 closes it
    page.locator("[data-action=add-provider]").click()
    dialog = page.locator(".ew-pdialog")
    assert dialog.is_visible() and dialog.locator("input[type=password]").is_visible()
    options = dialog.locator("select option").all_text_contents()
    assert len(options) >= 2
    dialog.locator("select").select_option(index=1)
    assert page.evaluate(COLLAPSE_JS, sel) == []
    dialog.get_by_text("取消").click()
    assert page.locator(".ew-pdialog").count() == 0
    # the two-level model menu: provider, then model; it stays inside the window and the pick is saved for that area
    page.locator("[data-area=page]").click()
    menu = page.locator(".ew-mmenu")
    assert menu.is_visible()
    box = menu.bounding_box()
    assert box["x"] >= -1 and box["x"] + box["width"] <= width + 1, box
    menu.locator(".ew-mitem", has_text="OpenAI").first.click()
    page.locator(".ew-mmenu .ew-mitem", has_text="gpt-5.2").first.click()
    page.wait_for_function("() => e2e.modelSent().length > 0")
    assert page.evaluate("() => e2e.modelSent()")[0]["model"] == "openai/gpt-5.2"
    assert p.errors == [] and p.blocked == []


@pytest.mark.parametrize("width", [300, 360])
def test_activity_log_question_marks_form_one_column(open_page, width):
    p = open_page(width=width, height=900)
    p.page.evaluate("() => e2e.mountActivity()")
    xs = p.page.evaluate("""() => [...document.querySelectorAll('.ew-pz-log .ew-qtip')]
        .map(q => q.querySelector('button').getBoundingClientRect()).filter(r => r.width > 0).map(r => r.left)""")
    assert len(xs) >= 3, xs
    assert max(xs) - min(xs) <= 1, xs
    assert p.page.evaluate(COLLAPSE_JS, ".ew-side") == []
    assert p.errors == [] and p.blocked == []


def test_zh_to_en_hot_switch_leaves_no_chinese_ui_text(open_page):
    p = open_page(width=360)
    page = p.page
    page.evaluate("() => e2e.mountSettings()")
    page.wait_for_selector(".ew-pkey")
    assert any(CJK.search(t) for t in page.evaluate(TEXTS_JS, ".vertical-tab-content"))
    page.evaluate("() => e2e.setLang('en')")
    page.wait_for_timeout(300)
    # 简体中文 is the language option's own name (an endonym), shown as is in every UI language
    left = [t for t in page.evaluate(TEXTS_JS, ".vertical-tab-content") if CJK.search(t) and t != "简体中文"]
    assert left == [], left
    assert p.errors == [] and p.blocked == []
