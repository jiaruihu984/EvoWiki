import { tr } from "../../i18n/index";
/**
 * 真题练习 (full demo app.js `examBlock` / `examItem`): what the block at the bottom of a wiki page shows, as plain data.
 * GET /wiki/pages/{id}/exam gives the questions, one card each. A `graded` one (an objective question whose key fits) is
 * drawn like the page's 小测: A–D + 不知道 (a multi question: pick, then 提交答案), graded by the server, then the right
 * option green, the picked one red, the explanation, and after a wrong answer the follow-ups. The others: 看答案 → the
 * answer and its explanation + 我答对了 / 没答对; a question without an answer has only 我已完成. A pressed choice stays
 * pressed and the buttons stay off; a question reported earlier today (`done`, the choice unknown here) shows one pressed
 * 「今日已完成」. While a report is out every button of that question is off; a failed report says only 未能记录，请重试 and the
 * buttons come back. Nothing to show (no question) → no block at all.
 * Also the 常考 tag of a path row (its words: GRAPH_COPY) and the 真题 line of a material card. The other words are here.
 */
import { ApiError } from "../../api/errors";
import { GRAPH_COPY } from "../graph/copy";
import { IDK, type ExamItemOut, type ExamSelfIn, type ExamSelfOut, type ExamSummaryOut, type PageExamOut } from "../schema";

export type ExamResult = ExamSelfIn["result"];
export interface ExamSubmitOpts { pageId?: string; itemVersion?: string | null }
export const EXAM_DUPLICATE_CODE = "exam_duplicate";

export const EXAM_COPY = {
  get title() { return tr("wiki.exam.exam-model.EXAM_COPY.title.1"); },
  /** The ? by the title: 来自《X》《Y》的往年题. */
  sourcesTip: (titles: readonly string[]) => tr("wiki.exam.exam-model.EXAM_COPY.sourcesTip.2", { v0: titles.map((t) => `《${t}》`).join("") }),
  get sourcesLabel() { return tr("wiki.exam.exam-model.EXAM_COPY.sourcesLabel.3"); },
  number: (n: string) => tr("wiki.exam.exam-model.EXAM_COPY.number.4", { v0: n }),
  get context() { return tr("wiki.exam.exam-model.EXAM_COPY.context.5"); },
  get show() { return tr("wiki.exam.exam-model.EXAM_COPY.show.6"); },
  answer: (a: string) => tr("wiki.exam.exam-model.EXAM_COPY.answer.7", { v0: a }),
  get right() { return tr("wiki.exam.exam-model.EXAM_COPY.right.8"); },
  get wrong() { return tr("wiki.exam.exam-model.EXAM_COPY.wrong.9"); },
  get done() { return tr("wiki.exam.exam-model.EXAM_COPY.done.10"); },
  /** A question reported earlier today (which choice is not known here). */
  get doneToday() { return tr("wiki.exam.exam-model.EXAM_COPY.doneToday.11"); },
  get failed() { return tr("wiki.exam.exam-model.EXAM_COPY.failed.12"); },
  // the material card's 真题 line
  get extracting() { return tr("wiki.exam.exam-model.EXAM_COPY.extracting.13"); },
  extracted: (items: number) => tr("wiki.exam.exam-model.EXAM_COPY.extracted.14", { v0: items }),
  unattached: (n: number) => tr("wiki.exam.exam-model.EXAM_COPY.unattached.15", { v0: n }),
  linkFailed: (n: number) => tr("exam.linkFailed", { v0: n }),
  unreadable: (n: number) => tr("wiki.exam.exam-model.EXAM_COPY.unreadable.16", { v0: n }),
  /** A failed extraction without the server's line. */
  get extractFailed() { return tr("wiki.exam.exam-model.EXAM_COPY.extractFailed.17"); },
  get lineTipLabel() { return tr("wiki.exam.exam-model.EXAM_COPY.lineTipLabel.18"); },
  /** A graded multi question's button once options are picked. */
  get submit() { return tr("wiki.exam.exam-model.EXAM_COPY.submit.19"); },
  /** A graded card's heading when the paper gives no number. */
  get question() { return tr("wiki.exam.exam-model.EXAM_COPY.question.20"); },
} as const;

