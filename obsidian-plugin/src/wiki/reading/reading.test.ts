import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { MarkdownRenderChild, type MarkdownPostProcessorContext } from "obsidian";
import { setUiLanguage } from "../../i18n";
import { firstPage, setup } from "../controller-test-kit";
import { NameBook } from "../names";
import { toWikiNoteInput } from "../note-input";
import { renderWikiNote } from "../note/format";
import type { WikiState } from "../state";
import type { LectureBeat, SectionRole } from "../schema";
import { anchorKeys, clearAnchors } from "./anchors";
import { createPointsView } from "./points";
import { readingPostProcessor, type ReadingHub } from "./post-processor";

function node(tag: string, text = "", cls = ""): HTMLElement {
  const e = document.createElement(tag); e.textContent = text; e.className = cls; return e;
}
/** Small fake renderer: the test controls both the shown note and rendered quote. */
function inline(parent: HTMLElement, text: string): void {
  const re = /\*\*([^*]+)\*\*|\[([^\]]+)\]\(#p:[^)]+\)|\$([^$]+)\$/g;
  let at = 0;
  for (const m of text.matchAll(re)) {
    parent.append(text.slice(at, m.index));
    parent.append(m[1] ? node("strong", m[1]) : m[2] ? node("a", m[2]) : node("span", m[3], "math math-inline"));
    at = m.index + m[0].length;
  }
  parent.append(text.slice(at));
}
function render(text: string): HTMLElement { const e = node("div"), p = node("p"); inline(p, text); e.append(p); return e; }

/** What jsdom lacks and the red line uses. */
beforeEach(() => {
  vi.stubGlobal("ResizeObserver", class { observe(): void { /* no layout here */ } disconnect(): void { /* no layout here */ } });
  Object.defineProperty(Range.prototype, "getClientRects", { configurable: true, value: () => [] });
  Object.defineProperty(Element.prototype, "getAnimations", { configurable: true, value: () => [] });
});
afterEach(() => { vi.unstubAllGlobals(); setUiLanguage("zh"); document.body.replaceChildren(); vi.restoreAllMocks(); });

describe("rendered key anchors", () => {
  it("keeps inline links, emphasis and math, Chinese/English and emoji without losing text or listeners", () => {
    const sentence = "😀 由 $x_1$ 和 **向量** 得到 [result](#p:p2)。";
    const root = render(`说明。${sentence}更多细节。`);
    const link = root.querySelector("a")!;
    const clicked = vi.fn(); link.addEventListener("click", clicked);
    const before = root.textContent;
    expect(anchorKeys(root, [{ id: "key-1", rendered: render(sentence), occurrence: 0 }])).toEqual(["key-1"]);
    expect(root.textContent).toBe(before);
    expect([...root.querySelectorAll(".evowiki-key")].map((e) => e.textContent).join("")).toBe("😀 由 x_1 和 向量 得到 result。");
    expect(root.querySelector("a")).toBe(link); link.click(); expect(clicked).toHaveBeenCalledOnce();
    expect(root.querySelector(".evowiki-key > .math")).not.toBeNull();
    clearAnchors(root); expect(root.textContent).toBe(before); expect(root.querySelector(".evowiki-key")).toBeNull();
  });

  it("uses the requested repeated occurrence and whitespace-normalized exact matching inside list/callout content", () => {
    const root = node("div"), callout = node("div", "", "callout"), li = node("li", "同一句。 中 English\n  words。 同一句。");
    callout.append(li); root.append(callout);
    anchorKeys(root, [{ id: "second", rendered: render("同一句。"), occurrence: 1 }, { id: "mixed", rendered: render("中 English words。"), occurrence: 0 }]);
    expect(li.firstChild?.textContent).toBe("同一句。 ");
    expect(li.querySelector("[data-key-id='second']")?.textContent).toBe("同一句。");
    expect(li.querySelector("[data-key-id='mixed']")?.textContent).toBe("中 English\n  words。");
  });

  it("drops unresolved/ambiguous renderings and logs instead of pointing near them", () => {
    const warn = vi.spyOn(console, "warn").mockImplementation(() => undefined);
    const root = render("旧句子。旧句子。");
    expect(anchorKeys(root, [{ id: "missing", rendered: render("新句子。"), occurrence: 0 },
      { id: "ambiguous", rendered: render("旧句子。"), occurrence: 0, expectedMatches: 1 }])).toEqual([]);
    expect(root.querySelector(".evowiki-key")).toBeNull(); expect(warn).toHaveBeenCalledTimes(2);
  });

  it("keeps MathJax glyph identity while ignoring its allocated instance numbers", () => {
    const formula = (instance: number, glyph: string): HTMLElement => {
      const root = node("div"), math = document.createElement("mjx-container");
      const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
      const use = document.createElementNS("http://www.w3.org/2000/svg", "use");
      use.setAttribute("href", `#MJX-${instance}-TEX-I-${glyph}`); svg.append(use); math.append(svg); root.append(math); return root;
    };
    const root = node("div"); root.append(...formula(1, "1D465").childNodes, ...formula(2, "1D466").childNodes);
    expect(anchorKeys(root, [{ id: "y", rendered: formula(99, "1D466"), occurrence: 0 }])).toEqual(["y"]);
    expect(root.querySelector(".evowiki-key use")?.getAttribute("href")).toBe("#MJX-2-TEX-I-1D466");
  });
});

