import { describe, expect, it, vi } from "vitest";
import { validateBlock } from "./validate";
import { EXAMPLES } from "../evoui-fixtures";

type Eng = { evalExpr: (s: string, e: object) => unknown; render: (b: unknown, m: HTMLElement) => unknown };
const eng = (): Eng => window.EvoUI as unknown as Eng;
/**
 * Known sandbox-escape shapes of the EvoUI evaluator (the bundled D1 renderer, src/evowiki/deep/evoui/evoui.js): it is static
 * code, so this suite is where an escape is caught, before a release ships it.
 */
const ENV = { x: [1, 2], o: { a: 1 }, d: ["constructor"], e: ["__proto__"], s: "abc" };

/** Escape payloads: computed members with array / concatenated keys, on builtins, arrays, objects and strings. */
const ESCAPE_PAYLOADS: readonly string[] = [
  'sin[["constructor"]]', 'sin["con"+"structor"]', 'sin[["con"+"structor"]]', "sin[d]", "sin.constructor", "fmt[d]", "map[d]", "range[d]",
  'x[["constructor"]]', 'x[["__proto__"]]', 'x["__proto__"]', 'x["con"+"structor"]', "x[d]", "x[e]",
  'o[["constructor"]]', "o[d]", "o[e]", "o.constructor", "o.__proto__", "s[d]", 's["\u0063onstructor"]', 'x["\u005f_proto__"]',
  // a computed key is a number on a real array: no text key (this one reads 1 on a renderer that lost that), no number on an object
  'map(["a"], k => o[k])[0]', 'map([0], k => s[k])[0]',
  // D1 b1a56a5: a function is never a value (a result, a lambda return, a bare builtin): evalExpr must throw or give a non-function.
  "iterate(2, y => y, f => f)[0]", "map([1], y => y => y)", "sin", "map", "x => x",
];

const SENTINEL = "PWNED7";
const RUN = `g("return '${SENTINEL}'")()`;
const wrap = (state: Record<string, unknown>, derived: Record<string, string>): Record<string, unknown> => ({
  type: "evoui", title: "t", question: "q", fallback: "f", state, derived, body: { kind: "text", text: "{h}" },
});
/**
 * Whole blocks, run through the real renderer: indirect shapes where the key or the callee is built in other derived
 * values (a state array key, an arrow or a builtin stored in a derived, a concatenated string, a chained iterate). Each
 * tries to call `Function("return 'PWNED7'")()`; a renderer that lets any of them through prints the sentinel.
 */
const ESCAPE_BLOCKS: readonly Record<string, unknown>[] = [
  wrap({ k: ["constructor"] }, { f: "x => x", g: "f[k]", h: RUN }),
  wrap({ k: ["constructor"] }, { m: "map", g: "m[k]", h: RUN }),
  wrap({ k: ["constructor"] }, { g: "sin[k]", h: RUN }),
  wrap({ x: 1 }, { k: '["con"+"structor"]', g: "sin[k]", h: RUN }),
  wrap({ a: "con" }, { s: 'a+"structor"', g: "sin[s]", h: RUN }),
  wrap({ k: ["constructor"] }, { g: "iterate(2, y => y, f => f)[0][k]", h: RUN }),
  wrap({ k: ["__proto__"] }, { g: "sin[k]", h: RUN }),
  // the shapes of the list functions: a key or a callee stashed through fold / filter / join
  wrap({ x: 1 }, { k: 'join(["con","structor"])', g: "sin[k]", h: RUN }),
  wrap({ x: 1 }, { k: 'fold(["con","structor"],"",(s,y)=>s+y)', g: "sin[k]", h: RUN }),
  wrap({ k: ["constructor"] }, { f: "filter([1], y => y => y)", g: "f[0][k]", h: RUN }),
  wrap({ k: ["constructor"] }, { f: "fold([1], 0, (s, y) => y => y)", g: "f[k]", h: RUN }),
];
/**
 * NOT part of engineIsSafe(): an unpatched member() would only read Object's constructor into a NaN that the chart drops, so there
 * is no observable sentinel to detect a regression with; the unit test (no series path drawn) guards it instead.
 * Whole blocks that must be refused or fall back: a chart whose x / series key is a prototype name (D1 member()). */
const ESCAPE_CHARTS: readonly Record<string, unknown>[] = [
  { type: "evoui", title: "t", question: "q", fallback: "f", state: { n: 3 }, derived: {},
    body: { kind: "chart", chart: "line", x: "constructor", series: [{ key: "constructor", label: "s" }], data: "[{a: 1}, {a: 2}]" } },
];


