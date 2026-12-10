/**
 * Model-written one-liners (a question's stem, its options) carry inline Markdown: `code` and $math$. Text stays text
 * nodes; a code span becomes <code>, a formula goes through Obsidian's own MathJax and keeps its source if MathJax
 * cannot read it. The $ rule is Obsidian's: no space just inside the dollars, no digit right after the closing one.
 */
import { finishRenderMath, loadMathJax, renderMath } from "obsidian";
import { ewClass } from "./ew";

const SPAN = /`([^`\n]+)`|\$(?=\S)([^$\n]*?\S)\$(?!\d)/g;

function formula(tex: string): HTMLElement {
  const span = document.createElement("span");
  span.textContent = `$${tex}$`;
  void loadMathJax().then(async () => {
    const m = renderMath(tex, false);
    if (m.querySelector("mjx-merror")) return;
    span.replaceWith(m);
    await finishRenderMath();
  }).catch((e: unknown) => { console.warn("EvoWiki: a formula could not be typeset; its LaTeX is shown", e); });
  return span;
}

/** `text` appended to `e`: plain runs as text nodes, `code` as <code>, $tex$ typeset. */
export function appendInline(e: HTMLElement, text: string): void {
  let at = 0;
  for (const m of text.matchAll(SPAN)) {
    if (m.index > at) e.append(text.slice(at, m.index));
    if (m[1] !== undefined) { const c = document.createElement("code"); c.textContent = m[1]; e.append(c); }
    else e.append(formula(m[2]!));
    at = m.index + m[0].length;
  }
  if (at < text.length) e.append(text.slice(at));
}

/** el(tag, cls) with `text` rendered by appendInline. */
export function inlineEl<K extends keyof HTMLElementTagNameMap>(tag: K, cls: string, text: string): HTMLElementTagNameMap[K] {
  const e = document.createElement(tag);
  e.className = ewClass(cls);
  appendInline(e, text);
  return e;
}