describe("anchoring against rendered text", () => {
  it("keeps a MathJax formula the same formula before and after it is typeset", () => {
    const formula = (cls: string): HTMLElement => {
      const root = node("div"), math = document.createElement("mjx-container"); math.className = cls;
      math.append(document.createElementNS("http://www.w3.org/2000/svg", "svg")); root.append("前", math, "后"); return root;
    };
    const root = formula("MathJax is-loaded");
    expect(anchorKeys(root, [{ id: "f", rendered: formula("MathJax"), occurrence: 0 }])).toEqual(["f"]);
  });
});

describe("points display", () => {
  it("keeps the skeleton and changes only classes/pressed state on toggle, preserving mastery folds", () => {
    const root = node("div"), heading = node("h2", "标题"), prose = node("p", "细节"), keyed = render("主线。解释 $z$。").firstElementChild!;
    anchorKeys(keyed as HTMLElement, [{ id: "k", rendered: render("主线。"), occurrence: 0 }]);
    const math = node("div", "x=1", "math-block"), figure = node("figure"), check = node("div", "检查题", "ew-check");
    figure.append(node("img"));
    const definition = node("div", "完整定义", "callout"); definition.dataset.callout = "definition";
    const folded = node("div", "", "callout is-collapsed"); folded.dataset.callout = "evowiki-known";
    folded.append(node("div", "已掌握", "callout-title"), node("div", "折叠内容", "callout-content"));
    root.append(heading, prose, keyed, math, figure, check, definition, folded);
    const page = node("div", "", "markdown-preview-sizer"); page.append(root); document.body.append(page);
    const view = createPointsView(document, page); const off = view.add(root); document.body.append(view.controls);
    const before = root.textContent, children = [...root.childNodes];
    const buttons = view.controls.querySelectorAll("button");
    expect([...buttons].map((b) => b.textContent)).toEqual(["全文", "要点"]);
    buttons[1]!.click(); expect(page.classList.contains("evowiki-points-on")).toBe(true);
    expect(root.classList.contains("evowiki-points")).toBe(false); // no per-block state: the stable root carries it
    expect(prose.classList.contains("evowiki-points-hide")).toBe(true);
    expect(getComputedStyle(prose).display).toBe("none");
    // A block Obsidian redraws (a fresh copy of the DOM, never passed to add again) is folded by the same root class.
    const redrawn = root.cloneNode(true) as HTMLElement; root.replaceWith(redrawn);
    expect(getComputedStyle(redrawn.querySelector(".evowiki-points-hide")!).display).toBe("none");
    redrawn.replaceWith(root);
    // While a lecture stands over the page the buttons say 全文.
    view.setLecture(true);
    expect([...buttons].map((b) => b.getAttribute("aria-pressed"))).toEqual(["true", "false"]);
    view.setLecture(false);
    expect([...buttons].map((b) => b.getAttribute("aria-pressed"))).toEqual(["false", "true"]);
    for (const e of [heading, math, check, definition]) expect(e.classList.contains("evowiki-points-keep")).toBe(true);
    expect(figure.classList.contains("evowiki-points-fig")).toBe(true);
    expect(getComputedStyle(figure).display).toBe("none");
    expect(prose.classList.contains("evowiki-points-trail")).toBe(false);
    expect(keyed.classList.contains("evowiki-points-partial")).toBe(true);
    expect(keyed.querySelector(".math-inline")?.classList.contains("evowiki-points-hide")).toBe(true);
    expect(folded.classList.contains("is-collapsed")).toBe(true);
    buttons[0]!.click(); expect(page.classList.contains("evowiki-points-on")).toBe(false);
    expect(root.textContent).toBe(before); expect([...root.childNodes]).toEqual(children);
    buttons[1]!.click(); off(); view.destroy(); expect(root.querySelector(".evowiki-points-hide")).toBeNull();
    expect(page.classList.contains("evowiki-points-on")).toBe(false);
  });
});

