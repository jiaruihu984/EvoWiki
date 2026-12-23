import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { setUiLanguage } from "../../i18n";
import type { LectureBeat } from "../schema";
import { targetRects } from "./geometry";
import { LectureInk } from "./ink";
import { createLectureView, LecturePlayer, type Lecture } from "./player";

function element(tag: string, text = "", cls = ""): HTMLElement {
  const e = document.createElement(tag); e.textContent = text; e.className = cls; return e;
}
const box = (x = 50, y = 80, width = 160, height = 20): DOMRect => new DOMRect(x, y, width, height);
const beat = (section: string, say: string, board = "", point = ""): LectureBeat => ({ section, say, board, point });
const TALK: Lecture = {
  heading: (id) => ({ a: "离散程度", b: "标准差" })[id] ?? "",
  beats: [beat("a", "两个班平均分一样，哪个班更齐？"), beat("a", "先把分数摆出来。", "甲：73 到 77"), beat("a", "乙班呢？", "乙：50 到 100", "50 到 100"),
    beat("b", "量一量散得多开。", "标准差"), beat("b", "回头看乙。", "", "散得多开")],
};
const draw = (md: string, into: HTMLElement): Promise<void> => { into.append(element("p", md)); return Promise.resolve(); };
class Observer {
  static instances: Observer[] = [];
  readonly observe = vi.fn(); readonly disconnect = vi.fn();
  constructor(readonly callback: ResizeObserverCallback) { Observer.instances.push(this); }
  fire(): void { this.callback([], this as unknown as ResizeObserver); }
}
interface Run { on: Element; frames: Keyframe[]; duration: number; easing: string | undefined; finish: () => void; cancel: ReturnType<typeof vi.fn> }
/** Web Animations as the tests see them: `held` ones finish only when told to. */
let runs: Run[] = [], held = false;
const flush = async (): Promise<void> => { for (let i = 0; i < 20; i++) await Promise.resolve(); };

/** A reading view as Obsidian builds it, with the plugin's controls bar and the page's 小测. */
function fixture() {
  const leaf = element("div", "", "workspace-leaf mod-active"), pane = element("div", "", "markdown-reading-view"),
    page = element("div", "", "markdown-preview-view evowiki-page"), root = element("div", "", "markdown-preview-sizer evowiki-points-on"),
    bar = element("div", "", "evowiki-points-controls"), text = element("p", "这一页的正文。"), quiz = element("div", "小测", "evowiki-check");
  root.append(element("div", "标准差", "mod-header"), bar, text, quiz); page.append(root); pane.append(page); leaf.append(pane); document.body.append(leaf);
  return { leaf, pane, root, bar, text, quiz, before: root.outerHTML };
}
const stage = (): HTMLElement | null => document.querySelector(".evowiki-lecture-stage");
const said = (): string | undefined => stage()?.querySelector(".evowiki-lecture-narration")?.textContent;
const onBoard = (): string[] => [...stage()!.querySelectorAll(".evowiki-lecture-item:not(.evowiki-lecture-pending)")].map((e) => [...e.children].map((c) => c.textContent).join("｜"));
const key = (value: string, target: EventTarget = document): KeyboardEvent => {
  const e = new KeyboardEvent("keydown", { key: value, bubbles: true, cancelable: true }); target.dispatchEvent(e); return e;
};
const step = async (p: LecturePlayer, n = 1): Promise<void> => { for (; n > 0; n--) { p.next(); await flush(); } };

beforeEach(() => {
  Observer.instances = []; runs = []; held = false;
  vi.stubGlobal("ResizeObserver", Observer);
  vi.stubGlobal("requestAnimationFrame", (fn: FrameRequestCallback) => window.setTimeout(() => fn(0), 0));
  vi.stubGlobal("cancelAnimationFrame", (id: number) => window.clearTimeout(id));
  Object.defineProperty(Range.prototype, "getClientRects", { configurable: true, value: vi.fn(() => [box()]) });
  Object.defineProperty(Element.prototype, "getAnimations", { configurable: true, value: () => [] });
  Object.defineProperty(Element.prototype, "animate", { configurable: true, value: function (this: Element, frames: Keyframe[], t: KeyframeAnimationOptions) {
    let finish = (): void => undefined;
    const finished = held ? new Promise<void>((r) => { finish = r; }) : Promise.resolve(), cancel = vi.fn();
    runs.push({ on: this, frames, duration: t.duration as number, easing: t.easing, finish, cancel });
    return { finished, cancel };
  } });
});
afterEach(() => {
  setUiLanguage("zh"); document.body.replaceChildren(); vi.useRealTimers(); vi.restoreAllMocks(); vi.unstubAllGlobals();
  delete (Element.prototype as Partial<Element>).animate; delete (Element.prototype as Partial<Element>).getAnimations;
});

