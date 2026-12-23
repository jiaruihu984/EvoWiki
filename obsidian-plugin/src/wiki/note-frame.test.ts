import { describe, expect, it, vi } from "vitest";
import { FRAME_MS, frameSection, sectionEnd } from "./note-frame";
import { WIKI_END } from "./note/format";

describe("sectionEnd (the lines a change card's jump frames)", () => {
  const lines = ["# 页", "", "## 一", "文字", "### 一.1", "更多", "", "## 二", "```", "## 不是标题", "```", "尾", "", WIKI_END, "我的笔记"];
  it("a heading's section runs to the next heading of the same or a higher level, trailing blank lines left out", () => {
    expect(sectionEnd(lines, 2)).toBe(5);
    expect(sectionEnd(lines, 4)).toBe(5);
  });
  it("a heading inside a code fence is not one; the generated block's end stops the last section", () => {
    expect(sectionEnd(lines, 7)).toBe(11);
  });
  it("a section that is not a heading (a check block) stops at the next heading of any level", () => {
    expect(sectionEnd(["```evowiki-check", "section: s1", "```", "", "#### x"], 0)).toBe(2);
  });
  it("a four-backtick fence wrapping ``` lines stays code until its own closer (CommonMark): a # line inside ends nothing", () => {
    const l = ["## 一", "````md", "```", "# 代码里的标题", "```", "````", "尾", "## 二"];
    expect(sectionEnd(l, 0)).toBe(6);
    expect(sectionEnd(["## 一", "~~~", "```", "## x", "~~~", "y", "## 二"], 0)).toBe(5);
  });
});

describe("the jump's highlight", () => {
  it("is a soft background box that is gone within 2 s, not a 7 s marching-ants frame", () => {
    vi.useFakeTimers();
    try {
      const root = document.createElement("div");
      const mk = (tag: string, parent: HTMLElement, cls = "", text = ""): HTMLElement => { const n = document.createElement(tag); if (cls) n.className = cls; n.textContent = text; parent.append(n); return n; };
      const sec = mk("div", mk("div", root, "markdown-preview-view"), "markdown-preview-section");
      mk("h2", mk("div", sec), "", "第二节").setAttribute("data-heading", "第二节");
      mk("p", mk("div", sec), "", "正文");
      document.body.append(root);
      const ok = frameSection({ getMode: () => "preview", editor: null, previewMode: { containerEl: root } }, "# 页\n\n## 第二节\n正文\n", 2);
      expect(ok).toBe(true);
      const box = root.querySelector(".evowiki-sec-frame");
      expect(box).not.toBeNull();
      expect(box!.querySelector(".ew-ants")).toBeNull();
      expect(FRAME_MS).toBeLessThanOrEqual(1800);
      vi.advanceTimersByTime(FRAME_MS + 300);
      expect(root.querySelector(".evowiki-sec-frame")).toBeNull();
      root.remove();
    } finally { vi.useRealTimers(); }
  });
});