const TALK: LectureBeat[] = [{ section: "s", say: "先想一个例子。", board: "", point: "" }, { section: "s", say: "写下来。", board: "关键 **English**", point: "关键" }];

async function fixture(keys = true, deferred = false, content?: { body: string; role?: SectionRole }) {
  const s = setup(); await firstPage(s.c);
  if (s.c.state.page.kind !== "open") throw new Error("no page");
  const original = s.c.state.page.page;
  const body = content?.body ?? "先解释。\n\n关键 **English** $x$。\n\n最后解释。";
  const section = { ...original.sections[0]!, id: "s", role: content?.role ?? ("explain" as const), heading: "概念", body, note_body: null, cue: "", folded: false,
    keys: keys ? [{ id: "k", quote: "关键 **English** $x$。", occurrence: 0 }] : [] };
  const page = { ...original, collapsed: false, sections: [section], diff: null };
  const state: WikiState = { ...s.c.state, page: { ...s.c.state.page, page } };
  const listeners = new Set<() => void>();
  const source: { current: ReadingHub["current"] } = { current: deferred ? null : { state, prepareLecture: () => Promise.resolve(TALK) } };
  const hub: ReadingHub = { get current() { return source.current; }, owns: () => true, subscribe: (f) => { listeners.add(f); return () => { listeners.delete(f); }; } };
  const publish = async (next: WikiState = state): Promise<void> => {
    source.current = { ...source.current, state: next }; for (const listener of listeners) listener();
    for (let i = 0; i < 10; i++) await Promise.resolve();
  };
  const text = renderWikiNote(toWikiNoteInput(page, new NameBook())).markdown;
  const lines = text.split("\n"), root = node("div", "", "markdown-preview-sizer"), view = node("div", "", "markdown-preview-view"), pane = node("div");
  view.append(root); pane.append(view); document.body.append(pane);
  const children: MarkdownRenderChild[] = [];
  const processor = readingPostProcessor(hub, (md, into) => { into.append(...render(md).childNodes); return Promise.resolve(); });
  const process = async (line: string, shown = line, source = text): Promise<HTMLElement> => {
    const block = render(shown); root.append(block); const length = line.split("\n").length;
    const at = lines.findIndex((_, index) => lines.slice(index, index + length).join("\n") === line);
    const ctx = { sourcePath: "test.md", getSectionInfo: () => ({ text: source, lineStart: at, lineEnd: at + length - 1 }), addChild: (c: MarkdownRenderChild) => children.push(c) } as unknown as MarkdownPostProcessorContext;
    await processor(block, ctx); return block;
  };
  const stage = (): HTMLElement | null => pane.querySelector(".evowiki-lecture-stage");
  const button = (label: string): HTMLButtonElement => [...pane.querySelectorAll<HTMLButtonElement>(".evowiki-points-controls button")].find((b) => b.textContent === label)!;
  const play = async (): Promise<void> => { button("讲课").click(); for (let n = 0; n < 20; n++) await Promise.resolve(); };
  return { ...s, processor, page, hub, source, state, listeners, text, root, children, process, publish, stage, button, play };
}

