import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { OfflineError } from "../../api/errors";
import type { LectureBeat } from "../schema";
import { isFolded, targetRects } from "./geometry";
import { LectureInk } from "./ink";
import { createLectureView, LecturePlayer, type LectureSection } from "./player";

function element(tag: string, text = "", cls = ""): HTMLElement {
  const e = document.createElement(tag); e.textContent = text; e.className = cls; return e;
}
const box = (x = 50, y = 80, width = 120, height = 20): DOMRect => new DOMRect(x, y, width, height);
const beat = (id: string, target: string, kind: LectureBeat["kind"] = "board", ink: LectureBeat["ink"] = "none", keep = false): LectureBeat => ({
  id, kind, target_ids: [target], narration: kind === "narration" ? `${id} 独立旁白。` : "", ink, keep,
});
class Observer {
  static instances: Observer[] = [];
  readonly observe = vi.fn(); readonly disconnect = vi.fn();
  constructor(readonly callback: ResizeObserverCallback) { Observer.instances.push(this); }
  fire(): void { this.callback([], this as unknown as ResizeObserver); }
}
/** A rendered section as Obsidian draws it: one div per block (heading, two paragraphs, a list, a display formula). */
function fixture(beats: LectureBeat[] = [beat("say", "k1", "narration", "line")]) {
  const leaf = element("div", "", "workspace-leaf mod-active"), root = element("div");
  const block = (...children: (Node | string)[]): HTMLElement => { const d = element("div"); d.append(...children); return d; };
  const k1 = element("span", "关键句一。", "evowiki-key"), k2 = element("span", "关键句二。", "evowiki-key");
  const p1 = element("p"); p1.append("背景。", k1, "细节。");
  const p2 = element("p"); p2.append(k2);
  const li1 = element("li", "第一项"), li2 = element("li", "第二项"), ul = element("ul"); ul.append(li1, li2);
  const math = element("mjx-container"); math.append(element("span", "x"));
  const heading = block(element("h2", "概念")), b1 = block(p1), b2 = block(p2), list = block(ul), formula = block(math);
  const after = element("div", "这页内容对你有帮助吗？");
  root.append(heading, b1, b2, list, formula, after); leaf.append(root); document.body.append(leaf);
  const data: LectureSection = { id: "s", roots: [heading, b1, b2, list, formula], beats, keyIds: ["k1", "k2"],
    targets: new Map([["k1", [k1]], ["k2", [k2]], ["m", [math]]]) };
  const sections = [data]; const player = new LecturePlayer(root, () => sections);
  return { leaf, root, heading, b1, b2, list, li1, li2, formula, math, after, k1, k2, data, sections, player };
}
const pending = (e: HTMLElement): boolean => e.classList.contains("evowiki-lecture-pending");
function key(value: string, target: EventTarget = document): KeyboardEvent {
  const e = new KeyboardEvent("keydown", { key: value, bubbles: true, cancelable: true }); target.dispatchEvent(e); return e;
}
beforeEach(() => {
  Observer.instances = [];
  vi.stubGlobal("ResizeObserver", Observer);
  vi.stubGlobal("requestAnimationFrame", (fn: FrameRequestCallback) => window.setTimeout(() => fn(0), 0));
  vi.stubGlobal("cancelAnimationFrame", (id: number) => window.clearTimeout(id));
  Object.defineProperty(Range.prototype, "getClientRects", { configurable: true, value: vi.fn(() => [box()]) });
});
afterEach(() => { document.body.replaceChildren(); vi.restoreAllMocks(); vi.unstubAllGlobals(); vi.useRealTimers(); });

