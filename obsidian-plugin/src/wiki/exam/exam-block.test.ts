import { describe, expect, it, vi } from "vitest";
import { ApiError } from "../../api/errors";
import { FakeWikiApi } from "../fake";
import type { FollowupHost, FollowupView } from "../followup";
import type { ExamItemOut, ExamSummaryOut, FollowupTarget, PageExamOut } from "../schema";
import { createExamBlock, type ExamPort, type ExamSource, mountExamBlock } from "./exam-block";
import { demoPageExam } from "./exam-fixture";
import {
  EXAM_COPY, examLine, examTagTip, examView, freshItemUi, reportOutcome, type ExamCheckView, type ExamItemUi, type ExamItemView, type ExamResult,
} from "./exam-model";

const item = (o: Partial<ExamItemOut> = {}): ExamItemOut => ({
  item_id: "i1", number: "7", context: null, stem: "求 A 的特征值。", options: [], kind: "open", has_key: true, graded: false, answer: "2 和 5",
  explanation: "解特征方程。", source_title: "期末试卷", page: 14, printed_page: "12", done: false, answered: null, correct: null,
  answer_ref: null, section_id: null, item_version: null, ...o,
});
const graded = (o: Partial<ExamItemOut> = {}): ExamItemOut => item({ item_id: "g1", kind: "single", options: ["2", "3"], graded: true,
  answer: null, explanation: null, section_id: "s3", ...o });
const page = (o: Partial<PageExamOut> = {}): PageExamOut => ({ items: [], sources: ["期末试卷"], frequent: false, ...o });
const selfView = (v: ExamItemView | ExamCheckView | undefined): ExamItemView => v as ExamItemView;
const checkView = (v: ExamItemView | ExamCheckView | undefined): ExamCheckView => v as ExamCheckView;
const ui = (o: Partial<ExamItemUi> = {}) => (): ExamItemUi => ({ ...freshItemUi(), ...o });
const summary = (o: Partial<ExamSummaryOut> = {}): ExamSummaryOut => ({ state: "done", items: 12, attached: 9, unattached: 3, pending: 0,
  unreadable: 0, incomplete: 0, unattached_items: ["第 4 题：行列式", "第 9 题：二次型"], detail: null, ...o });