/** One question's state in the block (kept per plugin session, so a redraw keeps it). */
export interface ExamItemUi {
  /** 看答案 was pressed. */ shown: boolean;
  /** The choice reported this session (null: none yet). */ pick: ExamResult | null;
  /** The report on its way (its buttons are off). */ sending: ExamResult | null;
  /** The last report failed (未能记录，请重试). */ failed: boolean;
  /** The last failed self-report choice, preserved so the user can retry. */ retryResult: ExamResult | null;
  /** A graded question's options picked (multi before 提交答案, or any failed graded choice). */ chosen: number[];
  /** The last failed graded choice, preserved so the user can retry. */ retryChoice: number[] | null;
  /** A graded answer on its way. */ answering: boolean;
}
export const freshItemUi = (): ExamItemUi => ({
  shown: false, pick: null, sending: null, failed: false, retryResult: null, chosen: [], retryChoice: null, answering: false,
});

interface ExamButton { result: ExamResult | null; label: string; pressed: boolean; disabled: boolean }
export interface ExamItemView {
  kind: "self";
  id: string;
  /** 第 7 题 ("" when the paper gives no number). */ heading: string;
  /** 《X》p.12 ("" without a source title). */ cite: string;
  /** The 大题 passage, shown folded. */ context: string | null;
  stem: string;
  /** A keyless choice question's options, 「A. …」. */ options: string[];
  /** 看答案 instead of the answer. */ reveal: boolean;
  answer: string | null; explanation: string | null;
  buttons: ExamButton[];
  error: string | null;
  canRetry: boolean;
}
/** A graded question, drawn like the page's 小测. */
export interface ExamCheckView {
  kind: "check";
  id: string;
  /** 第 7 题, or 真题 when the paper gives no number. */ heading: string;
  cite: string;
  context: string | null;
  stem: string;
  /** The choices without letters (the card draws A–D). */ options: string[];
  multi: boolean;
  /** Today's answer ([-1] = 不知道), null before. */ answered: number[] | null;
  correct: number[] | null;
  /** The options picked so far (a multi question before 提交答案, or a failed graded choice). */ chosen: number[];
  sending: boolean;
  explanation: string | null;
  /** What the follow-ups after a wrong answer name; null after a right one or without K evidence. */
  followup: { answerRef: string; sectionId: string; idk: boolean } | null;
  error: string | null;
  canRetry: boolean;
}
interface ExamView { tip: string | null; items: (ExamItemView | ExamCheckView)[] }

/** 《X》p.12: the printed page when known, else the PDF page; no page → just 《X》. */
function citeOf(it: ExamItemOut): string {
  if (it.source_title === "") return "";
  const page = it.printed_page ?? (it.page === null ? null : String(it.page));
  return page === null ? `《${it.source_title}》` : `《${it.source_title}》p.${page}`;
}

const LETTERS = "ABCDEFGH";

function itemView(it: ExamItemOut, ui: ExamItemUi): ExamItemView {
  const busy = ui.sending !== null;
  const reported = ui.pick !== null || it.done;
  const button = (result: ExamResult, label: string): ExamButton =>
    ({ result, label, pressed: ui.pick === result || (ui.failed && ui.retryResult === result), disabled: busy || reported });
  let buttons: ExamButton[];
  let reveal = false;
  let answer: string | null = null;
  let explanation: string | null = null;
  if (it.has_key && !(ui.shown || reported)) {
    reveal = true;
    buttons = [];
  } else {
    if (it.has_key) { answer = it.answer; explanation = it.explanation; }
    if (it.done && ui.pick === null) buttons = [{ result: null, label: EXAM_COPY.doneToday, pressed: true, disabled: true }];
    else buttons = it.has_key ? [button("right", EXAM_COPY.right), button("wrong", EXAM_COPY.wrong)] : [button("done", EXAM_COPY.done)];
  }
  const options = it.kind === "single" || it.kind === "multi" ? it.options.map((o, i) => `${LETTERS[i] ?? String(i + 1)}. ${o}`) : [];
  return {
    kind: "self", id: it.item_id, heading: it.number === null || it.number.trim() === "" ? "" : EXAM_COPY.number(it.number.trim()),
    cite: citeOf(it), context: it.context !== null && it.context.trim() !== "" ? it.context : null, stem: it.stem, options,
    reveal, answer, explanation: explanation !== null && explanation.trim() !== "" ? explanation : null, buttons,
    error: ui.failed && !busy ? EXAM_COPY.failed : null,
    canRetry: ui.failed && !busy && ui.retryResult !== null,
  };
}