describe("Reading-view postprocessor", () => {
  it("plays the page's talk over the page without touching it or the note, and restores the chosen view", async () => {
    const f = await fixture(); await f.process("先解释。"); await f.process("关键 **English** $x$。");
    const writes = f.sync.runs.length, modes = (): (string | null)[] => ["全文", "要点"].map((b) => f.button(b).getAttribute("aria-pressed"));
    f.button("要点").click(); const before = f.root.textContent, blocks = [...f.root.children];
    await f.play();
    expect(f.stage()!.querySelector("h2")!.textContent).toBe("概念");
    expect(f.stage()!.querySelector(".evowiki-lecture-narration")!.textContent).toBe("先想一个例子。");
    // While it plays the buttons report 全文, and 要点 comes back with the exit.
    expect(modes()).toEqual(["true", "false"]);
    f.button("下一步").click(); for (let n = 0; n < 20; n++) await Promise.resolve();
    expect(f.stage()!.querySelector(".evowiki-lecture-item .evowiki-key")!.textContent).toBe("关键");
    f.button("退出").click();
    expect(f.stage()).toBeNull(); expect(modes()).toEqual(["false", "true"]);
    expect(f.root.textContent).toBe(before); expect([...f.root.children]).toEqual(blocks); expect(f.sync.runs.length).toBe(writes);
    // 要点 chosen during playback ends it.
    await f.play(); f.root.ownerDocument.querySelector<HTMLButtonElement>(".evowiki-points-controls > button:nth-of-type(2)")!.click();
    expect(f.stage()).toBeNull();
    f.children.forEach((c) => c.unload()); expect(f.root.querySelector(".evowiki-lecture-controls")).toBeNull();
  });

  it("keeps playing when Obsidian unloads the page's blocks, and closes the page view after it", async () => {
    const f = await fixture(); await f.process("先解释。"); await f.play();
    f.children.forEach((c) => c.unload()); expect(f.stage()).not.toBeNull();
    f.button("退出").click(); expect(f.stage()).toBeNull(); expect(f.root.querySelector(".evowiki-points-controls")).toBeNull();
  });

  it.each(["unload", "file change"])("ends when the tab shows another note (%s)", async (how) => {
    const f = await fixture(); let shown = "test.md"; const listeners = new Set<() => void>();
    f.hub.fileOf = () => shown; f.hub.onFileChange = (fn) => { listeners.add(fn); return () => { listeners.delete(fn); }; };
    await f.process("先解释。"); await f.play();
    listeners.forEach((fn) => fn()); expect(f.stage()).not.toBeNull(); // the same note: nothing changes
    shown = "其他笔记.md";
    if (how === "unload") f.children.forEach((c) => c.unload()); else listeners.forEach((fn) => fn());
    expect(f.stage()).toBeNull();
    f.children.forEach((c) => c.unload()); expect(listeners.size).toBe(0);
  });

  it("takes its controls away when the plugin is unloaded, and hides those an older version left", async () => {
    const f = await fixture(), shown = (): number => f.root.querySelectorAll(".evowiki-points-controls:not([hidden])").length;
    const left = node("div", "讲课", "evowiki-points-controls"); f.root.append(left);
    await f.process("先解释。"); expect(left.hidden).toBe(true); expect(shown()).toBe(1);
    f.processor.dispose(); expect(shown()).toBe(0);
    await Promise.resolve(); expect(shown()).toBe(0);                    // nothing puts them back
    await f.process("最后解释。"); expect(shown()).toBe(0);               // a late run of the unloaded plugin draws nothing
    f.children.forEach((c) => c.unload());
  });

  it("stops when the page's text changes", async () => {
    const f = await fixture(); await f.process("关键 **English** $x$。"); await f.play(); expect(f.stage()).not.toBeNull();
    const old = f.hub.current!.state; if (old.page.kind !== "open") throw new Error("not open");
    await f.publish({ ...old, page: { ...old.page, page: { ...f.page, sections: [{ ...f.page.sections[0]!, body: "新正文。", keys: [] }] } } });
    expect(f.stage()).toBeNull(); expect(f.root.querySelector(".evowiki-lecture-controls")).toBeNull();
    f.children.forEach((c) => c.unload());
  });
  it("maps a paragraph when Obsidian renders a section in separate chunks; toggle never writes the note", async () => {
    const f = await fixture();
    const writes = f.sync.runs.length;
    const first = await f.process("先解释。");
    const key = await f.process("关键 **English** $x$。");
    const last = await f.process("最后解释。");
    expect(key.querySelector("[data-key-id='k']")).not.toBeNull();
    f.root.querySelectorAll<HTMLButtonElement>(".evowiki-points-controls button")[1]!.click();
    expect(f.root.classList.contains("evowiki-points-on")).toBe(true);
    expect([first, key, last].some((b) => b.classList.contains("evowiki-points"))).toBe(false);
    expect(f.sync.runs.length).toBe(writes);
    for (const child of f.children) child.unload();
    expect(f.root.querySelector(".evowiki-points-controls")).toBeNull();
    expect(f.listeners.size).toBe(0);
  });

  it("offers only 讲课 without annotations, and nothing when the note was hand edited", async () => {
    const old = await fixture(false); await old.process("关键 **English** $x$。");
    const buttons = [...old.root.querySelectorAll<HTMLButtonElement>(".evowiki-points-controls button")].filter((b) => !b.hidden && !b.closest("[hidden]"));
    expect(buttons.map((b) => b.textContent)).toEqual(["讲课"]);
    const edited = await fixture(); await edited.process("关键 **English** $x$。", undefined, edited.text.replace("先解释。", "我改了。"));
    expect(edited.root.querySelector(".evowiki-key")).toBeNull(); expect(edited.root.querySelector(".evowiki-points-controls")).toBeNull();
  });

  it("anchors a key in a section that has a fill-in blank (the note writes it escaped, the key's text is as stored)", async () => {
    const f = await fixture(true, false, { body: "先解释 ____ 填空。\n\n关键 **English** $x$。\n\n最后解释。" });
    await f.process("先解释 \\_\\_\\_\\_ 填空。", "先解释 ____ 填空。");
    const key = await f.process("关键 **English** $x$。");
    expect(key.querySelector("[data-key-id='k']")).not.toBeNull();
    expect(f.root.querySelector(".evowiki-points-controls")).not.toBeNull();
    f.children.forEach((c) => c.unload());
  });

  it("anchors a key in the first chunk, which Obsidian renders together with the start marker line", async () => {
    const f = await fixture(true, false, { body: "关键 **English** $x$。\n\n最后解释。", role: "organizer" });
    const block = await f.process("%% evowiki:start %%\n关键 **English** $x$。", "关键 **English** $x$。");
    expect([...block.querySelectorAll("[data-key-id='k']")].map((e) => e.textContent).join("")).toBe("关键 English x。");
    f.children.forEach((c) => c.unload());
  });

  it("waits for asynchronously loaded page data and invalidates an old body before its note remounts", async () => {
    const f = await fixture(true, true);
    const block = await f.process("关键 **English** $x$。");
    expect(block.querySelector(".evowiki-key")).toBeNull();
    await f.publish();
    expect(block.querySelector("[data-key-id='k']")).not.toBeNull();
    expect(f.root.querySelector(".evowiki-points-controls")).not.toBeNull();
    const old = f.hub.current!.state;
    if (old.page.kind !== "open") throw new Error("not open");
    await f.publish({ ...old, page: { ...old.page, page: { ...f.page, sections: [{ ...f.page.sections[0]!, body: "改写正文。", keys: [] }] } } });
    expect(block.querySelector(".evowiki-key")).toBeNull();
    expect(f.root.querySelector(".evowiki-points-controls")).toBeNull();
    f.children.forEach((c) => c.unload());
  });

  it("handles concurrent duplicate post-processor runs on the same element without dropping key sentences", async () => {
    const f = await fixture();
    const line = "关键 **English** $x$。";
    const block = render(line);
    f.root.append(block);
    const lines = f.text.split("\n");
    const at = lines.indexOf(line);
    const makeCtx = () => ({ sourcePath: "test.md", getSectionInfo: () => ({ text: f.text, lineStart: at, lineEnd: at }), addChild: (c: MarkdownRenderChild) => f.children.push(c) }) as unknown as MarkdownPostProcessorContext;
    let releaseFirst!: () => void;
    let calls = 0;
    const processor = readingPostProcessor(f.hub, async (md, into) => {
      calls++;
      if (calls === 1) await new Promise<void>((r) => { releaseFirst = r; });
      into.append(...render(md).childNodes);
    });
    const warn = vi.spyOn(console, "warn").mockImplementation(() => undefined);
    const added = vi.spyOn(block, "addEventListener"), removed = vi.spyOn(block, "removeEventListener");
    const firstRun = processor(block, makeCtx());
    const secondRun = processor(block, makeCtx());
    await secondRun;
    releaseFirst();
    await firstRun;
    expect(warn).not.toHaveBeenCalled();
    expect(block.querySelectorAll(".evowiki-key").length).toBeGreaterThan(0);
    // A new page version re-runs both processors; each mount is released exactly once.
    const old = f.hub.current!.state;
    if (old.page.kind !== "open") throw new Error("not open");
    const section = f.page.sections[0]!;
    await f.publish({ ...old, page: { ...old.page, page: { ...f.page, sections: [{ ...section, fingerprint: "改过" }] } } });
    expect(block.querySelectorAll(".evowiki-key").length).toBeGreaterThan(0);
    f.children.forEach((c) => c.unload());
    const clicks = (spy: typeof added): number => spy.mock.calls.filter(([type]) => type === "click").length;
    expect(clicks(added)).toBeGreaterThan(1);
    expect(clicks(removed)).toBe(clicks(added));
    expect(block.querySelector(".evowiki-key")).toBeNull();
  });

  it("C34 updates points controls aria-label and button labels reactively on language change", () => {
    const page = node("div", "", "markdown-preview-sizer");
    document.body.append(page);
    const view = createPointsView(document, page);
    page.append(view.controls);
    const buttons = [...view.controls.querySelectorAll("button")];
    expect(view.controls.getAttribute("aria-label")).toBe("阅读视图");
    expect(buttons.map((b) => b.textContent)).toEqual(["全文", "要点"]);

    setUiLanguage("en");
    expect(view.controls.getAttribute("aria-label")).toBe("Reading view");
    expect(buttons.map((b) => b.textContent)).toEqual(["Full text", "Key points"]);

    setUiLanguage("zh");
    expect(view.controls.getAttribute("aria-label")).toBe("阅读视图");
    expect(buttons.map((b) => b.textContent)).toEqual(["全文", "要点"]);
    view.destroy();
  });

  it("C34 uses localized reading.notConnected when preparing lecture while disconnected", async () => {
    const f = await fixture(false);
    setUiLanguage("en");
    await f.process("关键 **English** $x$。");
    // Disconnect hub so prepareLecture is absent
    f.source.current = null;
    const start = [...f.root.querySelectorAll<HTMLButtonElement>(".evowiki-lecture-controls button")].find((b) => b.textContent === "Start lecture")!;
    start.click();
    await vi.waitFor(() => expect(f.root.querySelector<HTMLElement>('.evowiki-lecture-controls [role="alert"]')?.hidden).toBe(false));
    expect(f.root.querySelector(".evowiki-lecture-controls .ew-tipbox")?.textContent).toBe("EvoWiki is not connected yet");
    f.children.forEach((c) => c.unload());
  });
});
