import { afterEach, describe, expect, it, vi } from "vitest";
import { MarkdownRenderChild, type MarkdownPostProcessorContext } from "obsidian";
import { firstPage, setup } from "../controller-test-kit";
import { NameBook } from "../names";
import { toWikiNoteInput } from "../note-input";
import { renderWikiNote } from "../note/format";
import type { WikiState } from "../state";
import type { LectureBeat, LectureTarget, SectionRole } from "../schema";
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

afterEach(() => { document.body.replaceChildren(); vi.restoreAllMocks(); });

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

describe("points display", () => {
  it("keeps the skeleton and changes only classes/pressed state on toggle, preserving mastery folds", () => {
    const root = node("div"), heading = node("h2", "标题"), prose = node("p", "细节"), keyed = render("主线。解释 $z$。").firstElementChild!;
    anchorKeys(keyed as HTMLElement, [{ id: "k", rendered: render("主线。"), occurrence: 0 }]);
    const math = node("div", "x=1", "math-block"), figure = node("figure"), check = node("div", "检查题", "ew-check");
    figure.append(node("img"));
    const definition = node("div", "完整定义", "callout"); definition.dataset.callout = "definition";
    const folded = node("div", "", "callout is-collapsed"); folded.dataset.callout = "evowiki-known";
    folded.append(node("div", "已掌握", "callout-title"), node("div", "折叠内容", "callout-content"));
    root.append(heading, prose, keyed, math, figure, check, definition, folded); document.body.append(root);
    const view = createPointsView(document); const off = view.add(root); document.body.append(view.controls);
    const before = root.textContent, children = [...root.childNodes];
    const buttons = view.controls.querySelectorAll("button");
    expect([...buttons].map((b) => b.textContent)).toEqual(["全文", "要点"]);
    buttons[1]!.click(); expect(root.classList.contains("evowiki-points")).toBe(true);
    expect(prose.classList.contains("evowiki-points-hide")).toBe(true);
    expect(getComputedStyle(prose).display).toBe("none");
    for (const e of [heading, math, check, definition]) expect(e.classList.contains("evowiki-points-keep")).toBe(true);
    expect(figure.classList.contains("evowiki-points-fig")).toBe(true);
    expect(getComputedStyle(figure).display).toBe("none");
    expect(prose.classList.contains("evowiki-points-trail")).toBe(false);
    expect(keyed.classList.contains("evowiki-points-partial")).toBe(true);
    expect(keyed.querySelector(".math-inline")?.classList.contains("evowiki-points-hide")).toBe(true);
    expect(folded.classList.contains("is-collapsed")).toBe(true);
    buttons[0]!.click(); expect(root.classList.contains("evowiki-points")).toBe(false);
    expect(root.textContent).toBe(before); expect([...root.childNodes]).toEqual(children);
    off(); view.destroy(); expect(root.querySelector(".evowiki-points-hide")).toBeNull();
  });
});