describe("exam-model: what the 真题练习 block shows", () => {
  it("nothing to show (no answer, no question: the material deleted) → no block", () => {
    expect(examView(null, ui())).toBeNull();
    expect(examView(page(), ui())).toBeNull();
    expect(examView(page({ items: [item()] }), ui())).not.toBeNull();
  });

  it("a graded question is a 小测 card: no key before the answer; after a wrong one the key, the explanation and the follow-up", () => {
    const before = checkView(examView(page({ items: [graded({ number: null })] }), ui())!.items[0]);
    expect(before).toMatchObject({ kind: "check", heading: "真题", answered: null, correct: null, explanation: null, followup: null, multi: false });
    const wrong = checkView(examView(page({ items: [graded({ answered: [1], correct: [0], explanation: "因为。", answer_ref: "exam:g1:d" })] }), ui())!.items[0]);
    expect(wrong).toMatchObject({ heading: "第 7 题", answered: [1], correct: [0], explanation: "因为。",
      followup: { answerRef: "exam:g1:d", sectionId: "s3", idk: false } });
    const idk = checkView(examView(page({ items: [graded({ answered: [-1], correct: [0], answer_ref: "r" })] }), ui())!.items[0]);
    expect(idk.followup!.idk).toBe(true);
    const right = checkView(examView(page({ items: [graded({ answered: [0], correct: [0], answer_ref: "r" })] }), ui())!.items[0]);
    expect(right.followup).toBeNull();
    const noK = checkView(examView(page({ items: [graded({ answered: [1], correct: [0] })] }), ui())!.items[0]);
    expect(noK.followup).toBeNull();                  // no K evidence: nothing for a follow-up to name
  });

  it("the title's ? names the materials, each once; none → no ?", () => {
    expect(examView(page({ items: [item()], sources: ["X", "Y", "X"] }), ui())!.tip).toBe("来自《X》《Y》的往年题");
    expect(examView(page({ items: [item()], sources: [] }), ui())!.tip).toBeNull();
  });

  it("a question with an answer: 看答案 first, then the answer + 我答对了 / 没答对", () => {
    const first = selfView(examView(page({ items: [item()] }), ui())!.items[0]);
    expect(first).toMatchObject({ heading: "第 7 题", cite: "《期末试卷》p.12", reveal: true, answer: null, buttons: [] });
    const shown = selfView(examView(page({ items: [item()] }), ui({ shown: true }))!.items[0]);
    expect(shown.reveal).toBe(false);
    expect(shown.answer).toBe("2 和 5");
    expect(shown.explanation).toBe("解特征方程。");
    expect(shown.buttons.map((b) => [b.label, b.pressed, b.disabled])).toEqual([["我答对了", false, false], ["未答对", false, false]]);
  });

  it("a question without an answer: only 我已完成 (no 看答案, no answer)", () => {
    const v = selfView(examView(page({ items: [item({ has_key: false, answer: null, explanation: null })] }), ui())!.items[0]);
    expect(v.reveal).toBe(false);
    expect(v.answer).toBeNull();
    expect(v.buttons.map((b) => b.label)).toEqual(["我已完成"]);
  });

  it("the pressed choice stays pressed and every button of it is off", () => {
    const v = selfView(examView(page({ items: [item()] }), ui({ shown: true, pick: "wrong" }))!.items[0]);
    expect(v.buttons.map((b) => [b.label, b.pressed, b.disabled])).toEqual([["我答对了", false, true], ["未答对", true, true]]);
  });

  it("reported earlier today (done, the choice unknown here): the answer and one pressed 今日已完成", () => {
    const v = selfView(examView(page({ items: [item({ done: true })] }), ui())!.items[0]);
    expect(v.reveal).toBe(false);
    expect(v.answer).toBe("2 和 5");
    expect(v.buttons).toEqual([{ result: null, label: EXAM_COPY.doneToday, pressed: true, disabled: true }]);
  });

  it("while a report is out the buttons are off; a failed one says only 未能记录，请重试 and they come back", () => {
    const busy = selfView(examView(page({ items: [item()] }), ui({ shown: true, sending: "right", failed: true }))!.items[0]);
    expect(busy.buttons.every((b) => b.disabled)).toBe(true);
    expect(busy.error).toBeNull();
    const failed = selfView(examView(page({ items: [item()] }), ui({ shown: true, failed: true }))!.items[0]);
    expect(failed.error).toBe("未能记录，请重试");
    expect(failed.buttons.every((b) => !b.disabled)).toBe(true);
  });

  it("cite: the printed page, else the PDF page, else the title alone; no number → no heading; a choice question lists its options", () => {
    const v = (o: Partial<ExamItemOut>) => selfView(examView(page({ items: [item(o)] }), ui())!.items[0]);
    expect(v({ printed_page: null }).cite).toBe("《期末试卷》p.14");
    expect(v({ printed_page: null, page: null }).cite).toBe("《期末试卷》");
    expect(v({ source_title: "" }).cite).toBe("");
    expect(v({ number: null }).heading).toBe("");
    expect(v({ kind: "single", options: ["1", "2"], has_key: false, answer: null }).options).toEqual(["A. 1", "B. 2"]);
    expect(v({ context: "已知 A。" }).context).toBe("已知 A。");
  });

  it("a report is recorded on k / score / done; duplicate and explicit exam_duplicate 409 mean already; generic 409 conflict and other errors failed", () => {
    expect(reportOutcome({ ok: true, status: "score" })).toBe("recorded");
    expect(reportOutcome({ ok: true, status: "duplicate" })).toBe("already");
    expect(reportOutcome({ ok: false, error: new ApiError(409, "这道题刚刚已经记过了", "exam_duplicate") })).toBe("already");
    expect(reportOutcome({ ok: false, error: new ApiError(409, "数据刚被另一个请求改过，请重试", "wiki_conflict") })).toBe("failed");
    expect(reportOutcome({ ok: false, error: new ApiError(409, "conflict") })).toBe("failed");
    expect(reportOutcome({ ok: false, error: new ApiError(500, "x") })).toBe("failed");
    expect(reportOutcome({ ok: false, error: new Error("offline") })).toBe("failed");
  });

  it("常考: a tag only for a non-zero count, its ? 「有 N 道往年题涉及此处」", () => {
    expect(examTagTip(undefined)).toBeNull();
    expect(examTagTip(0)).toBeNull();
    expect(examTagTip(4)).toBe("有 4 道往年题涉及此处");
  });

  it("the material card's 真题 line", () => {
    expect(examLine(null)).toBeNull();
    expect(examLine(summary({ state: "extracting" }))).toEqual({ text: "正在提取题目", failed: false, tip: [] });
    expect(examLine(summary())).toEqual({ text: "已提取 12 道题 · 3 道未关联", failed: false, tip: ["第 4 题：行列式", "第 9 题：二次型"] });
    expect(examLine(summary({ unattached: 0, unattached_items: [] }))!.text).toBe("已提取 12 道题");
    expect(examLine(summary({ unreadable: 2, detail: "有 2 道没对上" }))).toEqual({ text: "已提取 12 道题 · 3 道未关联 · 2 道无法识别", failed: false,
      tip: ["第 4 题：行列式", "第 9 题：二次型", "有 2 道没对上"] });
    expect(examLine(summary({ state: "failed", detail: "未能提取题目，请重试" }))).toEqual({ text: "未能提取题目，请重试", failed: true, tip: [] });
    expect(examLine(summary({ state: "failed", detail: null }))!.text).toBe(EXAM_COPY.extractFailed);
  });
});

