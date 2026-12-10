import { finishRenderMath, loadMathJax } from "obsidian";
import { beforeEach, expect, it, vi } from "vitest";
import { finishMath } from "./render-markdown";

beforeEach(() => { vi.mocked(loadMathJax).mockClear(); vi.mocked(finishRenderMath).mockClear(); });

// Obsidian's finishRenderMath reads the global MathJax later and never settles before MathJax is loaded.
it("text without a formula never calls finishRenderMath", async () => {
  const el = document.createElement("div");
  el.append(Object.assign(document.createElement("p"), { textContent: "no formula" }));
  await finishMath(el);
  expect(finishRenderMath).not.toHaveBeenCalled();
});

it("a formula loads MathJax before finishRenderMath", async () => {
  const el = document.createElement("div");
  el.append(Object.assign(document.createElement("span"), { className: "math math-inline", textContent: "x" }));
  await finishMath(el);
  expect(vi.mocked(loadMathJax).mock.invocationCallOrder[0]).toBeLessThan(vi.mocked(finishRenderMath).mock.invocationCallOrder[0]!);
});