const nonBlank = (s: string | null): string | null => (s !== null && s.trim() !== "" ? s : null);

function checkView(it: ExamItemOut, ui: ExamItemUi): ExamCheckView {
  const answered = it.answered ?? null;
  const wrong = answered !== null && JSON.stringify(answered) !== JSON.stringify(it.correct ?? null);
  const number = it.number === null || it.number.trim() === "" ? null : it.number.trim();
  return {
    kind: "check", id: it.item_id, heading: number === null ? EXAM_COPY.question : EXAM_COPY.number(number), cite: citeOf(it),
    context: nonBlank(it.context), stem: it.stem, options: it.options, multi: it.kind === "multi",
    answered, correct: it.correct ?? null, chosen: ui.chosen, sending: ui.answering,
    explanation: answered === null ? null : nonBlank(it.explanation),
    followup: wrong && it.answer_ref != null && it.section_id != null
      ? { answerRef: it.answer_ref, sectionId: it.section_id, idk: answered.length === 1 && answered[0] === IDK } : null,
    error: ui.failed && !ui.answering ? EXAM_COPY.failed : null,
    canRetry: ui.failed && !ui.answering && ui.retryChoice !== null && ui.retryChoice.length > 0,
  };
}

/** The block for one page; null when there is nothing to show (no answer yet, no question, the material deleted). */
export function examView(out: PageExamOut | null, ui: (itemId: string) => ExamItemUi): ExamView | null {
  if (out === null || out.items.length === 0) return null;
  const titles = [...new Set(out.sources.filter((t) => t.trim() !== ""))];
  return {
    tip: titles.length > 0 ? EXAM_COPY.sourcesTip(titles) : null,
    items: out.items.map((it) => (it.graded ? checkView(it, ui(it.item_id)) : itemView(it, ui(it.item_id)))),
  };
}

/**
 * How a self-report or graded answer ended: k / score / done → recorded; explicit duplicate status or a 409 with
 * `code === "exam_duplicate"` → already (the server kept an earlier report); generic 409 conflicts (e.g. wiki_conflict,
 * exam_item_changed) and all other errors → failed so the UI preserves the user's choice and offers retry.
 */
export function reportOutcome(r: { ok: true; status: ExamSelfOut["status"] } | { ok: false; error: unknown }): "recorded" | "already" | "failed" {
  if (r.ok) return r.status === "duplicate" ? "already" : "recorded";
  return r.error instanceof ApiError && r.error.status === 409 && r.error.code === EXAM_DUPLICATE_CODE ? "already" : "failed";
}

/** A path row's 常考 tag: its ? text, or null when the row is not 常考 (the server sends 0 below the threshold). */
export function examTagTip(exam: number | undefined): string | null {
  return exam !== undefined && exam > 0 ? GRAPH_COPY.examTip(exam) : null;
}

/** A material card's 真题 line: 正在提取题目 / 已提取 N 道题 · M 道未关联 · K 道无法识别 / the failure; null without an exam use. */
interface ExamLine { text: string; failed: boolean; tip: string[] }
export function examLine(e: ExamSummaryOut | null | undefined): ExamLine | null {
  if (e === null || e === undefined) return null;
  if (e.state === "extracting") return { text: EXAM_COPY.extracting, failed: false, tip: [] };
  if (e.state === "failed") return { text: e.detail !== null && e.detail.trim() !== "" ? e.detail : EXAM_COPY.extractFailed, failed: true, tip: [] };
  const parts: string[] = [EXAM_COPY.extracted(e.items)];
  if (e.unattached > 0) parts.push(EXAM_COPY.unattached(e.unattached));
  // questions whose link to the path could not be made yet: shown as a failure with 重试, never as a finished extraction
  if (e.pending > 0) parts.push(EXAM_COPY.linkFailed(e.pending));
  if (e.unreadable > 0) parts.push(EXAM_COPY.unreadable(e.unreadable));
  const tip = [...e.unattached_items, ...(e.detail !== null && e.detail.trim() !== "" ? [e.detail] : [])];
  return { text: parts.join(" · "), failed: e.pending > 0, tip };
}