describe("讲课", () => {
  it("plays the talk one step at a time: what is said changes, what is written stays, a taught section fades back", async () => {
    const f = fixture(), p = new LecturePlayer(f.root, draw);
    p.start(TALK); await flush();
    expect(p.total).toBe(5);
    expect([onBoard(), said()]).toEqual([["离散程度"], "两个班平均分一样，哪个班更齐？"]);
    await step(p, 2);
    expect([onBoard(), said()]).toEqual([["离散程度", "甲：73 到 77", "乙：50 到 100"], "乙班呢？"]);
    expect(stage()!.querySelector(".evowiki-lecture-narration")!.previousElementSibling!.textContent).toBe("乙：50 到 100");
    await step(p);
    expect(onBoard()[3]).toBe("标准差｜标准差");
    expect([...stage()!.querySelectorAll(".evowiki-lecture-item")].map((e) => e.classList.contains("evowiki-lecture-past"))).toEqual([true, true, true, false]);
    // Back: later writing is off the board, and comes back as it was, not drawn twice.
    p.back(); await flush();
    expect(onBoard()).toHaveLength(3); expect(said()).toBe("乙班呢？");
    await step(p); expect(onBoard()).toHaveLength(4); expect(stage()!.querySelectorAll(".evowiki-lecture-item")).toHaveLength(4);
    // The page itself was never touched.
    p.exit(); expect(stage()).toBeNull(); expect(f.root.outerHTML).toBe(f.before); expect(f.pane.className).toBe("markdown-reading-view");
  });

  it("draws the red line only under the words a step points at, and none when they are not on the board", async () => {
    const f = fixture(), p = new LecturePlayer(f.root, draw), marks = (): number => stage()!.querySelectorAll(".evowiki-lecture-mark").length;
    p.start(TALK); await flush(); expect(marks()).toBe(0);
    await step(p); expect(marks()).toBe(0);
    await step(p); expect(marks()).toBe(1);
    expect([...stage()!.querySelectorAll(".evowiki-key")].map((e) => e.textContent)).toEqual(["50 到 100"]);
    await step(p); expect(marks()).toBe(0); expect(stage()!.querySelector(".evowiki-key")).toBeNull();
    await step(p); expect(marks()).toBe(0); // said, never written
    p.exit();
  });

  it("says what to do with a picture above it, not out of sight below", async () => {
    const f = fixture(), p = new LecturePlayer(f.root, (md, into) => { into.append(element("p", md), element("div", "图", "block-language-evoui")); return Promise.resolve(); });
    p.start(TALK); await flush(); await step(p);
    const strip = stage()!.querySelector(".evowiki-lecture-narration")!;
    expect([strip.previousElementSibling!.textContent, strip.nextElementSibling!.className]).toEqual(["甲：73 到 77", "block-language-evoui"]); p.exit();
  });

  it("a quick click past a step still being drawn shows the later one, with the earlier writing on the board", async () => {
    const f = fixture(); let release = (): void => undefined;
    const slow = (md: string, into: HTMLElement): Promise<void> => md.startsWith("甲") ? new Promise((r) => { release = () => { into.textContent = md; r(); }; }) : draw(md, into);
    const p = new LecturePlayer(f.root, slow);
    p.start(TALK); await flush(); p.next(); p.next(); await flush();
    expect(said()).toBe("乙班呢？"); release(); await flush();
    expect(said()).toBe("乙班呢？"); expect(onBoard()).toEqual(["离散程度", "甲：73 到 77", "乙：50 到 100"]);
    p.exit();
  });

  it("keys drive the active leaf only, typing and focused buttons are left alone, Escape ends it", async () => {
    const f = fixture(), p = new LecturePlayer(f.root, draw); p.start(TALK); await flush();
    f.leaf.classList.remove("mod-active"); expect(key("ArrowRight").defaultPrevented).toBe(false); expect(p.index).toBe(0);
    f.leaf.classList.add("mod-active");
    const input = element("input"), focused = element("button"); f.leaf.append(input, focused);
    key(" ", input); key(" ", focused); expect(p.index).toBe(0);
    expect(key(" ").defaultPrevented).toBe(true); key("ArrowRight"); expect(p.index).toBe(2); key("ArrowLeft"); expect(p.index).toBe(1);
    expect(key("Escape").defaultPrevented).toBe(true); expect(p.active).toBe(false);
    expect(key("ArrowRight").defaultPrevented).toBe(false);
  });

  it("a click on the board goes on, a click on something to press does not, and a tab showing another note ends it", async () => {
    const f = fixture(), p = new LecturePlayer(f.root, draw); let here = true; p.stillHere = () => here;
    p.start(TALK); await flush();
    const link = element("a", "原文"); stage()!.append(link); link.click(); expect(p.index).toBe(0);
    stage()!.querySelector<HTMLElement>(".evowiki-lecture-item")!.click(); expect(p.index).toBe(1);
    here = false; key("ArrowRight"); expect(p.active).toBe(false); expect(stage()).toBeNull();
  });

  it("goes over into the 小测 after the last step: the stage fades, the card is scrolled to, the page is as it was", async () => {
    vi.useFakeTimers();
    const f = fixture(), p = new LecturePlayer(f.root, draw), scroll = vi.fn(); f.quiz.scrollIntoView = scroll;
    f.quiz.getBoundingClientRect = () => box();
    p.start(TALK); await flush(); await step(p, 4); expect(p.active).toBe(true);
    p.next(); await vi.advanceTimersByTimeAsync(0);
    expect(p.active).toBe(false); expect(stage()).not.toBeNull(); // still covering the page while it settles
    await vi.advanceTimersByTimeAsync(1000);
    expect(scroll).toHaveBeenCalled(); expect(stage()).toBeNull();
    expect(runs.some((r) => r.on === f.quiz && r.frames[0]!.opacity === 0)).toBe(true);
    expect(f.root.outerHTML).toBe(f.before);
  });
});

