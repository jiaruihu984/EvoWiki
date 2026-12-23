/**
 * 真题练习 at the bottom of a wiki note = app.js `examBlock`: `div.ew-examb` with h3 真题练习 + the ? 「来自《X》的往年题」,
 * then one card per question (exam-model.ts says what each shows): a graded one is the page's 小测 card (`div.ew-check`,
 * check-block.ts markup; answered through POST /wiki/exam/items/{id}/answer, the follow-ups as on a 小测), the others
 * `div.ew-exi`. Drawn by the plugin above the 读完了 block in Reading view and Live
 * Preview (end-block-view.ts), never written into the note. Nothing is drawn while there is nothing to show; a failed read
 * keeps what was shown (logged). A self-report turns its question's buttons off until the answer; on 409 / duplicate the server
 * kept an earlier report, so this pick is not shown: the block is read again (今日已完成), no error; any other failure says
 * 未能记录，请重试.
 */
import { btn, el } from "../../ui/ew";
import { inlineEl } from "../../ui/inline-md";
import { followupHostOf, questionIcon } from "../check-block";
import { WIKI_COPY } from "../copy";
import { type FollowupHost, renderCheckFollow } from "../followup";
import { qTip } from "../q-tip";
import { letter } from "../render-common";
import { IDK, type ExamSelfOut, type PageExamOut } from "../schema";
import {
  EXAM_COPY, type ExamCheckView, type ExamItemUi, type ExamItemView, type ExamResult, type ExamSubmitOpts, examView, freshItemUi, reportOutcome,
} from "./exam-model";

/** What the block calls: WikiController satisfies it (with the follow-up methods, FollowupHost). */
export interface ExamSource extends Partial<FollowupHost> {
  /** The page's 真题练习; null = not offered here (the demo, not set up). Throws when it cannot be read. */
  pageExam(pageId: string): Promise<PageExamOut | null>;
  examSelf(itemId: string, result: ExamResult, opts?: ExamSubmitOpts): Promise<ExamSelfOut>;
  /** A graded question answered on the page ([-1] = 不知道). */
  examAnswer(itemId: string, choice: number[], opts?: ExamSubmitOpts): Promise<ExamSelfOut>;
  /** The open page's title (the follow-ups quote it to the assistant); "" when it is not open. */
  examPageTitle(pageId: string): string;
}
/** The current controller (null before the wiki is used) and its change notifications (end-block.ts EndHub). */
interface ExamHub { readonly current: ExamSource | null; subscribe(fn: () => void): () => void }
export interface ExamPort {
  hub: ExamHub;
  /** Each question's state for this plugin session (a redrawn note keeps 看答案 and the pressed choice). */
  ui: Map<string, ExamItemUi>;
  /** Optional account generation counter (bumped on every identity switch, including A → B → A). */
  accountGen?: () => number;
}

interface ExamBlock {
  el: HTMLElement; refresh(): Promise<void>; destroy(): void;
  /** The controller's state changed: redraws when a follow-up row of this block changed (sending → chosen / failed). */
  stateChanged(): void;
}

/** The last read of each page, per controller: a remounted block (every note switch) draws it at once, then reads again. */
const lastRead = new WeakMap<ExamSource, Map<string, PageExamOut | null>>();
const readsOf = (src: ExamSource): Map<string, PageExamOut | null> => {
  let m = lastRead.get(src);
  if (m === undefined) { m = new Map(); lastRead.set(src, m); }
  return m;
};

