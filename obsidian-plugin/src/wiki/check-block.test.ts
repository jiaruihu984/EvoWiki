import { describe, expect, it, vi } from "vitest";
import { ApiError } from "../api/errors";
import { CheckBlockHub, forgetCurrentChecks, mountCheckBlock, parseCheckBlock, renderCheckBlock } from "./check-block";
import { firstPage, newGoal, setup, until, view } from "./controller-test-kit";
import { WIKI_COPY } from "./copy";
import { btns } from "./render-test-kit";
import { type CheckOut, IDK } from "./schema";
import type { WikiState } from "./state";

const SRC = "page: p1\nsection: s5\n";

async function opened() {
  const s = setup();
  await firstPage(s.c);
  const hub = new CheckBlockHub();
  hub.set(s.c);
  const el = document.createElement("div");
  const stop = mountCheckBlock(el, SRC, hub);
  return { ...s, hub, el, stop };
}
const options = (el: HTMLElement) => btns(el, ".ew-check > .ew-opts > button.ew-o:not(.ew-idk)");
const idk = (el: HTMLElement) => btns(el, ".ew-check > .ew-opts > button.ew-o.ew-idk")[0]!;
/** no result sentence after answering — the options' colours say it. */
const verdict = (el: HTMLElement) => el.querySelector(".ew-res")?.textContent ?? null;

describe("parseCheckBlock", () => {
  it("reads page and section lines (CRLF, spaces, other lines ignored); null when one is missing", () => {
    expect(parseCheckBlock(SRC)).toEqual({ pageId: "p1", sectionId: "s5" });
    expect(parseCheckBlock("\r\n  page :  p_x \r\nnote: hi\r\nsection: s-1\r\n")).toEqual({ pageId: "p_x", sectionId: "s-1" });
    expect(parseCheckBlock("page: p1\n")).toBeNull();
    expect(parseCheckBlock("section: s5")).toBeNull();
    expect(parseCheckBlock("page: a b\nsection: s5")).toBeNull();
    expect(parseCheckBlock("")).toBeNull();
  });
});

describe("renderCheckBlock without the question at hand", () => {
  it("unreadable block / section gone or not a check: one plain line; no wiki yet / another page open: one button that opens it", async () => {
    const one = (el: HTMLElement) => { expect(el.querySelectorAll("button")).toHaveLength(0); expect(el.className).toBe("ew-muted"); return el.textContent; };
    expect(one(renderCheckBlock("hello", null))).toBe(WIKI_COPY.checkUnreadable);
    expect(renderCheckBlock(SRC, null).textContent).toBe(WIKI_COPY.checkOpen);
    const { c } = setup();
    expect(renderCheckBlock(SRC, c).textContent).toBe(WIKI_COPY.checkOpen); // nothing open
    await firstPage(c);
    const opened: string[] = [];
    const go = renderCheckBlock("page: p9\nsection: s5", c, (id) => { opened.push(id); }) as HTMLButtonElement;
    expect(go.textContent).toBe(WIKI_COPY.checkOpen);
    go.click();
    expect(opened).toEqual(["p9"]);                 // one click, no trip to the sidebar
    expect(one(renderCheckBlock("page: p1\nsection: s99", c))).toBe(WIKI_COPY.checkGone);
    expect(one(renderCheckBlock("page: p1\nsection: s4", c))).toBe(WIKI_COPY.checkGone); // s4 is not a check
  });
});