/** A controller stand-in over the fake API (its exam rules are the server's); `self` replaces examSelf. */
function harness(out: PageExamOut | null, self?: ExamSource["examSelf"]) {
  const api = new FakeWikiApi({ delayMs: 0 });
  if (out !== null) api.__setPageExam("p1", out);
  const pe = vi.fn((id: string) => api.pageExam(id));
  const followed: [FollowupTarget, string][] = [];
  const views = new Map<string, FollowupView>();
  const fu: FollowupHost = { followupView: (k) => views.get(k) ?? { kind: "idle", error: null },
    followup: (t, c) => { followed.push([t, c]); }, followupBlockedWhy: () => null };
  const src: ExamSource = { pageExam: pe, examSelf: self ?? ((id, r, opts) => api.examSelf(id, r, opts)),
    examAnswer: (id, c, opts) => api.examAnswer(id, c, opts),
    examPageTitle: () => "特征值", ...fu };
  const listeners = new Set<() => void>();
  const hub = { current: src as ExamSource | null, subscribe: (fn: () => void) => { listeners.add(fn); return () => listeners.delete(fn); } };
  const port: ExamPort = { hub, ui: new Map() };
  return { api, src, pe, hub, port, followed, views, notify: () => { for (const l of listeners) l(); } };
}
const opts = (el: HTMLElement, id: string) => [...el.querySelectorAll<HTMLButtonElement>(`.ew-check[data-item="${id}"] .ew-opts > button`)];
const btns = (el: HTMLElement, id: string) => [...el.querySelectorAll<HTMLButtonElement>(`.ew-exi[data-item="${id}"] .ew-row > button`)];
const press = (el: HTMLElement, id: string, label: string) => btns(el, id).find((b) => b.textContent === label)!.click();
const flush = () => new Promise((r) => setTimeout(r, 0));