async function fixture(keys = true, deferred = false, narration = false,
  content?: { body: string; render: (md: string) => HTMLElement; targets: LectureTarget[]; beats: LectureBeat[]; role?: SectionRole }) {
  const s = setup(); await firstPage(s.c);
  if (s.c.state.page.kind !== "open") throw new Error("no page");
  const original = s.c.state.page.page;
  const body = content?.body ?? "先解释。\n\n关键 **English** $x$。\n\n最后解释。";
  const lecture: LectureBeat[] = keys ? [{ id: "board-k", kind: "board", target_ids: ["k"], narration: "", ink: "none", keep: false }] : [];
  if (narration) lecture.push({ id: "say", kind: "narration", target_ids: ["k"], narration: "关键句说明了这个结论。", ink: "line", keep: true });
  const section = { ...original.sections[0]!, id: "s", role: content?.role ?? ("explain" as const), heading: "概念", body, note_body: null, cue: "", folded: false,
    keys: keys ? [{ id: "k", quote: "关键 **English** $x$。", occurrence: 0 }] : [], lecture_beats: content?.beats ?? lecture, lecture_targets: content?.targets ?? [] };
  const page = { ...original, collapsed: false, sections: [section], diff: null };
  const state: WikiState = { ...s.c.state, page: { ...s.c.state.page, page } };
  const listeners = new Set<() => void>();
  const source: { current: ReadingHub["current"] } = { current: deferred ? null : { state } };
  const hub: ReadingHub = { get current() { return source.current; }, owns: () => true, subscribe: (f) => { listeners.add(f); return () => { listeners.delete(f); }; } };
  const publish = async (next: WikiState = state): Promise<void> => {
    source.current = { state: next }; for (const listener of listeners) listener();
    for (let i = 0; i < 10; i++) await Promise.resolve();
  };
  const text = renderWikiNote(toWikiNoteInput(page, new NameBook())).markdown;
  const lines = text.split("\n"), root = node("div", "", "markdown-preview-sizer"); document.body.append(root);
  const children: MarkdownRenderChild[] = [];
  const renderChunk = content?.render ?? render;
  const processor = readingPostProcessor(hub, (md, into) => { into.append(...renderChunk(md).childNodes); return Promise.resolve(); });
  const process = async (line: string, shown = line, source = text): Promise<HTMLElement> => {
    const block = renderChunk(shown); root.append(block); const length = line.split("\n").length;
    const at = lines.findIndex((_, index) => lines.slice(index, index + length).join("\n") === line);
    const ctx = { sourcePath: "test.md", getSectionInfo: () => ({ text: source, lineStart: at, lineEnd: at + length - 1 }), addChild: (c: MarkdownRenderChild) => children.push(c) } as unknown as MarkdownPostProcessorContext;
    await processor(block, ctx); return block;
  };
  return { ...s, page, hub, source, state, listeners, text, root, children, process, publish };
}

