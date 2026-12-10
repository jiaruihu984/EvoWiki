import { type App, type Component, finishRenderMath, loadMathJax, MarkdownRenderer } from "obsidian";

/**
 * MarkdownRenderer.render, then finishMath: MathJax writes the styles of what it typeset (a matrix's table, a
 * stretched bracket) only when finishRenderMath is called, so without it a formula outside a note renders without its layout.
 */
export async function renderMarkdown(app: App, md: string, el: HTMLElement, owner: Component): Promise<void> {
  try { await MarkdownRenderer.render(app, md, el, "", owner); } finally { await finishMath(el); }
}

/**
 * finishRenderMath for the formulas in `el`, if any. Obsidian's finishRenderMath reads the global MathJax 100 ms later
 * and resolves only after that; before MathJax is loaded (no formula rendered yet) that read throws, uncaught, and its
 * promise never settles (real Obsidian 1.13: "MathJax is not defined", and every await on it hung).
 */
export async function finishMath(el: HTMLElement): Promise<void> {
  if (!el.querySelector(".math")) return;
  await loadMathJax();
  await finishRenderMath();
}