describe("the check card (app.js checkCard)", () => {
  it("the demo's DOM: .ew wrapper > .ew-check > .ew-h (icon + title), .ew-stem, .ew-opts with 「A. …」 and the dashed 不知道", async () => {
    const { c, el } = await opened();
    const check = view(c).page.sections.find((x) => x.id === "s5")!.check!;
    const card = el.querySelector(":scope > .ew.ew-inline > .ew-check")!;
    expect([...card.children].map((x) => x.className)).toEqual(["ew-h", "ew-stem", "ew-opts"]);
    const head = card.querySelector(".ew-h")!;
    expect(head.firstElementChild?.tagName.toLowerCase()).toBe("svg");
    expect(head.firstElementChild?.getAttribute("viewBox")).toBe("0 0 24 24");
    expect(head.textContent).toBe("小测");
    expect(card.querySelector(".ew-stem")?.textContent).toBe(check.stem);
    expect(options(el).map((b) => b.textContent)).toEqual(check.options.map((o, i) => `${String.fromCharCode(65 + i)}. ${o}`));
    expect(idk(el).textContent).toBe(WIKI_COPY.idk);
    expect(btns(el, "button").every((b) => !b.disabled && b.type === "button")).toBe(true);
    expect(verdict(el)).toBeNull();
  });

  it("a right answer goes through the controller (POST checks/s5): .ew-right, no sentence, the options disabled, the confidence row", async () => {
    const { api, c, el } = await opened();
    const n = api.calls.length;
    options(el)[1]!.click();
    await until(() => view(c).page.sections.find((x) => x.id === "s5")!.check!.answered !== null && c.state.busy === null);
    expect(api.calls.slice(n).map((x) => x.method)[0]).toBe("answerCheck");
    expect(api.calls[n]?.args).toEqual(["p1", "s5", 1, expect.stringMatching(/^art_[0-9a-f]{24}$/) as string]);
    expect(options(el)[1]!.className).toBe("ew-o ew-right");
    expect(el.querySelectorAll(".ew-wrong")).toHaveLength(0);
    expect(verdict(el)).toBeNull();
    expect(view(c).sectionNotes.s5).toBeUndefined();
    expect(btns(el, ".ew-opts > button").every((b) => b.disabled)).toBe(true);
    expect(btns(el, ".ew-follow button").map((b) => b.textContent)).toEqual(["完全掌握", "有点印象", "全凭直觉"]);
  });

  it("a wrong answer: the picked one .ew-wrong, the right one .ew-right, no sentence, then .ew-follow with the three buttons only", async () => {
    const { c, el } = await opened();
    options(el)[0]!.click();
    await until(() => view(c).page.sections.find((x) => x.id === "s5")!.check!.answered !== null && c.state.busy === null);
    expect(options(el)[0]!.className).toBe("ew-o ew-wrong");
    expect(options(el)[0]!.querySelector(".ew-misconception")?.textContent).toMatch(/^误以为「.+」是对的$/);
    expect(options(el)[1]!.className).toBe("ew-o ew-right");
    expect(el.querySelectorAll(".ew-misconception")).toHaveLength(1);
    expect(verdict(el)).toBeNull();
    const f = el.querySelector(".ew-check > .ew-follow")!;
    expect([...f.children].map((x) => x.className)).toEqual(["ew-row"]);
    expect(btns(f as HTMLElement, ".ew-row > button.ew-btn").map((b) => b.textContent)).toEqual(["粗心答错", "现已掌握", "尚未掌握"]);
  });

  it("不知道: the dashed button .ew-wrong, the right option green, no sentence; no 粗心答错", async () => {
    const { api, c, el } = await opened();
    const n = api.calls.length;
    idk(el).click();
    await until(() => view(c).page.sections.find((x) => x.id === "s5")!.check!.answered !== null && c.state.busy === null);
    expect(api.calls[n]?.args).toEqual(["p1", "s5", IDK, expect.stringMatching(/^art_[0-9a-f]{24}$/) as string]);
    expect(idk(el).className).toBe("ew-o ew-idk ew-wrong");
    expect(options(el)[1]!.className).toBe("ew-o ew-right");
    expect(verdict(el)).toBeNull();
    expect(btns(el, ".ew-follow .ew-btn").map((b) => b.textContent)).toEqual(["现已掌握", "尚未掌握"]);
  });

  it("offline: nothing is sent; the controller's offline line shows under the options (.ew-muted), still answerable", async () => {
    const { api, conn, el } = await opened();
    conn.emit("offline");
    const n = api.calls.length;
    options(el)[1]!.click();
    expect(api.calls.length).toBe(n);
    expect(el.querySelector(".ew-check > .ew-muted")?.textContent).toBe(WIKI_COPY.offline);
    expect(options(el).every((b) => !b.disabled)).toBe(true);
  });

  it("hides the draft at the first outline and shows checks on completion", async () => {
    const { c, api } = setup();
    const hub = new CheckBlockHub();
    hub.set(c);
    const host = document.createElement("div");
    mountCheckBlock(host, SRC, hub);
    const original = api.organize.bind(api);
    let draft = false;
    api.organize = (id, on, opts) => original(id, (event) => {
      on(event);
      if (event.event === "outline") draft = view(c).page.write?.draft === true && host.hidden && !host.querySelector("button");
    }, opts);
    await firstPage(c);
    expect(draft).toBe(true);
    expect(host.hidden).toBe(false);
    expect(options(host).length).toBeGreaterThan(0);
  });

  it.each([false, true])("answers once without interrupting a pin, retained page: %s", async (retained) => {
    const { c, el, api } = await opened();
    await c.init();
    if (retained) await newGoal(c, "另一页");
    const pin = api.pin.bind(api);
    let release!: () => void;
    const gate = new Promise<void>((resolve) => { release = resolve; });
    api.pin = async (...args) => { await gate; return pin(...args); };
    const p = c.togglePin("s3");
    expect(c.state.busy?.what).toBe("pin");
    expect(options(el).every((b) => !b.disabled)).toBe(true);
    expect(el.textContent).not.toContain(WIKI_COPY.reviewBlockedBusy);
    const progress = api.progressReads;
    const start = api.calls.length;
    const button = options(el)[1]!;
    button.click();
    button.click();
    expect(c.state.answeringChecks.has("p1:s5")).toBe(true);
    expect(options(el).every((b) => b.disabled)).toBe(true);
    await until(() => api.calls.slice(start).some((x) => x.method === "kGrid"));
    const calls = api.calls.slice(start);
    expect(calls.filter((x) => x.method === "answerCheck")).toHaveLength(1);
    expect(api.progressReads).toBeGreaterThan(progress);
    expect(el.querySelector(".ew-right")).not.toBeNull();
    expect(el.querySelector(".ew-follow")).not.toBeNull();
    expect(c.state.busy?.what).toBe("pin");
    release();
    await p;
  });

  it("answers during reorganization without landing an old snapshot over the stream", async () => {
    const { c, api, el, sync } = await opened();
    let release!: () => void;
    const gate = new Promise<void>((resolve) => { release = resolve; });
    api.organize = async (id, on) => {
      const page = view(c).page;
      on({ event: "outline", data: { page_id: id, source: "organizer", profile: "", assumed: [], sections: page.sections.filter((s) => !s.check), dropped_checks: [] } });
      on({ event: "section_delta", data: { section_id: "s1", heading: null, cue: "", body: "live" } });
      await gate;
      on({ event: "done", data: { page_id: id, llm_calls: 0, cost_usd: 0, model: "fake", fallback: false, prefetched: false } });
    };
    const writing = c.organize();
    const before = sync.runs.length;
    const read = vi.spyOn(api, "openPage");
    expect(options(el)[1]!.disabled).toBe(false);
    await c.answerCheck("s5", 1);
    await until(() => el.querySelector(".ew-right") !== null);
    expect(view(c).streaming.s1?.body).toBe("live");
    expect(read).not.toHaveBeenCalled();
    expect(sync.runs).toHaveLength(before);
    expect(c.state.busy?.what).toBe("organize");
    release();
    await writing;
    expect(options(el)[1]!.className).toContain("ew-right");
  });
});