describe("lecture playback", () => {
  it("a lost connection ends preparation after the first failed section and allows another lecture", async () => {
    const f = fixture([]);
    const sections = ["s1", "s2"].map((id) => ({ ...f.data, id, needsKeys: true }));
    const prepare = vi.fn((id: string) => {
      sections.find((s) => s.id === id)!.needsKeys = false;
      return Promise.resolve();
    }).mockRejectedValueOnce(new OfflineError());
    const view = createLectureView(f.root, () => sections, { prepare });
    const button = (text: string) => [...view.controls.querySelectorAll("button")].find((b) => b.textContent === text)!;
    button("讲课").click();
    expect(button("准备中").disabled).toBe(true);
    await vi.waitFor(() => expect(view.player.active).toBe(true));
    expect(view.controls.querySelector<HTMLElement>('[role="alert"]')!.hidden).toBe(false);
    expect(prepare.mock.calls).toEqual([["s1"]]);
    button("退出").click();
    expect(button("讲课").disabled).toBe(false);
    button("讲课").click();
    await vi.waitFor(() => expect(view.player.active).toBe(true));
    expect(prepare.mock.calls).toEqual([["s1"], ["s1"], ["s2"]]);
    expect(view.controls.querySelector<HTMLElement>('[role="alert"]')!.hidden).toBe(true);
    view.destroy();
  });

  it("shows whole blocks in reading order (heading with the first one, list items one by one), the page's tail at the end", () => {
    const f = fixture([]); f.b1.classList.add("evowiki-points");
    f.player.start();
    expect(f.player.total).toBe(5);
    expect([f.heading, f.b1].map(pending)).toEqual([false, false]);
    expect([f.b2, f.list, f.formula, f.after].map(pending)).toEqual([true, true, true, true]);
    expect(f.b1.classList.contains("evowiki-points")).toBe(false);   // 要点's in-paragraph hiding is off: the whole paragraph shows
    expect(f.root.querySelector(".evowiki-lecture-mark.line")).not.toBeNull(); // its key sentence is underlined
    f.player.next(); expect(pending(f.b2)).toBe(false); expect(f.b1.classList.contains("evowiki-lecture-past")).toBe(true);
    f.player.next(); expect([pending(f.list), pending(f.li1), pending(f.li2)]).toEqual([false, false, true]);
    expect(f.root.querySelector(".evowiki-lecture-mark")).toBeNull();
    f.player.next(); expect(pending(f.li2)).toBe(false);
    f.player.next(); expect(pending(f.formula)).toBe(false); expect(pending(f.after)).toBe(false);
    f.player.back(); expect(pending(f.after)).toBe(true);
    f.player.exit(); expect(f.player.active).toBe(false);
    expect(f.b1.classList.contains("evowiki-points")).toBe(true);
    expect(f.root.querySelector(".evowiki-lecture-pending, .evowiki-lecture-past")).toBeNull();
    expect(f.root.querySelector(".evowiki-lecture-ink")).toBeNull(); expect(Observer.instances[0]!.disconnect).toHaveBeenCalledOnce();
  });

  it("puts a model narration right under the block holding its targets, with its ink, and removes it on the next step", () => {
    const f = fixture([beat("on-formula", "m", "narration", "box"), beat("say", "k1", "narration", "line")]);
    vi.spyOn(f.math, "getBoundingClientRect").mockReturnValue(box(60, 150, 200, 40));
    f.player.start(); f.player.next();
    expect(f.b1.nextElementSibling?.textContent).toBe("say 独立旁白。");
    expect(f.root.querySelector(".evowiki-lecture-mark.line")).not.toBeNull();
    f.player.next(); expect(f.root.querySelector(".evowiki-lecture-narration")).toBeNull();
    while (f.player.index < f.player.total - 1) f.player.next();
    expect(f.formula.nextElementSibling?.textContent).toBe("on-formula 独立旁白。");
    expect(f.root.querySelector(".evowiki-lecture-mark.box")).not.toBeNull();
    f.player.exit();
  });

  it("scopes keyboard controls to the active leaf, ignores typing, and removes handlers on exit", () => {
    const f = fixture(); f.player.start();
    f.leaf.classList.remove("mod-active"); expect(key("ArrowRight").defaultPrevented).toBe(false); expect(f.player.index).toBe(0);
    f.leaf.classList.add("mod-active");
    const input = element("input"); f.root.append(input); key(" ", input); expect(f.player.index).toBe(0);
    expect(key(" ").defaultPrevented).toBe(true); expect(f.player.index).toBe(1);
    key("ArrowRight"); expect(f.player.index).toBe(2); key("ArrowLeft"); expect(f.player.index).toBe(1);
    expect(key("Escape").defaultPrevented).toBe(true); expect(f.player.active).toBe(false);
    expect(key("ArrowRight").defaultPrevented).toBe(false); expect(f.player.index).toBe(-1);
  });

  it("advances on a click in the page, preserves interactive clicks, and returns to the normal page after completion", () => {
    const f = fixture([]); f.player.start();
    const link = element("a", "原文"); f.root.append(link); link.click(); expect(f.player.index).toBe(0);
    f.k1.click(); expect(f.player.index).toBe(1);
    for (let i = 0; i < 4; i++) f.player.next();
    expect(f.player.active).toBe(false); expect(f.root.querySelector(".evowiki-lecture-ink")).toBeNull();
    f.k1.click(); expect(f.player.index).toBe(-1);
  });

  it("keeps retained ink through later steps, removes it when rewinding past it, and clears everything on exit", () => {
    const f = fixture([beat("keep", "k1", "narration", "box", true), beat("hl", "k1", "narration", "hl")]);
    f.player.start(); f.player.next(); f.player.next();
    expect(f.root.querySelector(".evowiki-lecture-mark.box")).not.toBeNull(); expect(f.root.querySelector(".evowiki-lecture-mark.hl")).not.toBeNull();
    f.player.next(); expect(f.root.querySelector(".evowiki-lecture-mark.box")).not.toBeNull(); expect(f.root.querySelector(".evowiki-lecture-mark.hl")).toBeNull();
    f.player.back(); f.player.back(); f.player.back();
    expect(f.root.querySelector(".evowiki-lecture-mark.box")).toBeNull();
    f.player.exit(); expect(f.root.querySelector(".evowiki-lecture-ink")).toBeNull();
  });

  it("skips mastery-folded sections without changing their DOM fold state", () => {
    const f = fixture([]); const folded = element("div", "", "callout is-collapsed"), target = element("span", "已掌握"); folded.append(target); f.root.prepend(folded);
    f.sections.unshift({ id: "folded", roots: [folded], beats: [beat("skip", "folded", "narration")], targets: new Map([["folded", [target]]]) });
    f.player.start(); expect(f.player.total).toBe(5); expect(pending(folded)).toBe(false);
    f.player.exit(); expect(folded.className).toBe("callout is-collapsed");
  });

  it("drops a narration whose target is not rendered, with a warning, instead of pointing at another target", () => {
    const warning = vi.spyOn(console, "warn").mockImplementation(() => undefined);
    const f = fixture([beat("invalid", "missing", "narration", "dot")]);
    f.player.start(); expect(f.player.total).toBe(5);
    expect(warning).toHaveBeenCalledWith("EvoWiki: lecture target missing; beat dropped", "invalid"); f.player.exit();
  });

  it("keeps narration readable if its block is subsequently folded", () => {
    const f = fixture(); f.player.start(); f.b1.classList.add("callout", "is-collapsed"); f.player.next();
    expect(f.root.querySelector(":scope > .evowiki-lecture-narration")?.textContent).toBe("say 独立旁白。");
    expect(f.root.querySelector(".evowiki-lecture-mark")).toBeNull(); f.player.exit();
  });

  it("mounts only control labels, shows for any section with blocks, and disposes playback when the view is destroyed", () => {
    const f = fixture([]); const view = createLectureView(f.root, () => f.sections); document.body.append(view.controls);
    expect(view.controls.hidden).toBe(false);
    expect([...view.controls.querySelectorAll("button")].map((b) => b.textContent)).toEqual(["讲课", "上一步", "下一步", "退出"]);
    view.controls.querySelector("button")!.click(); expect(view.player.active).toBe(true);
    view.destroy(); expect(document.querySelector(".evowiki-lecture-controls")).toBeNull(); expect(document.querySelector(".evowiki-lecture-ink")).toBeNull();
  });

  it("temporarily pins virtualized offscreen blocks when revealed and unpins them on rewind or exit", () => {
    const f = fixture([]);
    const detached = element("div"); detached.append(element("p", "离屏段落。"));
    f.sections.push({ id: "s2", roots: [detached], beats: [], targets: new Map() });
    f.player.start();
    for (let i = 0; i < 5; i++) f.player.next();
    expect(detached.isConnected).toBe(true);
    expect(detached.parentElement).toBe(f.root);
    f.player.back(); expect(detached.isConnected).toBe(false);
    f.player.next(); expect(detached.isConnected).toBe(true);
    f.player.exit(); expect(detached.isConnected).toBe(false);
  });
});