describe("Reading-view postprocessor", () => {
  it("maps exact rendered MathJax, native definitions and stored figure fences to whole board items", async () => {
    const quotes = ["$$x=1$$", "> [!definition] 定义\n> 定义正文。", "```evowiki-image\nasset: image-1\n```"];
    const targets: LectureTarget[] = quotes.map((quote, i) => ({ id: `block-${i}`, quote, occurrence: 0, kind: (["math", "definition", "figure"] as const)[i]! }));
    const beats: LectureBeat[] = targets.map((t) => ({ id: t.id, kind: "board", target_ids: [t.id], narration: "", ink: "none", keep: false }));
    const blockRender = (md: string): HTMLElement => {
      const root = node("div");
      if (md.startsWith("$$")) { const math = node("div", "", "math math-block"), mjx = node("mjx-container", "x=1"); mjx.setAttribute("display", "true"); math.append(mjx); root.append(math); }
      else if (md.startsWith("> [!definition]")) { const callout = node("div", "", "callout"); callout.dataset.callout = "definition"; callout.append(node("div", "定义", "callout-title"), node("p", "定义正文。", "callout-content")); root.append(callout); }
      else { const figure = node("figure"), image = node("img"); image.setAttribute("src", "image-1.webp"); figure.append(image, node("figcaption", "示意图")); root.append(figure); }
      return root;
    };
    const f = await fixture(false, false, false, { body: quotes.join("\n\n"), targets, beats, render: blockRender });
    const chunks = []; for (const quote of quotes) chunks.push(await f.process(quote));
    f.root.querySelector<HTMLButtonElement>(".evowiki-lecture-controls button")!.click();
    expect(chunks[0]!.classList.contains("evowiki-lecture-pending")).toBe(false);
    expect(chunks[1]!.classList.contains("evowiki-lecture-pending")).toBe(true);
    const next = [...f.root.querySelectorAll<HTMLButtonElement>(".evowiki-lecture-controls button")].find((b) => b.textContent === "下一步")!;
    next.click(); expect(chunks[1]!.classList.contains("evowiki-lecture-pending")).toBe(false);
    next.click(); expect(chunks[2]!.classList.contains("evowiki-lecture-pending")).toBe(false);
    expect(chunks[2]!.querySelector("figcaption")?.classList.contains("evowiki-lecture-pending")).toBe(false);
    f.children.forEach((c) => c.unload());
  });
  it("mounts lecture beside points, plays across rendered chunks without a note write, and restores the chosen view", async () => {
    Object.defineProperty(Range.prototype, "getClientRects", { configurable: true, value: () => [new DOMRect(10, 20, 90, 20)] });
    const f = await fixture(true, false, true);
    const first = await f.process("先解释。"), key = await f.process("关键 **English** $x$。"), last = await f.process("最后解释。");
    const writes = f.sync.runs.length, before = f.root.textContent;
    const controls = f.root.querySelector<HTMLElement>(".evowiki-lecture-controls")!;
    const button = (text: string): HTMLButtonElement => [...controls.querySelectorAll("button")].find((b) => b.textContent === text)!;
    button("讲课").click();
    expect([first, key, last].map((b) => b.classList.contains("evowiki-lecture-pending"))).toEqual([false, true, true]);
    button("下一步").click();
    expect(key.classList.contains("evowiki-lecture-pending")).toBe(false);
    expect(f.root.querySelector(".evowiki-lecture-mark.line")).not.toBeNull();  // its key sentence
    button("下一步").click();
    expect(key.nextElementSibling?.textContent).toBe("关键句说明了这个结论。");
    button("上一步").click(); expect(f.root.querySelector(".evowiki-lecture-narration")).toBeNull();
    // A reader may choose 要点 during playback; exit happens before the new view is applied.
    f.root.querySelectorAll<HTMLButtonElement>(".evowiki-points-controls > button")[1]!.click();
    expect(f.root.querySelector(".evowiki-lecture-ink")).toBeNull();
    expect(key.classList.contains("evowiki-points")).toBe(true);
    button("讲课").click(); button("退出").click();
    expect(key.classList.contains("evowiki-points")).toBe(true);
    expect(f.root.textContent).toBe(before); expect(f.sync.runs.length).toBe(writes);
    f.children.forEach((c) => c.unload()); expect(f.root.querySelector(".evowiki-lecture-controls")).toBeNull();
  });

  it("stops an active lecture and removes its layer when the page version changes", async () => {
    const f = await fixture(); await f.process("关键 **English** $x$。");
    f.root.querySelector<HTMLButtonElement>(".evowiki-lecture-controls button")!.click();
    expect(f.root.querySelector(".evowiki-lecture-ink")).not.toBeNull();
    const old = f.hub.current!.state;
    if (old.page.kind !== "open") throw new Error("not open");
    await f.publish({ ...old, page: { ...old.page, page: { ...f.page, sections: [{ ...f.page.sections[0]!, body: "新正文。", keys: [], lecture_beats: [] }] } } });
    expect(f.root.querySelector(".evowiki-lecture-ink")).toBeNull();
    expect(f.root.querySelector(".evowiki-lecture-controls")).toBeNull();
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
    expect([first, key, last].every((b) => b.classList.contains("evowiki-points"))).toBe(true);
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

  it("prepares a keyless section on 讲课 (准备中), then plays its blocks with the fresh keys marked", async () => {
    Object.defineProperty(Range.prototype, "getClientRects", { configurable: true, value: () => [new DOMRect(10, 20, 90, 20)] });
    const f = await fixture(false);
    const first = await f.process("先解释。"); await f.process("关键 **English** $x$。");
    const beats: LectureBeat[] = [{ id: "b", kind: "board", target_ids: ["k"], narration: "", ink: "none", keep: false }];
    const prepared = { ...f.page, sections: [{ ...f.page.sections[0]!, keys: [{ id: "k", quote: "关键 **English** $x$。", occurrence: 0 }], lecture_beats: beats }] };
    let release!: () => void;
    const prepareLecture = vi.fn(async () => {
      await new Promise<void>((r) => { release = r; });
      if (f.state.page.kind !== "open") throw new Error("not open");
      await f.publish({ ...f.state, page: { ...f.state.page, page: prepared } });
    });
    f.source.current = { state: f.state, prepareLecture };
    const button = (text: string) => [...f.root.querySelectorAll<HTMLButtonElement>(".evowiki-lecture-controls button")].find((b) => b.textContent === text);
    button("讲课")!.click();
    expect(prepareLecture).toHaveBeenCalledWith(f.page.page_id, "s");
    expect(button("准备中")?.disabled).toBe(true);
    expect(first.classList.contains("evowiki-lecture-pending")).toBe(false);
    release();
    await vi.waitFor(() => expect(f.root.querySelector(".evowiki-lecture-active")).not.toBeNull());
    expect(first.classList.contains("evowiki-lecture-pending")).toBe(false);
    expect(f.root.querySelector(".evowiki-lecture-mark")).toBeNull();
    button("下一步")!.click();
    expect(f.root.querySelector(".evowiki-lecture-mark.line")).not.toBeNull();
    expect(button("下一步")?.disabled).toBe(true);
    f.children.forEach((c) => c.unload());
  });

  it("anchors a key in the first chunk, which Obsidian renders together with the start marker line", async () => {
    const beats: LectureBeat[] = [{ id: "board-k", kind: "board", target_ids: ["k"], narration: "", ink: "none", keep: false }];
    const f = await fixture(true, false, false, { body: "关键 **English** $x$。\n\n最后解释。", render, targets: [], beats, role: "organizer" });
    const block = await f.process("%% evowiki:start %%\n关键 **English** $x$。", "关键 **English** $x$。");
    expect([...block.querySelectorAll("[data-key-id='k']")].map((e) => e.textContent).join("")).toBe("关键 English x。");
    f.children.forEach((c) => c.unload());
  });

  it("a failed preparation says so and plays the blocks without keys", async () => {
    const f = await fixture(false);
    const first = await f.process("先解释。");
    f.source.current = { state: f.state, prepareLecture: () => Promise.reject(new Error("模型没有返回")) };
    [...f.root.querySelectorAll<HTMLButtonElement>(".evowiki-lecture-controls button")].find((b) => b.textContent === "讲课")!.click();
    await vi.waitFor(() => expect(f.root.querySelector(".evowiki-lecture-error")?.textContent).toContain("讲课准备失败，请重试"));
    expect(f.root.querySelector(".evowiki-lecture-active")).not.toBeNull();
    expect(first.classList.contains("evowiki-lecture-pending")).toBe(false);
    expect(f.root.querySelector(".evowiki-lecture-mark")).toBeNull();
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

  it("handles concurrent duplicate post-processor runs on the same element without dropping lecture targets", async () => {
    const f = await fixture(true, false, true);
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
    const lecBtn = [...f.root.querySelectorAll<HTMLButtonElement>(".evowiki-lecture-controls button")].find((b) => b.textContent === "讲课")!;
    lecBtn.click();
    expect(f.root.querySelector(".evowiki-lecture-controls")?.classList.contains("evowiki-lecture-active")).toBe(true);
    // A new page version re-runs both processors; each mount is released exactly once.
    const old = f.hub.current!.state;
    if (old.page.kind !== "open") throw new Error("not open");
    const section = f.page.sections[0]!;
    await f.publish({ ...old, page: { ...old.page, page: { ...f.page, sections: [{ ...section, lecture_beats: section.lecture_beats.map((b) => ({ ...b, narration: b.narration && "新的旁白。" })) }] } } });
    expect(f.root.querySelector(".evowiki-lecture-ink")).toBeNull();
    expect(block.querySelectorAll(".evowiki-key").length).toBeGreaterThan(0);
    f.children.forEach((c) => c.unload());
    const clicks = (spy: typeof added): number => spy.mock.calls.filter(([type]) => type === "click").length;
    expect(clicks(added)).toBeGreaterThan(1);
    expect(clicks(removed)).toBe(clicks(added));
    expect(block.querySelector(".evowiki-key")).toBeNull();
  });
});