describe("讲课 controls", () => {
  const button = (c: HTMLElement, text: string): HTMLButtonElement => [...c.querySelectorAll("button")].find((b) => b.textContent === text)!;

  it("准备中 while the talk is written, then plays; a failure says so and leaves the page", async () => {
    const f = fixture(), active = vi.fn(); let resolve!: (l: Lecture) => void;
    const prepare = vi.fn(() => new Promise<Lecture>((r) => { resolve = r; }));
    const view = createLectureView(f.root, { prepare, draw, onActive: active }); f.bar.append(view.controls);
    button(view.controls, "讲课").click(); expect(button(view.controls, "准备中").disabled).toBe(true);
    resolve(TALK); await flush();
    expect(active).toHaveBeenLastCalledWith(true); expect(view.controls.textContent).toContain("1 / 5"); expect(stage()!.contains(view.controls)).toBe(true);
    button(view.controls, "退出").click(); expect(active).toHaveBeenLastCalledWith(false); expect(f.bar.contains(view.controls)).toBe(true);
    prepare.mockRejectedValueOnce(new Error("模型没有返回"));
    button(view.controls, "讲课").click(); await flush();
    expect(view.player.active).toBe(false); expect(view.controls.querySelector('[role="alert"]')!.textContent).toContain("讲课准备失败，请重试");
    view.destroy(); expect(f.bar.childElementCount).toBe(0);
  });

  it.each(["cancel", "destroy"] as const)("a talk that arrives after %s never starts by itself", async (how) => {
    const f = fixture(); let resolve!: (l: Lecture) => void;
    const view = createLectureView(f.root, { prepare: () => new Promise((r) => { resolve = r; }), draw });
    button(view.controls, "讲课").click(); view[how](); resolve(TALK); await flush();
    expect(view.player.active).toBe(false); expect(stage()).toBeNull(); view.destroy();
  });

  it("names the last step's button in the interface language", async () => {
    const f = fixture(), view = createLectureView(f.root, { prepare: () => Promise.resolve(TALK), draw });
    button(view.controls, "讲课").click(); await flush(); await step(view.player, 4);
    const last = button(view.controls, "完成并去答题"); expect(last).toBeDefined();
    setUiLanguage("en"); expect(last.textContent).toBe("Finish and take quiz"); view.destroy();
  });
});