/** Builds the block for `pageId` (its last read, else empty until refresh() has read it). */
export function createExamBlock(pageId: string, port: ExamPort): ExamBlock {
  const host = el("div");
  host.className = "ew ew-inline evowiki-exam-host";
  host.dataset.page = pageId;
  const b = el("div", "examb");
  const first = port.hub.current;
  let data: PageExamOut | null = first === null ? null : readsOf(first).get(pageId) ?? null;
  let seq = 0;
  let shownSig = "";
  let stopped = false;
  /** Questions whose 题目材料 is unfolded (kept across redraws). */
  const opened = new Set<string>();

  const uiOf = (id: string): ExamItemUi => {
    let u = port.ui.get(id);
    if (u === undefined) { u = freshItemUi(); port.ui.set(id, u); }
    return u;
  };

  function contextOf(v: { id: string; context: string | null }): HTMLElement | null {
    if (v.context === null) return null;
    const d = el("details", "exctx");
    d.open = opened.has(v.id);
    d.addEventListener("toggle", () => { if (d.open) opened.add(v.id); else opened.delete(v.id); });
    d.append(el("summary", "", () => (EXAM_COPY.context)), inlineEl("div", "", v.context));
    return d;
  }

  /** check-block.ts card: `.ew-check` > `.ew-h` (? + 第 N 题 + 《X》p.N), the passage, `.ew-stem`, `.ew-opts` (A–D + 不知道). */
  function checkCard(v: ExamCheckView): HTMLElement {
    const box = el("div", "check exq");
    box.dataset.item = v.id;
    const answered = v.answered;
    box.dataset.answered = String(answered !== null);
    const head = el("div", "h");
    head.append(questionIcon(), el("span", "", v.heading));
    if (v.cite !== "") head.append(el("span", "faint", v.cite));
    box.append(head);
    const ctx = contextOf(v);
    if (ctx !== null) box.append(ctx);
    box.append(inlineEl("div", "stem", v.stem));
    const opts = el("div", "opts");
    const off = answered !== null || v.sending;
    const option = (i: number, label: string, cls: string): HTMLButtonElement => {
      const b = inlineEl("button", cls, label);
      b.type = "button";
      b.disabled = off;
      if (answered !== null) {
        if (v.correct?.includes(i)) b.classList.add("ew-right");
        else if (answered.includes(i)) b.classList.add("ew-wrong");
      } else if (v.multi && i !== IDK) b.setAttribute("aria-pressed", String(v.chosen.includes(i)));
      else if (v.chosen.includes(i)) b.setAttribute("aria-pressed", "true");
      b.onclick = () => {
        if (v.multi && i !== IDK) {
          const u = uiOf(v.id);
          const base = u.chosen.filter((x) => x !== IDK);
          u.chosen = base.includes(i) ? base.filter((x) => x !== i) : [...base, i].sort((a, z) => a - z);
          u.retryChoice = null;
          draw();
        } else void answer(v.id, [i]);
      };
      return b;
    };
    v.options.forEach((o, i) => opts.append(option(i, `${letter(i)}. ${o}`, "o")));
    opts.append(option(IDK, WIKI_COPY.idk, "o idk"));
    box.append(opts);
    if (v.multi && answered === null) {
      const row = el("div", "row");
      const s = btn(() => (EXAM_COPY.submit), "round", () => { void answer(v.id, uiOf(v.id).chosen.filter((x) => x !== IDK)); });
      s.dataset.k = "submit";
      s.disabled = v.sending || v.chosen.filter((x) => x !== IDK).length === 0;
      row.append(s);
      box.append(row);
    }
    if (v.explanation !== null) box.append(inlineEl("div", "exwhy", v.explanation));
    const src = port.hub.current;
    const fu = src === null ? null : followupHostOf(src);
    if (v.followup !== null && fu !== null) {
      const title = src?.examPageTitle(pageId) ?? "";
      box.append(renderCheckFollow(fu, { kind: "exam", itemId: v.id, answerRef: v.followup.answerRef, pageId, pageTitle: title,
        sid: v.followup.sectionId, idk: v.followup.idk }, false, v.followup.idk ? "miss" : "wrong"));
    }
    if (v.error !== null) {
      const e = el("div", "err", v.error);
      e.setAttribute("role", "alert");
      box.append(e);
      if (v.canRetry) {
        const retry = btn(() => (WIKI_COPY.retry), "round", () => {
          const pending = uiOf(v.id).retryChoice;
          if (pending !== null && pending.length > 0) void answer(v.id, pending);
        });
        retry.dataset.k = "retry";
        box.append(retry);
      }
    }
    return box;
  }

  function card(v: ExamItemView): HTMLElement {
    const c = el("div", "exi");
    c.dataset.item = v.id;
    if (v.heading !== "" || v.cite !== "") {
      const h = el("div", "exh");
      if (v.heading !== "") h.append(el("b", "", v.heading));
      if (v.cite !== "") h.append(el("span", "faint", v.cite));
      c.append(h);
    }
    const ctx = contextOf(v);
    if (ctx !== null) c.append(ctx);
    c.append(inlineEl("div", "stem", v.stem));
    if (v.options.length > 0) {
      const o = el("div", "exopts");
      for (const x of v.options) o.append(inlineEl("div", "", x));
      c.append(o);
    }
    if (v.answer !== null) {
      const a = el("div", "exans");
      a.append(inlineEl("div", "", EXAM_COPY.answer(v.answer)));
      if (v.explanation !== null) a.append(inlineEl("div", "exwhy", v.explanation));
      c.append(a);
    }
    const row = el("div", "row");
    if (v.reveal) {
      const s = btn(() => (EXAM_COPY.show), "round", () => { uiOf(v.id).shown = true; draw(); });
      s.dataset.k = "show";
      row.append(s);
    }
    for (const x of v.buttons) {
      const result = x.result;
      const k = btn(x.label, "round", result === null ? null : () => { void report(v.id, result); });
      k.dataset.k = result ?? "today";
      k.disabled = x.disabled;
      if (x.pressed) k.setAttribute("aria-pressed", "true");
      row.append(k);
    }
    c.append(row);
    if (v.error !== null) {
      const e = el("div", "err", v.error);
      e.setAttribute("role", "alert");
      c.append(e);
      if (v.canRetry) {
        const retry = btn(() => (WIKI_COPY.retry), "round", () => {
          const pending = uiOf(v.id).retryResult;
          if (pending !== null) void report(v.id, pending);
        });
        retry.dataset.k = "retry";
        c.append(retry);
      }
    }
    return c;
  }

  function draw(): void {
    if (stopped) return;
    const v = examView(data, uiOf);
    if (v === null) { host.replaceChildren(); return; }
    if (b.parentElement !== host) host.replaceChildren(b);
    const head = el("div", "thead");
    head.append(el("h3", "", () => (EXAM_COPY.title)));
    if (v.tip !== null) head.append(qTip(v.tip, () => (EXAM_COPY.sourcesLabel)));
    b.replaceChildren(head, ...v.items.map((x) => (x.kind === "check" ? checkCard(x) : card(x))));
    shownSig = followSig();
  }

  /** The follow-up rows' states, as one string (what stateChanged compares). */
  function followSig(): string {
    const fu = port.hub.current === null ? null : followupHostOf(port.hub.current);
    if (fu === null || data === null) return "";
    return data.items.filter((it) => it.graded).map((it) => JSON.stringify(fu.followupView(`exam:${it.item_id}`))).join("|");
  }

  const submitOptsOf = (itemId: string): ExamSubmitOpts => {
    const itemVersion = data?.items.find((x) => x.item_id === itemId)?.item_version;
    return itemVersion ? { pageId, itemVersion } : { pageId };
  };

  const stillCurrent = (src: ExamSource, startGen: number | undefined): boolean =>
    !stopped && port.hub.current === src && (port.accountGen === undefined || port.accountGen() === startGen);

  /** One graded answer: its buttons off until the server has it, then the block read again (the key comes with it). */
  async function answer(itemId: string, choice: number[]): Promise<void> {
    const u = uiOf(itemId);
    const src = port.hub.current;
    const startGen = port.accountGen?.();
    const submitted = [...choice];
    if (u.answering || submitted.length === 0) return;
    if (src === null) { u.chosen = submitted; u.retryChoice = submitted; u.failed = true; draw(); return; }
    u.chosen = submitted; u.retryChoice = null; u.answering = true; u.failed = false;
    draw();
    let r: { ok: true; status: ExamSelfOut["status"] } | { ok: false; error: unknown };
    try { r = { ok: true, status: (await src.examAnswer(itemId, submitted, submitOptsOf(itemId))).status }; } catch (error) { r = { ok: false, error }; }
    if (!stillCurrent(src, startGen)) return;
    u.answering = false;
    if (reportOutcome(r) === "failed") {
      if (!r.ok) console.warn("EvoWiki: exam answer not recorded", r.error);
      u.failed = true;
      u.retryChoice = submitted;
      draw();
      return;
    }
    u.chosen = [];
    u.retryChoice = null;
    u.failed = false;
    await refresh();
  }

  async function report(itemId: string, result: ExamResult): Promise<void> {
    const u = uiOf(itemId);
    const src = port.hub.current;
    const startGen = port.accountGen?.();
    if (u.sending !== null || u.pick !== null) return;
    if (src === null) { u.retryResult = result; u.failed = true; draw(); return; }
    u.sending = result; u.failed = false; u.retryResult = null;
    draw();
    let r: { ok: true; status: ExamSelfOut["status"] } | { ok: false; error: unknown };
    try { r = { ok: true, status: (await src.examSelf(itemId, result, submitOptsOf(itemId))).status }; } catch (error) { r = { ok: false, error }; }
    if (!stillCurrent(src, startGen)) return;
    u.sending = null;
    const outcome = reportOutcome(r);
    if (outcome !== "failed") {
      if (outcome === "recorded") u.pick = result;
      u.retryResult = null;
      u.failed = false;
      draw();
      await refresh();
      return;
    }
    if (!r.ok) console.warn("EvoWiki: exam self-report not recorded", r.error);
    u.failed = true;
    u.retryResult = result;
    draw();
  }

  let misses = 0;
  async function refresh(): Promise<void> {
    const src = port.hub.current;
    const startGen = port.accountGen?.();
    const mine = ++seq;
    if (src === null) { data = null; draw(); return; }
    try {
      const got = await src.pageExam(pageId);
      if (!stillCurrent(src, startGen) || mine !== seq) return;
      data = got;
      readsOf(src).set(pageId, got);
      // The server's done is per (local) day: a pick from an earlier day, or one it no longer has, is dropped.
      for (const it of got?.items ?? []) {
        const u = port.ui.get(it.item_id);
        if (u !== undefined && !it.done && u.sending === null && u.pick !== null) u.pick = null;
      }
      misses = 0;
    } catch (e) {
      if (!stillCurrent(src, startGen) || mine !== seq) return;
      console.warn("EvoWiki: 真题练习 not read; keeping what is shown", e);
      // Nothing shown yet: whether this page has 真题 is not known, so it is read again a little later (a few times).
      if (data === null && misses < RETRY_MS.length) {
        const wait = RETRY_MS[misses++]!;
        window.setTimeout(() => { if (stillCurrent(src, startGen) && mine === seq) void refresh(); }, wait);
      }
    }
    draw();
  }

  if (data !== null) draw();
  return {
    el: host, refresh, destroy: () => { stopped = true; host.remove(); },
    stateChanged: () => { if (!stopped && followSig() !== shownSig) draw(); },
  };
}

/** When a first read of the block failed, it is read again after these waits. */
const RETRY_MS = [5_000, 20_000, 60_000];

/** Puts the block into `parent` (before `before`) and reads it; read again when the controller changes. Returns the cleanup. */
export function mountExamBlock(parent: HTMLElement, pageId: string, port: ExamPort, before: Node | null = null): () => void {
  const block = createExamBlock(pageId, port);
  parent.insertBefore(block.el, before);
  void block.refresh();
  let seen = port.hub.current;
  const unsub = port.hub.subscribe(() => {
    if (port.hub.current === seen) { block.stateChanged(); return; }
    seen = port.hub.current;
    void block.refresh();
  });
  return () => { unsub(); block.destroy(); };
}