describe("marks edge cases (a fixed check on the open page)", () => {
  async function withCheck(check: CheckOut) {
    const { c } = setup();
    await firstPage(c);
    const v = view(c);
    const state: WikiState = { ...c.state, page: { kind: "open", ...v, page: { ...v.page,
      sections: v.page.sections.map((x) => (x.id === "s5" ? { ...x, check } : x)) } } };
    return renderCheckBlock(SRC, { state, subscribe: () => () => undefined, answerCheck: () => undefined });
  }
  const base = { stem: "Q", options: ["x", "y", "z"], artifact_id: null, followup: null };
  const v = (el: HTMLElement) => el.querySelector(":scope > .ew-res")?.textContent ?? null;

  it("wrong without the key's index: only the pick marked, no sentence; 不知道 without it says nothing", async () => {
    const wrong = await withCheck({ ...base, answered: 0, correct_index: null, correct: false });
    expect(v(wrong)).toBeNull();
    expect(wrong.querySelectorAll(".ew-o")[0]!.classList.contains("ew-wrong")).toBe(true);
    expect(wrong.querySelectorAll(".ew-right")).toHaveLength(0);
    const idkEl = await withCheck({ ...base, answered: IDK, correct_index: null, correct: null });
    expect(v(idkEl)).toBeNull();
  });

  it("不知道 as the server answers it (correct null, the key's index): the key green, 不知道 marked red, no sentence", async () => {
    const el = await withCheck({ ...base, answered: IDK, correct_index: 2, correct: null });
    expect(el.querySelectorAll(".ew-o")[2]!.classList.contains("ew-right")).toBe(true);
    expect(el.querySelector(".ew-idk")!.classList.contains("ew-wrong")).toBe(true);
    expect(v(el)).toBeNull();
  });
});

