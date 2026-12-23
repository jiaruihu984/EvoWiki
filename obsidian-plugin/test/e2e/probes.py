"""JavaScript measured inside the real pages (kept apart from the tests that assert on it)."""

# Colour helpers shared by every probe: parse rgb()/rgba()/color(srgb …), alpha-composite, WCAG relative luminance.
COLOR_JS = r"""
const parse = (s) => {
  if (!s || s === 'transparent') return [0, 0, 0, 0];
  let m = s.match(/rgba?\(([^)]+)\)/);
  if (m) { const p = m[1].split(/[ ,/]+/).filter(Boolean).map(Number); return [p[0], p[1], p[2], p.length > 3 ? p[3] : 1]; }
  m = s.match(/color\(srgb ([^)]+)\)/);
  if (m) { const p = m[1].split(/[ /]+/).filter(Boolean).map(Number); return [p[0] * 255, p[1] * 255, p[2] * 255, p.length > 3 ? p[3] : 1]; }
  return null;
};
const over = (top, under) => { const a = top[3] + under[3] * (1 - top[3]);
  if (a === 0) return [0, 0, 0, 0];
  return [0, 1, 2].map(i => (top[i] * top[3] + under[i] * under[3] * (1 - top[3])) / a).concat([a]); };
const lum = (c) => { const f = (v) => { v /= 255; return v <= 0.03928 ? v / 12.92 : Math.pow((v + 0.055) / 1.055, 2.4); };
  return 0.2126 * f(c[0]) + 0.7152 * f(c[1]) + 0.0722 * f(c[2]); };
const ratio = (a, b) => { const x = lum(a), y = lum(b); return (Math.max(x, y) + 0.05) / (Math.min(x, y) + 0.05); };
/** The colour behind `el`: its own and its ancestors' backgrounds composited over `base` (the page under the frame). */
const backdrop = (el, base) => {
  const layers = [];
  for (let n = el; n && n.nodeType === 1; n = n.parentElement) {
    const cs = getComputedStyle(n);
    const c = parse(cs.backgroundColor);
    if (c && c[3] > 0) layers.push(c);
    if (c && c[3] >= 1) break;
  }
  let bg = base;
  for (const l of layers.reverse()) bg = over(l, bg);
  return bg;
};
"""

# Inside a component's own (innermost) frame: overflow, clipping, NaN attributes, text contrast.
COMPONENT_JS = "(base) => {" + COLOR_JS + r"""
  const de = document.documentElement, body = document.body;
  const out = { scrollW: de.scrollWidth, clientW: de.clientWidth, scrollH: Math.max(de.scrollHeight, body.scrollHeight),
    clientH: de.clientHeight, bodyH: Math.ceil(body.getBoundingClientRect().height), nan: [], lowContrast: [], texts: 0, wide: [] };
  for (const e of document.querySelectorAll('svg, svg *')) for (const a of e.attributes)
    if (/(^|[^A-Za-z])(NaN|Infinity|undefined)([^A-Za-z]|$)/.test(a.value)) out.nan.push(`${e.tagName}[${a.name}=${a.value.slice(0, 60)}]`);
  const vw = de.clientWidth;
  for (const e of body.querySelectorAll('*')) {
    const r = e.getBoundingClientRect();
    // an svg clips what it draws: the svg's own box is what can overflow
    if (e.parentElement && e.parentElement.closest('svg')) continue;
    if (r.width > 0 && r.right > vw + 1 && getComputedStyle(e).position !== 'fixed') {
      // only what is not inside a horizontally scrolling box of its own
      let clipped = false;
      for (let p = e.parentElement; p && p !== body; p = p.parentElement) { const o = getComputedStyle(p).overflowX; if (o === 'auto' || o === 'scroll' || o === 'hidden') { clipped = true; break; } }
      if (!clipped) out.wide.push(`${e.tagName.toLowerCase()}${e.id ? '#' + e.id : ''}.${[...e.classList].join('.')} right=${Math.round(r.right)}`);
    }
  }
  const baseC = parse(base);
  for (const e of body.querySelectorAll('*')) {
    const own = [...e.childNodes].some(n => n.nodeType === 3 && n.data.trim());
    if (!own) continue;
    const cs = getComputedStyle(e);
    const r = e.getBoundingClientRect();
    if (r.width === 0 || r.height === 0 || cs.visibility !== 'visible' || Number(cs.opacity) === 0) continue;
    if (e.closest('[disabled], [aria-hidden="true"], option, script, style, title')) continue;
    const svgText = e instanceof SVGElement;
    let op = 1; for (let n = e; n && n.nodeType === 1; n = n.parentElement) op *= Number(getComputedStyle(n).opacity);
    const bg = backdrop(svgText ? e.closest('svg').parentElement : e, baseC);
    let fg = parse(svgText ? cs.fill : cs.color);
    if (!fg) continue;
    fg = over([fg[0], fg[1], fg[2], fg[3] * op], bg);
    const size = parseFloat(cs.fontSize), bold = Number(cs.fontWeight) >= 700;
    const large = size >= 24 || (bold && size >= 18.66);
    const need = large ? 3 : 4.5;
    const got = ratio(fg, bg);
    out.texts++;
    if (got < need) out.lowContrast.push({ text: [...e.childNodes].filter(n => n.nodeType === 3).map(n => n.data).join('').trim().slice(0, 30),
      tag: e.tagName.toLowerCase() + (e.id ? '#' + e.id : '') + (e.getAttribute('class') ? '.' + e.getAttribute('class').split(' ').join('.') : ''),
      ratio: Math.round(got * 100) / 100, need, svg: svgText, dimmed: op < 1, fg: fg.slice(0, 3).map(Math.round).join(','), bg: bg.slice(0, 3).map(Math.round).join(',') });
  }
  return out;
}"""