describe("glyph geometry and ink lifecycle", () => {
  it("restarts in-flight laser travel at the new geometry when narration causes reflow", async () => {
    vi.useFakeTimers();
    const running: { frames: Keyframe[]; finish: () => void; cancel: ReturnType<typeof vi.fn> }[] = [];
    const animate = vi.fn((frames: Keyframe[]) => {
      let finish = (): void => undefined;
      const finished = new Promise<void>((resolve) => { finish = resolve; });
      const cancel = vi.fn(); running.push({ frames, finish, cancel });
      return { finished, cancel } as unknown as Animation;
    });
    Object.defineProperty(Element.prototype, "animate", { configurable: true, value: animate });
    const container = element("div"), target = element("span", "目标"); container.append(target); document.body.append(container);
    const range = vi.spyOn(Range.prototype, "getClientRects").mockReturnValue([box()] as unknown as DOMRectList);
    const ink = new LectureInk(container, container);
    try {
      ink.set([{ targets: [target], ink: "line", keep: false }]);
      // A browser ResizeObserver fires after the new narration has changed page height.
      vi.runOnlyPendingTimers();
      expect(animate).toHaveBeenCalledOnce();
      range.mockReturnValue([box(90, 110)] as unknown as DOMRectList);
      Observer.instances[0]!.fire(); vi.runOnlyPendingTimers();
      expect(animate).toHaveBeenCalledTimes(2);
      expect(running[0]!.cancel).toHaveBeenCalled();
      expect(running[1]!.frames[1]?.transform).toBe("translate(90px,132px)");
      running[1]!.finish(); await Promise.resolve(); await Promise.resolve();
      expect(ink.layer.querySelector<HTMLElement>(".line")?.style.left).toBe("90px");
      expect(animate).toHaveBeenCalledTimes(4); // renewed travel, ink draw and pointer tracing
      for (const animation of running) animation.finish();
      await Promise.resolve();
    } finally {
      ink.destroy(); delete (Element.prototype as Partial<Element>).animate;
    }
  });

  it("uses text ranges and one rendered MathJax container, in the scrolling container's coordinates", () => {
    const container = element("div"), text = element("span", "两行文字"), math = element("mjx-container"); math.append(element("span", "x")); container.append(text, math); document.body.append(container);
    container.scrollLeft = 7; container.scrollTop = 100;
    vi.spyOn(container, "getBoundingClientRect").mockReturnValue(box(10, 20, 500, 300));
    vi.spyOn(math, "getBoundingClientRect").mockReturnValue(box(60, 150, 200, 40));
    const ranges = vi.spyOn(Range.prototype, "getClientRects").mockReturnValue([box(50, 80, 100, 20), box(50, 100, 40, 20)] as unknown as DOMRectList);
    expect(targetRects([text, math], container)).toEqual([{ x: 47, y: 160, w: 100, h: 20 }, { x: 47, y: 180, w: 40, h: 20 }, { x: 57, y: 230, w: 200, h: 40 }]);
    expect(ranges).toHaveBeenCalledOnce(); text.remove(); expect(targetRects([text], container)).toEqual([]);
    container.classList.add("callout", "is-collapsed"); expect(isFolded(math)).toBe(true); expect(targetRects([math], container)).toEqual([]);
  });

  it("merges a target's pieces into one rect per line, and one box around the whole target", () => {
    const container = element("div"), target = element("span"); document.body.append(container); container.append(target);
    const a = element("span", "前半"), math = element("mjx-container"), b = element("span", "后半"); target.append(a, math, b);
    vi.spyOn(container, "getBoundingClientRect").mockReturnValue(box(0, 0, 500, 300));
    vi.spyOn(math, "getBoundingClientRect").mockReturnValue(box(80, 8, 30, 24));
    vi.spyOn(Range.prototype, "getClientRects")
      .mockReturnValueOnce([box(10, 10, 70, 20)] as unknown as DOMRectList)
      .mockReturnValueOnce([box(110, 10, 90, 20), box(10, 40, 60, 20)] as unknown as DOMRectList);
    expect(targetRects([target], container)).toEqual([{ x: 10, y: 8, w: 190, h: 24 }, { x: 10, y: 40, w: 60, h: 20 }]);
    vi.spyOn(Range.prototype, "getClientRects")
      .mockReturnValueOnce([box(10, 10, 70, 20)] as unknown as DOMRectList)
      .mockReturnValueOnce([box(110, 10, 90, 20), box(10, 40, 60, 20)] as unknown as DOMRectList);
    expect(targetRects([target, a], container, false)).toEqual([{ x: 10, y: 8, w: 190, h: 52 }]);
  });

  it.each(["dot", "line", "box", "hl"] as const)("creates %s ink and recomputes its position on reflow and scroll", (kind) => {
    vi.useFakeTimers(); const container = element("div"), target = element("span", "目标"); container.append(target); document.body.append(container);
    const range = vi.spyOn(Range.prototype, "getClientRects").mockReturnValue([box()] as unknown as DOMRectList);
    const ink = new LectureInk(container, container); ink.set([{ targets: [target], ink: kind, keep: true }], false);
    const first = ink.layer.querySelector<HTMLElement>(`.evowiki-lecture-mark.${kind}`)!; expect(first).not.toBeNull();
    expect(first.style.left).toBe(kind === "box" ? "38px" : "50px"); if (kind === "box") expect(first.querySelector("rect")?.getAttribute("pathLength")).toBe("1");
    range.mockReturnValue([box(90, 110)] as unknown as DOMRectList); Observer.instances[0]!.fire(); vi.runOnlyPendingTimers();
    expect(ink.layer.querySelector<HTMLElement>(`.${kind}`)?.style.left).toBe(kind === "box" ? "78px" : "90px");
    container.scrollTop = 40; container.dispatchEvent(new Event("scroll")); vi.runOnlyPendingTimers();
    expect(ink.layer.querySelector<HTMLElement>(`.${kind}`)?.style.top).toBe(kind === "box" ? "146px" : kind === "line" ? "171px" : "150px");
    ink.destroy(); expect(container.style.position).toBe(""); expect(container.querySelector(".evowiki-lecture-ink")).toBeNull();
    const calls = range.mock.calls.length; container.dispatchEvent(new Event("scroll")); vi.runOnlyPendingTimers(); expect(range.mock.calls.length).toBe(calls);
  });

  it("uses Web Animations for laser travel and drawing, and cancels animations on exit", async () => {
    const animations: { cancel: ReturnType<typeof vi.fn>; finished: Promise<void> }[] = [];
    const animate = vi.fn(() => { const a = { cancel: vi.fn(), finished: Promise.resolve() }; animations.push(a); return a as unknown as Animation; });
    Object.defineProperty(Element.prototype, "animate", { configurable: true, value: animate });
    const container = element("div"), target = element("span", "目标"); container.append(target); document.body.append(container);
    const ink = new LectureInk(container, container); ink.set([{ targets: [target], ink: "line", keep: false }]);
    await Promise.resolve(); await Promise.resolve();
    expect(animate.mock.contexts.some((e) => e instanceof Element && e.classList.contains("evowiki-lecture-dot"))).toBe(true);
    expect(animate.mock.contexts.some((e) => e instanceof Element && e.classList.contains("line"))).toBe(true);
    expect(ink.layer.querySelector(".line")).not.toBeNull();
    ink.destroy(); expect(animations.every((a) => a.cancel.mock.calls.length >= 1)).toBe(true);
    delete (Element.prototype as Partial<Element>).animate;
  });
});