describe("CheckBlockHub / mountCheckBlock", () => {
  it("while a section streams, changes in one frame are told once at the next; an unchanged card is not rebuilt", async () => {
    const { c } = await opened();
    const open = view(c);
    let state: WikiState = c.state;
    const fns = new Set<() => void>();
    const change = (streaming: boolean): void => {
      state = { ...state, page: { ...open, kind: "open", streaming: streaming ? { s1: { cue: "", body: String(Math.random()), heading: null } } : {} } };
      for (const fn of fns) fn();
    };
    const frames: FrameRequestCallback[] = [];
    vi.stubGlobal("requestAnimationFrame", (f: FrameRequestCallback) => frames.push(f));
    try {
      const hub = new CheckBlockHub();
      hub.set({ get state() { return state; }, subscribe: (fn) => { fns.add(fn); return () => fns.delete(fn); }, answerCheck: vi.fn() });
      const el = document.createElement("div");
      mountCheckBlock(el, SRC, hub);
      const card = el.querySelector(".ew-check");
      let told = 0;
      hub.subscribe(() => { told++; });
      change(true); change(true); change(true);
      expect(told).toBe(1);
      frames.shift()!(0);
      expect(told).toBe(2);
      change(false);
      expect(told).toBe(3);
      expect(el.querySelector(".ew-check")).toBe(card);
    } finally { vi.unstubAllGlobals(); }
  });

  it("fully hides an explicitly mastered check, including its host, without an opener or empty card", async () => {
    const { c } = await opened();
    const p = view(c);
    expect(p.page.sections.find((s) => s.id === "s5")!.cells.length).toBeGreaterThan(0);
    const state: WikiState = { ...c.state, page: { ...p, kind: "open", page: { ...p.page,
      sections: p.page.sections.map((s) => s.id === "s5" ? { ...s, cells: s.cells.map((cell) => ({ ...cell, declared: "know" as const })) } : s),
    } } };
    const hub = new CheckBlockHub();
    hub.set({ state, subscribe: () => () => undefined, answerCheck: vi.fn() });
    const host = document.createElement("div");
    const dispose = mountCheckBlock(host, SRC, hub);
    expect(host.hidden).toBe(true);
    expect(host.textContent).toBe("");
    expect(host.querySelector("button, .ew-check")).toBeNull();
    dispose();
  });

  it("keeps an earlier note's question through the next page and a Markdown remount; answers its own page", async () => {
    const { c, api, hub, el, stop } = await opened();
    const stem = el.querySelector(".ew-stem")!.textContent;
    await newGoal(c, "另一页");
    const otherId = view(c).page.page_id;
    const otherSections = (await api.getPage(otherId)).sections;
    expect(otherId).not.toBe("p1");
    expect(el.querySelector(".ew-stem")?.textContent).toBe(stem);
    stop();
    const remount = document.createElement("div");
    const dispose = mountCheckBlock(remount, SRC, hub, (id) => c.followPage(id));
    expect(remount.querySelector(".ew-stem")?.textContent).toBe(stem);
    const start = api.calls.length;
    options(remount)[1]!.click();
    await until(() => c.state.busy === null && api.calls.slice(start).some((x) => x.method === "answerCheck"));
    expect(api.calls.slice(start).filter((x) => x.method === "answerCheck").map((x) => x.args.slice(0, 3)))
      .toEqual([["p1", "s5", 1]]);
    expect((await api.getPage(otherId)).sections).toEqual(otherSections);
    await until(() => remount.querySelectorAll(".ew-right").length === 1);
    dispose();
  });

  it("does not submit a retained question if another page wins while its page is being opened", async () => {
    const { c, api, hub } = await opened();
    await newGoal(c, "另一页");
    let release!: () => void;
    const open = vi.fn(() => new Promise<void>((resolve) => { release = resolve; }));
    const host = document.createElement("div");
    const dispose = mountCheckBlock(host, SRC, hub, open);
    const start = api.calls.length;
    options(host)[0]!.click();
    expect(open).toHaveBeenCalledWith("p1");
    release();
    await Promise.resolve();
    expect(api.calls.slice(start).some((x) => x.method === "answerCheck")).toBe(false);
    dispose();
  });

  it("keeps answered colours across page switches and clears retained questions when the controller changes", async () => {
    const { c, hub, el } = await opened();
    await c.answerCheck("s5", 1);
    await newGoal(c, "另一页");
    expect(el.querySelectorAll(".ew-right")).toHaveLength(1);
    expect(options(el).every((b) => b.disabled)).toBe(true);
    hub.set(setup().c);
    expect(el.querySelector(".ew-check")).toBeNull();
    expect(el.textContent).toBe(WIKI_COPY.checkOpen);
  });

  it("refreshes a rewritten question before answering and does not submit the old option to its replacement", async () => {
    const { c, api, hub } = await opened();
    await newGoal(c, "另一页");
    const openPage = api.openPage.bind(api);
    vi.spyOn(api, "openPage").mockImplementation(async (id, opts) => {
      const page = await openPage(id, opts);
      return { ...page, sections: page.sections.map((section) => section.id === "s5" && section.check !== null
        ? { ...section, check: { ...section.check, artifact_id: "art_replaced", stem: "Updated question" } } : section) };
    });
    const host = document.createElement("div");
    const dispose = mountCheckBlock(host, SRC, hub, (id) => c.followPage(id));
    const start = api.calls.length;
    options(host)[0]!.click();
    await until(() => host.querySelector(".ew-stem")?.textContent === "Updated question");
    expect(api.calls.slice(start).some((x) => x.method === "answerCheck")).toBe(false);
    dispose();
  });

  it("redraws when the controller arrives, changes or goes away; the cleanup stops redraws", async () => {
    const hub = new CheckBlockHub();
    const el = document.createElement("div");
    el.textContent = "page: p1"; // Obsidian's raw text is replaced
    const stop = mountCheckBlock(el, SRC, hub);
    expect(el.textContent).toBe(WIKI_COPY.checkOpen);
    const { c } = setup();
    hub.set(c);
    expect(el.textContent).toBe(WIKI_COPY.checkOpen);
    await firstPage(c); // the controller notifies → the card appears
    expect(el.querySelector(".ew-check")).not.toBeNull();
    hub.set(null);
    expect(el.textContent).toBe(WIKI_COPY.checkOpen);
    hub.set(c);
    stop();
    hub.set(null);
    expect(el.querySelector(".ew-check")).not.toBeNull(); // no longer redrawn
  });

  it("set(null) unsubscribes from the old controller", async () => {
    const hub = new CheckBlockHub();
    const { c } = setup();
    hub.set(c);
    let n = 0;
    hub.subscribe(() => n++);
    hub.set(null);
    n = 0;
    await firstPage(c);
    expect(n).toBe(0);
  });
});