describe("the 真题练习 block = app.js examBlock", () => {
  it("a block mounted again (a note switch) draws the page's last read at once, then reads it again", async () => {
    const h = harness(demoPageExam());
    await createExamBlock("p1", h.port).refresh();
    const again = createExamBlock("p1", h.port);
    expect(again.el.querySelector(".ew-examb .ew-exi")).not.toBeNull();
    await again.refresh();
    expect(h.pe).toHaveBeenCalledTimes(2);
    expect(createExamBlock("p2", h.port).el.childElementCount).toBe(0);
  });

  it("a first read that fails is read again a little later, and the block appears once it is read", async () => {
    vi.useFakeTimers();
    try {
      const h = harness(demoPageExam());
      h.pe.mockRejectedValueOnce(new ApiError(503, "x"));
      const b = createExamBlock("p1", h.port);
      await b.refresh();
      expect(b.el.childElementCount).toBe(0);
      await vi.advanceTimersByTimeAsync(5_000);
      expect(h.pe).toHaveBeenCalledTimes(2);
      expect(b.el.querySelector(".ew-examb")).not.toBeNull();
    } finally { vi.useRealTimers(); }
  });

  it("draws nothing while there is nothing to show (and reads the page once)", async () => {
    const h = harness(null);
    const b = createExamBlock("p1", h.port);
    await b.refresh();
    expect(b.el.className).toBe("ew ew-inline evowiki-exam-host");
    expect(b.el.childElementCount).toBe(0);
  });

  it("h3 真题练习 + ?, a 小测 card per graded question, an answer card per other one (app.js EXAM)", async () => {
    const h = harness(demoPageExam());
    const b = createExamBlock("p1", h.port);
    await b.refresh();
    const blk = b.el.querySelector(".ew-examb")!;
    expect(blk.querySelector(".ew-thead > h3")!.textContent).toBe("真题练习");
    expect(blk.querySelector(".ew-thead .ew-tipbox")!.textContent).toBe("来自《线性代数期末试卷 2023》《考研数学一真题》的往年题");
    const checks = [...blk.querySelectorAll(".ew-check")];
    expect(checks.map((c) => c.querySelector(".ew-h")!.textContent)).toEqual(["第 3 题《线性代数期末试卷 2023》p.2", "第 5 题《考研数学一真题》p.7"]);
    expect(opts(b.el, "e3").map((x) => x.textContent)).toEqual(["A. 1 和 3", "B. 2 和 3", "C. 2 和 1", "D. 0 和 5", "不知道"]);
    expect(opts(b.el, "e5").map((x) => x.textContent)).toEqual(["A. 对", "B. 错", "不知道"]);
    const cards = [...blk.querySelectorAll(".ew-exi")];
    expect(cards.map((c) => c.querySelector(".ew-exh")!.textContent)).toEqual(["第 7 题《线性代数期末试卷 2023》p.3", "第 12 题《考研数学一真题》p.12"]);
    expect(cards[0]!.querySelector("details.ew-exctx > summary")!.textContent).toBe("题目材料");
    expect(btns(b.el, "e7").map((x) => x.textContent)).toEqual(["查看答案"]);
    expect(btns(b.el, "e12").map((x) => x.textContent)).toEqual(["我已完成"]);
  });

  it("看答案 → the answer + 我答对了 / 没答对; a report turns them off while out, then the pick stays pressed and the block is read again", async () => {
    let release!: () => void;
    const h = harness(demoPageExam());
    const real = (id: string, r: ExamResult, opts?: Parameters<ExamSource["examSelf"]>[2]) => h.api.examSelf(id, r, opts);
    h.src.examSelf = (id, r, opts) => new Promise((ok) => { release = () => { ok(real(id, r, opts)); }; });
    const b = createExamBlock("p1", h.port);
    await b.refresh();
    press(b.el, "e7", "查看答案");
    expect(b.el.querySelector('.ew-exi[data-item="e7"] .ew-exans')!.textContent).toContain("答案：λ₁ = 2");
    press(b.el, "e7", "我答对了");
    expect(btns(b.el, "e7").map((x) => x.disabled)).toEqual([true, true]);
    press(b.el, "e7", "我答对了"); // a second tap while out does nothing
    release();
    await flush(); await flush();
    expect(btns(b.el, "e7").map((x) => [x.textContent, x.disabled, x.getAttribute("aria-pressed")])).toEqual([["我答对了", true, "true"], ["未答对", true, null]]);
    expect(h.pe).toHaveBeenCalledTimes(2);
    expect(h.api.calls.filter((c) => c.method === "examSelf").map((c) => c.args)).toEqual([["e7", "right", { pageId: "p1" }]]);
  });

  it("explicit exam_duplicate 409: the server kept an earlier report, so this pick is not shown; no error line, the block is read again", async () => {
    // a racing report got there first: the server has it (done), this one gets 409 with code exam_duplicate
    const h: ReturnType<typeof harness> = harness(demoPageExam(), async (id, r) => { await h.api.examSelf(id, r); throw new ApiError(409, "这道题刚刚已经记过了", "exam_duplicate"); });
    const b = createExamBlock("p1", h.port);
    await b.refresh();
    press(b.el, "e12", "我已完成");
    await flush(); await flush();
    expect(b.el.querySelector(".ew-exi .ew-err")).toBeNull();
    expect(btns(b.el, "e12").map((x) => [x.textContent, x.getAttribute("aria-pressed")])).toEqual([["今日已完成", "true"]]);
    expect(h.pe).toHaveBeenCalledTimes(2);
  });

  it("#80 generic 409 WikiConflict on concurrent answers: i2 succeeds, i1 preserves choice, reports not recorded, and offers retry", async () => {
    const h = harness(demoPageExam());
    const realAnswer = (id: string, c: number[]) => h.api.examAnswer(id, c);
    let failI1 = true;
    h.src.examAnswer = (id, c) => {
      if (id === "e3" && failI1) return Promise.reject(new ApiError(409, "数据刚被另一个请求改过，请重试", "wiki_conflict"));
      return realAnswer(id, c);
    };
    const warn = vi.spyOn(console, "warn").mockImplementation(() => undefined);
    const b = createExamBlock("p1", h.port);
    await b.refresh();

    // Concurrent answers: e3 gets generic 409 WikiConflict, e5 succeeds
    opts(b.el, "e3")[0]!.click();
    opts(b.el, "e5")[0]!.click();
    await flush(); await flush(); await flush();

    // e5 succeeded normally
    expect(opts(b.el, "e5")[0]!.classList.contains("ew-right")).toBe(true);
    expect(b.el.querySelector('.ew-check[data-item="e5"] .ew-err')).toBeNull();

    // e3 MUST NOT be treated as duplicate/answered: preserves choice, shows alert, offers retry
    const e3Card = b.el.querySelector('.ew-check[data-item="e3"]')!;
    expect(e3Card.getAttribute("data-answered")).toBe("false");
    expect(opts(b.el, "e3")[0]!.getAttribute("aria-pressed")).toBe("true");
    const err = e3Card.querySelector(".ew-err")!;
    expect(err.textContent).toBe("未能记录，请重试");
    expect(err.getAttribute("role")).toBe("alert");
    const retryBtn = e3Card.querySelector<HTMLButtonElement>('[data-k="retry"]')!;
    expect(retryBtn).not.toBeNull();

    // Clicking retry sends the preserved choice [0] and succeeds
    failI1 = false;
    retryBtn.click();
    await flush(); await flush();
    expect(b.el.querySelector('.ew-check[data-item="e3"] .ew-err')).toBeNull();
    expect(b.el.querySelector('.ew-check[data-item="e3"] [data-k="retry"]')).toBeNull();
    expect(opts(b.el, "e3")[0]!.classList.contains("ew-wrong")).toBe(true);
    expect(opts(b.el, "e3")[1]!.classList.contains("ew-right")).toBe(true);
    warn.mockRestore();
  });

  it("#80 generic 409 WikiConflict on multi-choice and self-report preserves choice and offers retry; network failure behaves the same", async () => {
    const out = page({ items: [
      graded({ item_id: "m1", kind: "multi", options: ["甲", "乙", "丙"], correct: [0, 2], answer: "AC", answer_ref: "r" }),
      item({ item_id: "s1", has_key: false, answer: null, explanation: null }),
    ] });
    const h = harness(out);
    const realAns = (id: string, c: number[]) => h.api.examAnswer(id, c);
    const realSelf = (id: string, r: ExamResult) => h.api.examSelf(id, r);
    let mode: "conflict" | "offline" | "ok" = "conflict";
    h.src.examAnswer = (id, c) => (mode === "conflict"
      ? Promise.reject(new ApiError(409, "数据刚被另一个请求改过，请重试", "wiki_conflict"))
      : mode === "offline" ? Promise.reject(new Error("offline")) : realAns(id, c));
    h.src.examSelf = (id, r) => (mode === "conflict"
      ? Promise.reject(new ApiError(409, "数据刚被另一个请求改过，请重试", "wiki_conflict"))
      : realSelf(id, r));
    const warn = vi.spyOn(console, "warn").mockImplementation(() => undefined);
    const b = createExamBlock("p1", h.port);
    await b.refresh();

    // Multi-choice generic 409 keeps chosen [0, 2] and offers retry
    opts(b.el, "m1")[0]!.click();
    opts(b.el, "m1")[2]!.click();
    b.el.querySelector<HTMLButtonElement>('.ew-check[data-item="m1"] [data-k="submit"]')!.click();
    await flush();
    expect(opts(b.el, "m1")[0]!.getAttribute("aria-pressed")).toBe("true");
    expect(opts(b.el, "m1")[2]!.getAttribute("aria-pressed")).toBe("true");
    expect(b.el.querySelector('.ew-check[data-item="m1"] .ew-err')!.textContent).toBe("未能记录，请重试");
    expect(b.el.querySelector('.ew-check[data-item="m1"] [data-k="retry"]')).not.toBeNull();

    // Network failure on retry still preserves [0, 2] and retry button
    mode = "offline";
    b.el.querySelector<HTMLButtonElement>('.ew-check[data-item="m1"] [data-k="retry"]')!.click();
    await flush();
    expect(opts(b.el, "m1")[0]!.getAttribute("aria-pressed")).toBe("true");
    expect(opts(b.el, "m1")[2]!.getAttribute("aria-pressed")).toBe("true");
    expect(b.el.querySelector('.ew-check[data-item="m1"] .ew-err')!.textContent).toBe("未能记录，请重试");

    // Self-report generic 409 preserves choice, does not silently mark done, and offers retry
    mode = "conflict";
    press(b.el, "s1", "我已完成");
    await flush();
    expect(btns(b.el, "s1")[0]!.getAttribute("aria-pressed")).toBe("true");
    expect(btns(b.el, "s1")[0]!.disabled).toBe(false);
    expect(b.el.querySelector('.ew-exi[data-item="s1"] .ew-err')!.textContent).toBe("未能记录，请重试");
    expect(b.el.querySelector('.ew-exi[data-item="s1"] [data-k="retry"]')).not.toBeNull();

    // Retries succeed once conflict clears
    mode = "ok";
    b.el.querySelector<HTMLButtonElement>('.ew-check[data-item="m1"] [data-k="retry"]')!.click();
    b.el.querySelector<HTMLButtonElement>('.ew-exi[data-item="s1"] [data-k="retry"]')!.click();
    await flush(); await flush();
    expect(b.el.querySelector('.ew-check[data-item="m1"] .ew-err')).toBeNull();
    expect(opts(b.el, "m1")[0]!.classList.contains("ew-right")).toBe(true);
    expect(b.el.querySelector('.ew-exi[data-item="s1"] .ew-err')).toBeNull();
    expect(btns(b.el, "s1")[0]!.disabled).toBe(true);
    warn.mockRestore();
  });

  it("duplicate after another window said 没答对: 我答对了 is not shown as pressed, the block reads 今日已完成", async () => {
    const h = harness(demoPageExam());
    const b = createExamBlock("p1", h.port);
    await b.refresh();
    await h.api.examSelf("e7", "wrong"); // the other window
    press(b.el, "e7", "查看答案");
    press(b.el, "e7", "我答对了");
    await flush(); await flush();
    expect(btns(b.el, "e7").map((x) => [x.textContent, x.getAttribute("aria-pressed")])).toEqual([["今日已完成", "true"]]);
  });

  it("any other failure: 未能记录，请重试 and the buttons come back; the retry can succeed", async () => {
    let fail = true;
    const h = harness(demoPageExam());
    const real = (id: string, r: ExamResult) => h.api.examSelf(id, r);
    h.src.examSelf = (id, r) => (fail ? Promise.reject(new ApiError(500, "boom")) : real(id, r));
    const warn = vi.spyOn(console, "warn").mockImplementation(() => undefined);
    const b = createExamBlock("p1", h.port);
    await b.refresh();
    press(b.el, "e12", "我已完成");
    await flush();
    const err = b.el.querySelector('.ew-exi[data-item="e12"] .ew-err')!;
    expect(err.textContent).toBe("未能记录，请重试");
    expect(err.getAttribute("role")).toBe("alert");
    expect(btns(b.el, "e12")[0]!.disabled).toBe(false);
    fail = false;
    press(b.el, "e12", "我已完成");
    await flush(); await flush();
    expect(b.el.querySelector(".ew-exi .ew-err")).toBeNull();
    warn.mockRestore();
  });

  it("an item the server says was reported today shows the pressed 今日已完成; a failed re-read keeps what is shown", async () => {
    const out = demoPageExam();
    out.items[2]!.done = true;
    const h = harness(out);
    const b = createExamBlock("p1", h.port);
    await b.refresh();
    expect(btns(b.el, "e7").map((x) => [x.textContent, x.disabled, x.getAttribute("aria-pressed")])).toEqual([["今日已完成", true, "true"]]);
    h.pe.mockRejectedValueOnce(new Error("offline"));
    const warn = vi.spyOn(console, "warn").mockImplementation(() => undefined);
    await b.refresh();
    expect(b.el.querySelectorAll(".ew-exi")).toHaveLength(2);
    warn.mockRestore();
  });

  it("a pick the server no longer has (the day turned: done false on the next read) is dropped: the buttons are live again", async () => {
    const h = harness(demoPageExam());
    const b = createExamBlock("p1", h.port);
    await b.refresh();
    press(b.el, "e12", "我已完成");
    await flush(); await flush();
    expect(btns(b.el, "e12")[0]!.disabled).toBe(true);
    h.api.__setPageExam("p1", demoPageExam()); // a new day: nothing reported today
    await b.refresh();
    expect(btns(b.el, "e12").map((x) => [x.textContent, x.disabled, x.getAttribute("aria-pressed")])).toEqual([["我已完成", false, null]]);
  });

  it("the material deleted (empty answer): the block goes away", async () => {
    const h = harness(demoPageExam());
    const b = createExamBlock("p1", h.port);
    await b.refresh();
    h.api.__setPageExam("p1", null);
    await b.refresh();
    expect(b.el.childElementCount).toBe(0);
  });

  it("a graded answer: the options go off while it is out, then the right one green, the pick red, the explanation and the follow-ups", async () => {
    const h = harness(demoPageExam());
    const b = createExamBlock("p1", h.port);
    await b.refresh();
    expect(b.el.querySelector('.ew-check[data-item="e3"] .ew-exwhy')).toBeNull();     // no key before the answer
    opts(b.el, "e3")[0]!.click();
    expect(opts(b.el, "e3").every((x) => x.disabled)).toBe(true);
    await flush(); await flush();
    const o = opts(b.el, "e3");
    expect(o.map((x) => [x.classList.contains("ew-right"), x.classList.contains("ew-wrong")])).toEqual([[false, true], [true, false], [false, false], [false, false], [false, false]]);
    expect(o.every((x) => x.disabled)).toBe(true);
    expect(b.el.querySelector('.ew-check[data-item="e3"] .ew-exwhy')!.textContent).toBe("上三角矩阵的特征值就是对角线上的数。");
    const follow = [...b.el.querySelectorAll<HTMLButtonElement>('.ew-check[data-item="e3"] .ew-follow button')];
    expect(follow.map((x) => x.textContent)).toEqual(["粗心答错", "现已掌握", "尚未掌握"]);
    follow[2]!.click();
    expect(h.followed).toEqual([[{ kind: "exam", itemId: "e3", answerRef: "exam:e3:demo", pageId: "p1", pageTitle: "特征值", sid: "s3", idk: false }, "unclear"]]);
    expect(h.api.calls.filter((c) => c.method === "examAnswer").map((c) => c.args)).toEqual([["e3", [0], { pageId: "p1" }]]);
  });

  it("不知道 is a wrong answer without 粗心答错; a right answer gets no follow-ups", async () => {
    const h = harness(demoPageExam());
    const b = createExamBlock("p1", h.port);
    await b.refresh();
    opts(b.el, "e3")[4]!.click();
    opts(b.el, "e5")[0]!.click();
    await flush(); await flush(); await flush();
    expect([...b.el.querySelectorAll('.ew-check[data-item="e3"] .ew-follow button')].map((x) => x.textContent)).toEqual(["现已掌握", "尚未掌握"]);
    expect(opts(b.el, "e3")[4]!.classList.contains("ew-wrong")).toBe(true);
    expect(b.el.querySelector('.ew-check[data-item="e5"] .ew-follow')).toBeNull();
    expect(opts(b.el, "e5")[0]!.classList.contains("ew-right")).toBe(true);
  });

  it("a multi question: picks toggle, 提交答案 sends them (off until one is picked); a failed answer says 未能记录，请重试", async () => {
    const out = page({ items: [graded({ kind: "multi", options: ["甲", "乙", "丙"], correct: [0, 2], answer: "AC", answer_ref: "r" })] });
    const h = harness(out);
    const b = createExamBlock("p1", h.port);
    await b.refresh();
    const submit = () => b.el.querySelector<HTMLButtonElement>('.ew-check [data-k="submit"]');
    expect(submit()!.disabled).toBe(true);
    opts(b.el, "g1")[2]!.click();
    opts(b.el, "g1")[0]!.click();
    opts(b.el, "g1")[1]!.click();
    opts(b.el, "g1")[1]!.click();                     // picked again: off
    expect(opts(b.el, "g1").slice(0, 3).map((x) => x.getAttribute("aria-pressed"))).toEqual(["true", "false", "true"]);
    const real = (id: string, c: number[], opts?: Parameters<ExamSource["examAnswer"]>[2]) => h.api.examAnswer(id, c, opts);
    h.src.examAnswer = () => Promise.reject(new ApiError(500, "boom"));
    const warn = vi.spyOn(console, "warn").mockImplementation(() => undefined);
    submit()!.click();
    await flush();
    expect(b.el.querySelector(".ew-check .ew-err")!.textContent).toBe("未能记录，请重试");
    h.src.examAnswer = real;
    submit()!.click();
    await flush(); await flush();
    expect(h.api.calls.filter((c) => c.method === "examAnswer").map((c) => c.args)).toEqual([["g1", [0, 2], { pageId: "p1" }]]);
    expect(submit()).toBeNull();
    expect(opts(b.el, "g1").map((x) => x.classList.contains("ew-right"))).toEqual([true, false, true, false]);
    warn.mockRestore();
  });

  it("a follow-up chosen in the controller redraws its row (the hub's state notification), nothing else does", async () => {
    const h = harness(demoPageExam());
    const parent = document.createElement("div");
    const off = mountExamBlock(parent, "p1", h.port);
    await flush();
    opts(parent, "e3")[0]!.click();
    await flush(); await flush();
    const row = () => [...parent.querySelectorAll<HTMLButtonElement>('.ew-check[data-item="e3"] .ew-follow button')];
    const before = parent.querySelector(".ew-examb")!.firstElementChild;
    h.notify();
    expect(parent.querySelector(".ew-examb")!.firstElementChild).toBe(before);   // no change: not redrawn
    h.views.set("exam:e3", { kind: "done", choice: "learned", note: "" });
    h.notify();
    expect(row().map((x) => [x.textContent, x.getAttribute("aria-pressed"), x.disabled])).toEqual([
      ["粗心答错", null, true], ["现已掌握", "true", false], ["尚未掌握", null, true]]);
    off();
  });

  it("mountExamBlock: inserted before `before`, read again only when the controller changes; the cleanup removes it", async () => {
    const h = harness(demoPageExam());
    const parent = document.createElement("div");
    const heading = parent.appendChild(document.createElement("h2"));
    const off = mountExamBlock(parent, "p1", h.port, heading);
    await flush();
    expect(parent.firstElementChild!.className).toBe("ew ew-inline evowiki-exam-host");
    h.notify();
    expect(h.pe).toHaveBeenCalledTimes(1);
    h.hub.current = { ...h.src };
    h.notify();
    await flush();
    expect(h.pe).toHaveBeenCalledTimes(2);
    off();
    expect(parent.childElementCount).toBe(1);
  });

  it("#78 sends displayed pageId and itemVersion on both graded answer and self-report", async () => {
    const out = page({ items: [
      graded({ item_id: "g2", correct: [0], answer: "A", item_version: "v1:aaa" }),
      item({ item_id: "s2", has_key: false, answer: null, explanation: null, item_version: "v1:bbb" }),
    ] });
    const h = harness(null);
    h.api.__setPageExam("p2", out);
    const b = createExamBlock("p2", h.port);
    await b.refresh();
    opts(b.el, "g2")[0]!.click();
    press(b.el, "s2", "我已完成");
    await flush(); await flush(); await flush();
    expect(h.api.calls.filter((c) => c.method === "examAnswer").map((c) => c.args)).toEqual([
      ["g2", [0], { pageId: "p2", itemVersion: "v1:aaa" }],
    ]);
    expect(h.api.calls.filter((c) => c.method === "examSelf").map((c) => c.args)).toEqual([
      ["s2", "done", { pageId: "p2", itemVersion: "v1:bbb" }],
    ]);
  });

  it("C29 drops stale answer() and report() outcomes after A → B → A account switch across await", async () => {
    const out = page({ items: [
      graded({ item_id: "g9", correct: [0], answer: "A" }),
      item({ item_id: "s9", has_key: false, answer: null, explanation: null }),
    ] });
    let gen = 1;
    let releaseAnswer!: () => void;
    let rejectReport!: (e: unknown) => void;
    const h = harness(out);
    h.port.accountGen = () => gen;
    h.src.examAnswer = () => new Promise((ok) => { releaseAnswer = () => ok({ status: "score" }); });
    h.src.examSelf = () => new Promise((_ok, bad) => { rejectReport = bad; });
    const b = createExamBlock("p1", h.port);
    await b.refresh();
    expect(h.pe).toHaveBeenCalledTimes(1);

    // Trigger both answer() and report() on Account A (gen 1)
    opts(b.el, "g9")[0]!.click();
    press(b.el, "s9", "我已完成");
    expect(h.port.ui.get("g9")?.answering).toBe(true);
    expect(h.port.ui.get("s9")?.sending).toBe("done");

    // Simulate A → B → A switch (examUi cleared, accountGen bumped to 3, fresh controller)
    gen = 2;
    h.port.ui.clear();
    h.hub.current = null;
    gen = 3;
    const freshUiG = freshItemUi();
    const freshUiS = freshItemUi();
    h.port.ui.set("g9", freshUiG);
    h.port.ui.set("s9", freshUiS);
    // Even if hub.current points back to a controller with the same identity (or same ref in mock), gen mismatch drops stale outcomes
    h.hub.current = h.src;

    const warn = vi.spyOn(console, "warn").mockImplementation(() => undefined);
    releaseAnswer();
    rejectReport(new ApiError(500, "stale failure"));
    await flush(); await flush();

    // Fresh account's UI state is untouched and no stale refresh/error occurred
    expect(freshUiG).toEqual(freshItemUi());
    expect(freshUiS).toEqual(freshItemUi());
    expect(h.pe).toHaveBeenCalledTimes(1);
    expect(warn).not.toHaveBeenCalled();
    warn.mockRestore();
  });
});