describe("the renderer refuses sandbox escapes", () => {
  it("no payload gets through the checked-in renderer, and blocks render", () => {
    for (const p of ESCAPE_PAYLOADS) { let r: unknown; try { r = eng().evalExpr(p, ENV); } catch { r = undefined; } expect(r, p).toBeUndefined(); }
    expect(validateBlock(EXAMPLES[0]).ok).toBe(true);
  });


  it("the stored 连通分量 stepper (trimmed) and a 真题练习 quiz render every state without a console error", () => {
    const stepper = {
      type: "evoui", title: "连通分量怎么找：逐步标记", question: "q", fallback: "未标记节点一开始是 {1,2,3,4,5}。",
      state: { step: 0 },
      derived: { comp: "step == 0 ? '（还没选种子）' : step == 1 ? '{1}' : '{1, 2}'", m1: "step >= 1", done: "step >= 2" },
      body: { kind: "box", children: [
        { kind: "player", id: "run", bind: "step", min: 0, max: 2, step: 1, interval_ms: 900, label: "第 {step} 步" },
        { kind: "plot", xmin: 0, xmax: 6, ymin: 0, ymax: 5, grid: false, items: [
          { shape: "segment", x1: 1, y1: 4, x2: 3, y2: 4, tone: "secondary" },
          { shape: "circle", cx: 1, cy: 4, r: 0.28, fill: true, label: "1", tone: "secondary" },
          { shape: "text", x: 1, y: 4.55, text: "{m1 ? '✓' : ''}", anchor: "middle", size: "sm", tone: "accent" }] },
        { kind: "title", size: "lg", text: "{comp}" },
        { kind: "if", cond: "done", then: { kind: "text", text: "结束" }, else: { kind: "text", text: "{comp}" } }] },
    };
    const exam = {
      type: "evoui", title: "特征值与特征向量", question: "q", fallback: "1. 题干", state: {}, derived: {},
      body: { kind: "quiz", id: "exam", layout: "paged", title: "真题练习", questions: [
        { q: "题干", options: ["A. x", "B. y"], correct: 0, why: "因为 x" }] },
    };
    type H = { set: (k: string, v: unknown) => void };
    const err = vi.spyOn(console, "error").mockImplementation(() => undefined);
    try {
      for (const b of [stepper, exam]) expect(validateBlock(b).ok, b.title).toBe(true);
      const mount = document.createElement("div");
      const h = (eng().render(stepper, mount) as H);
      for (const s of [1, 2, 0]) h.set("step", s);
      expect(mount.querySelector(".evoui-error")).toBeNull();
      const m2 = document.createElement("div");
      eng().render(exam, m2);
      expect(m2.querySelector(".evoui-error")).toBeNull();
      expect(err).not.toHaveBeenCalled();
    } finally { err.mockRestore(); }
  });

  it("every escape block is refused by the patched runtime on its own (no sentinel in the output)", () => {
    for (const b of ESCAPE_BLOCKS) {
      const mount = document.createElement("div");
      try { eng().render(b, mount); } catch { /* refused */ }
      expect(mount.textContent).not.toContain("PWNED7");
    }
  });

  it.each(["iterate(2, y => y, f => f)[0]", "map([1], y => y => y)", "sin", "map", "x => x"])("function-valued expression %s is listed and never yields a function", (p) => {
    expect(ESCAPE_PAYLOADS).toContain(p);
    let r: unknown; try { r = eng().evalExpr(p, ENV); } catch { r = undefined; }
    expect(typeof r).not.toBe("function");
    expect(r).toBeUndefined();
  });

  it("a chart whose x / series key is a prototype name draws nothing from the prototype (D1 member())", () => {
    for (const b of ESCAPE_CHARTS) {
      const mount = document.createElement("div");
      try { eng().render(b, mount); } catch { /* refused: the block then shows its fallback */ }
      expect(mount.textContent).not.toMatch(/function|native code/i);
      expect(mount.querySelector("polyline, rect.fill")).toBeNull();
    }
  });




  it("covers the reported escape and its variants", () => {
    for (const p of ['sin[["constructor"]]', 'sin["con"+"structor"]', 'x[["__proto__"]]', 's["\u0063onstructor"]']) expect(ESCAPE_PAYLOADS).toContain(p);
  });
});