describe("a page's checks are one quiz, one question at a time", () => {
  it("the first block draws 1/2 and the other draws nothing; 下一题 appears once answered and shows the second", async () => {
    const s = setup();
    const read = s.api.openPage.bind(s.api);
    s.api.openPage = async (id) => {
      const page = await read(id);
      const check = page.sections.find((x) => x.id === "s5")!;
      return { ...page, sections: [...page.sections, { ...check, id: "s6", check: { ...check.check!, stem: "第二题" } }] };
    };
    await firstPage(s.c);
    const hub = new CheckBlockHub();
    hub.set(s.c);
    const first = document.createElement("div");
    const second = document.createElement("div");
    mountCheckBlock(first, SRC, hub);
    mountCheckBlock(second, "page: p1\nsection: s6\n", hub);
    expect(second.hidden).toBe(true);
    expect(first.querySelector(".ew-qpg-n")?.textContent).toBe("1/2");
    expect(first.querySelector(".ew-qpg-next")).toBeNull();
    options(first)[0]!.click();
    await until(() => first.querySelector(".ew-qpg-next") !== null);
    btns(first, ".ew-qpg-next")[0]!.click();
    expect(first.querySelector(".ew-qpg-n")?.textContent).toBe("2/2");
    expect(first.querySelector(".ew-stem")?.textContent).toBe("第二题");
    expect(second.hidden).toBe(true);
  });
  it("an answered question stays (verdict, confidence row, 下一题), its feedback too; only 下一题 moves on", async () => {
    forgetCurrentChecks();
    const s = setup();
    const read = s.api.openPage.bind(s.api);
    s.api.openPage = async (id) => {
      const page = await read(id);
      const check = page.sections.find((x) => x.id === "s5")!;
      return { ...page, sections: [...page.sections, { ...check, id: "s6", check: { ...check.check!, stem: "第二题" } }] };
    };
    await firstPage(s.c);
    const hub = new CheckBlockHub();
    hub.set(s.c);
    const first = document.createElement("div");
    mountCheckBlock(first, SRC, hub);
    const stem = first.querySelector(".ew-stem")!.textContent;
    options(first)[1]!.click();
    await new Promise((r) => setTimeout(r, 100));
    expect(first.querySelector(".ew-qpg-n")?.textContent).toBe("1/2");          // still the answered one, not question 2
    expect(first.querySelector(".ew-stem")!.textContent).toBe(stem);
    expect(first.querySelector(".ew-qpg-next")).not.toBeNull();
    const confident = first.querySelector<HTMLButtonElement>(".ew-follow .ew-row button")!;
    confident.click();
    await new Promise((r) => setTimeout(r, 450));
    expect(first.querySelector(".ew-qpg-n")?.textContent).toBe("1/2");
    expect(first.querySelector('.ew-follow [aria-pressed="true"]')).not.toBeNull();
    first.querySelector<HTMLButtonElement>(".ew-qpg-next")!.click();
    expect(first.querySelector(".ew-qpg-n")?.textContent).toBe("2/2");
    expect(first.querySelector(".ew-stem")!.textContent).toBe("第二题");
  });

  it("a failed confidence feedback is visible and retryable, and neither it nor the retry leaves the question", async () => {
    forgetCurrentChecks();
    const s = setup();
    const read = s.api.openPage.bind(s.api);
    s.api.openPage = async (id) => {
      const page = await read(id);
      const check = page.sections.find((x) => x.id === "s5")!;
      return {
        ...page,
        sections: [
          ...page.sections,
          { ...check, id: "s6", check: { ...check.check!, stem: "第二题", artifact_id: "art_000000000000000000000006" } },
          { ...check, id: "s7", check: { ...check.check!, stem: "第三题", artifact_id: "art_000000000000000000000007" } },
        ],
      };
    };
    await firstPage(s.c);
    const hub = new CheckBlockHub();
    hub.set(s.c);
    const first = document.createElement("div");
    mountCheckBlock(first, SRC, hub);
    const stem1 = first.querySelector(".ew-stem")!.textContent;

    // Answer Q1 right
    options(first)[1]!.click();
    await until(() => first.querySelector(".ew-follow .ew-row button") !== null);
    expect(first.querySelector(".ew-qpg-n")?.textContent).toBe("1/3");

    // Fail the first confidence feedback request
    s.api.failNext("followup", new ApiError(500, "network boom"));

    vi.useFakeTimers({ toFake: ["setTimeout"] });
    try {
      const btnSure = first.querySelector<HTMLButtonElement>(".ew-follow .ew-row button")!;
      btnSure.click();
      // Let the failed followup promise settle
      await vi.waitFor(() => expect(first.querySelector('.ew-follow [role="alert"]')).not.toBeNull());
      // Advance >= 300ms — MUST NOT auto-advance!
      await vi.advanceTimersByTimeAsync(500);
      expect(first.querySelector(".ew-qpg-n")?.textContent).toBe("1/3");
      expect(first.querySelector(".ew-stem")?.textContent).toBe(stem1);
      const alert = first.querySelector('.ew-follow [role="alert"]');
      expect(alert?.textContent).toBeTruthy();
      const retryBtn = first.querySelector<HTMLButtonElement>(".ew-follow .ew-row button")!;
      expect(retryBtn.disabled).toBe(false);

      retryBtn.click();
      await vi.waitFor(() => expect(first.querySelector('.ew-follow [aria-pressed="true"]')).not.toBeNull());
      expect(first.querySelector(".ew-qpg-n")?.textContent).toBe("1/3");
      await vi.advanceTimersByTimeAsync(1300);
      expect(first.querySelector(".ew-qpg-n")?.textContent).toBe("1/3");
    } finally {
      vi.useRealTimers();
    }
    s.c.dispose();
  });

  it("when current page is in error state, check block shows visible error and retry button", async () => {
    const s = setup();
    await firstPage(s.c);
    // Start a fresh controller over the same API where the page hasn't been loaded yet
    const s2 = setup({ api: s.api });
    s2.api.failNext("openPage", new ApiError(503, "server down"));
    const hub = new CheckBlockHub();
    hub.set(s2.c);
    const host = document.createElement("div");
    const openSpy = vi.fn((id: string) => s2.c.followPage(id));
    mountCheckBlock(host, SRC, hub, openSpy);

    await s2.c.followPage("p1");
    expect(s2.c.state.page.kind).toBe("error");
    const alert = host.querySelector('[role="alert"]');
    expect(alert).not.toBeNull();
    const retryBtn = host.querySelector<HTMLButtonElement>('[data-action="check-retry"]');
    expect(retryBtn).not.toBeNull();
    expect(retryBtn!.textContent).toBe(WIKI_COPY.retry);

    retryBtn!.click();
    await until(() => s2.c.state.page.kind === "open");
    expect(openSpy).toHaveBeenCalledWith("p1");
    expect(host.querySelector(".ew-check")).not.toBeNull();
    s.c.dispose();
    s2.c.dispose();
  });
});