describe("the red line", () => {
  function inked() {
    const container = element("div"), target = element("span", "目标"); container.append(target); document.body.append(container);
    return { container, target, ink: new LectureInk(container, container) };
  }

  it("moves at one speed whatever the length", async () => {
    const { target, ink } = inked();
    vi.spyOn(Range.prototype, "getClientRects").mockReturnValue([box(50, 80, 80), box(50, 110, 400)] as unknown as DOMRectList);
    ink.set([target]); await flush();
    const lines = runs.filter((r) => r.on.classList.contains("evowiki-lecture-mark"));
    expect(lines.map((r) => r.easing)).toEqual(["linear", "linear"]);
    expect(80 / lines[0]!.duration).toBeCloseTo(400 / lines[1]!.duration);
    ink.destroy(); expect(runs.every((r) => r.cancel.mock.calls.length > 0)).toBe(true);
  });

  it("waits until its text is written (also with the system's animations off); a reflow that moves nothing does not start it over", async () => {
    vi.useFakeTimers();
    vi.stubGlobal("matchMedia", (q: string) => ({ matches: q.includes("reduce") }));
    const { target, ink } = inked(); let written = (): void => undefined;
    const writing = { finished: new Promise<void>((r) => { written = r; }) } as unknown as Animation;
    Object.defineProperty(target, "getAnimations", { value: () => [writing] });
    ink.set([target], [target]); await vi.advanceTimersByTimeAsync(400);
    expect(ink.layer.querySelector(".evowiki-lecture-mark")).toBeNull();
    written(); await vi.advanceTimersByTimeAsync(0);
    expect(ink.layer.querySelectorAll(".evowiki-lecture-mark")).toHaveLength(1);
    const drawn = runs.length; Observer.instances[0]!.fire(); await vi.advanceTimersByTimeAsync(50); expect(runs).toHaveLength(drawn);
    ink.destroy();
  });

  it("is drawn again where the words stand after a reflow", async () => {
    vi.useFakeTimers(); held = true;
    const { target, ink } = inked(); ink.set([target]); await vi.advanceTimersByTimeAsync(0);
    vi.spyOn(Range.prototype, "getClientRects").mockReturnValue([box(90, 110)] as unknown as DOMRectList);
    Observer.instances[0]!.fire(); await vi.advanceTimersByTimeAsync(50);
    expect(runs[0]!.cancel).toHaveBeenCalled();
    const marks = ink.layer.querySelectorAll<HTMLElement>(".evowiki-lecture-mark");
    expect([marks.length, marks[0]!.style.left]).toEqual([1, "90px"]);
    ink.destroy();
  });

  it("lies in the scrolling container's coordinates: one line per row of text, a formula as one piece", () => {
    const container = element("div"), target = element("span"); document.body.append(container); container.append(target);
    container.scrollLeft = 7; container.scrollTop = 100;
    const math = element("mjx-container"); target.append(element("span", "前半"), math, element("span", "后半"));
    vi.spyOn(container, "getBoundingClientRect").mockReturnValue(box(10, 20, 500, 300));
    vi.spyOn(math, "getBoundingClientRect").mockReturnValue(box(80, 28, 30, 24));
    vi.spyOn(Range.prototype, "getClientRects")
      .mockReturnValueOnce([box(20, 30, 60, 20)] as unknown as DOMRectList)
      .mockReturnValueOnce([box(110, 30, 90, 20), box(20, 60, 60, 20)] as unknown as DOMRectList);
    expect(targetRects([target], container)).toEqual([{ x: 17, y: 108, w: 180, h: 24 }, { x: 17, y: 140, w: 60, h: 20 }]);
    target.remove(); expect(targetRects([target], container)).toEqual([]);
  });
});
