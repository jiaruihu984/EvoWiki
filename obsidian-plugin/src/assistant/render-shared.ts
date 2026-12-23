/** AssistantRenderer's constants, icons and pure helpers (the renderer is render.ts, its parts render-*.ts). */
import { s } from "../ui/svg";
import { el } from "../ui/ew";
import { inlineEl } from "../ui/inline-md";
import { tr } from "../i18n";
import { cardPhase } from "./card-state";
import { GOAL_KIND } from "./goal-chat";
import { ASSISTANT_COPY as C, type AttTone } from "./copy";
import { GOAL_RUN_COPY } from "./goal-run";
import { fromLearn, type Quote, quoteIsQuestion, type Turn } from "./turn";
import { type Source } from "./types";
import { EXT_KIND } from "../wiki/sources/sources-copy";


/** The search box waits this long after the last keystroke before asking the server. */
export const SEARCH_DEBOUNCE_MS = 200;

/** The transcript follows new content while the reader is within this many px of its bottom. */
export const FOLLOW_PX = 32;
/** A streaming answer's Markdown is rendered again at most this often. */
export const STREAM_RENDER_MS = 120;
/** A streamed re-render waits at most this long for the renderer (an image never resolves off-screen). */
export const STREAM_WAIT_MS = 150;
/** A part of an answer still streaming: its element, the text so far and what was last rendered. */
export interface LiveAnswer { body: HTMLElement; text: string; rendered: string; at: number; busy: boolean; timer: number | undefined }
/** app.js grow(): the textarea grows with its text up to this height. */
export const GROW_MAX_PX = 160;
const HTTP_URL = /^https?:\/\//i;
export const codePoints = (s: string): number => [...s].length;

/** What the file picker offers: the kinds the backend reads (the same extensions as the sources page), plus any image. */
export const ACCEPT = [...Object.keys(EXT_KIND).map((e) => `.${e}`), "image/*"].join(",");

/** The demo's CLIP_ICON (asst.js). */
export const clipIcon = (): SVGElement => s("svg", { viewBox: "0 0 24 24", "aria-hidden": "true" },
  s("path", { d: "M20 11.5l-8 8a5 5 0 01-7-7l8.5-8.5a3.3 3.3 0 014.7 4.7L9.5 17.2a1.7 1.7 0 01-2.4-2.4L15 7" }));

/** asst.js CHEV_ICON (the picker's ▾) and TICK_ICON (the current model). */
export const chevIcon = (): SVGElement => s("svg", { viewBox: "0 0 24 24", "aria-hidden": "true" }, s("path", { d: "M7 10l5 5 5-5" }));

/** app.js HIST_ICON (a clock) and NEW_ICON (a plus). */
export const histIcon = (): SVGElement => s("svg", { viewBox: "0 0 24 24", "aria-hidden": "true" },
  s("circle", { cx: 12, cy: 12, r: 8.5 }), s("path", { d: "M12 7.5V12l3 2" }));
export const newIcon = (): SVGElement => s("svg", { viewBox: "0 0 24 24", "aria-hidden": "true" },
  s("path", { d: "M12 5v14M5 12h14" }));

/** asst.js TRASH_ICON (the dialog's title) and UP_ICON (a section's fold chevron). */
export const trashIcon = (): SVGElement => s("svg", { viewBox: "0 0 24 24", "aria-hidden": "true" },
  s("path", { d: "M4 7h16" }), s("path", { d: "M9 7V4.5h6V7" }), s("path", { d: "M6 7l1 13h10l1-13" }), s("path", { d: "M10 11v5.5M14 11v5.5" }));
export const upIcon = (): SVGElement => s("svg", { viewBox: "0 0 24 24", "aria-hidden": "true" }, s("path", { d: "M6 15l6-6 6 6" }));

/** app.js SEND_ICON (an up arrow), built as an SVG node (no markup is parsed). */
export const sendIcon = (): SVGElement => s("svg", { viewBox: "0 0 24 24", "aria-hidden": "true" },
  s("path", { d: "M12 19V5M5.5 11.5L12 5l6.5 6.5" }));

/** The send slot while the answer runs: Codex's composer stop, a rounded square in a 20 box (asst.js STOP_ICON). */
export const stopIcon = (): SVGElement => s("svg", { class: "ew-stopi", viewBox: "0 0 20 20", "aria-hidden": "true" },
  s("rect", { x: "4.5", y: "4.5", width: "11", height: "11", rx: "1.25" }));

export interface CachedTurn { key: string; els: HTMLElement[]; run?: { home: Element; box: HTMLElement }; streamKey?: string }

/** Whole seconds since `since` (Date.now() ms); never negative. */

/** The card's picture: a thumbnail for an image we hold, else the kind's tag (asst.js attThumb). */
/** How long the step lines of a long tool have been running, ticking while the line is on screen; nothing for a quick step. */
export function elapsedText(ms: number): string {
  const s = Math.floor(ms / 1000);
  if (s < 3) return "";
  return s < 60 ? tr("runtime.elapsedSeconds", { seconds: s }) : tr("runtime.elapsedMinutes", { minutes: Math.floor(s / 60), seconds: s % 60 });
}

export function elapsedSpan(since: number): HTMLElement {
  const span = el("span", "elapsed", elapsedText(Date.now() - since));
  const timer = window.setInterval(() => {
    if (span.isConnected) span.textContent = elapsedText(Date.now() - since);
    else window.clearInterval(timer);
  }, 1000);
  return span;
}

export function attThumb(kind: string, thumb: string | undefined, big: boolean): HTMLElement {
  const isImg = kind === "image";
  const t = el("span", `th${isImg ? " img" : ""}${big ? " big" : ""}`);
  if (isImg && thumb !== undefined) {
    const im = el("img"); im.src = thumb; im.alt = "";
    t.append(im);
  } else if (!isImg) t.textContent = kind.toUpperCase().slice(0, 4);
  return t;
}

/** Name, state line and the file's own facts (asst.js attText). */
export function attText(name: string, line: string, tone: AttTone, facts: string): HTMLElement {
  const b = el("div", "ab");
  b.append(el("div", "an", name), el("div", `as${tone ? " " + tone : ""}`, line));
  if (facts !== "") b.append(el("div", "ad", facts));
  return b;
}

/** The thin progress bar (no counts shown); an unknown total shows a short stub. */
export function progressBar(p: { done: number; total: number }): HTMLElement {
  const b = el("div", "rvbar");
  const i = el("i");
  i.style.width = `${p.total > 0 ? Math.min(100, Math.round((p.done / p.total) * 100)) : 8}%`;
  b.append(i);
  return b;
}

/** A finished answer with text and its message id gets the rating row. */
/**
 * A goal's blocks card of 学点新的's 开始: not drawn in the chat unless its draft failed. A draft still waiting in a turn read
 * back (a reload: `t.learn` is gone and 学点新的 follows no conversation any more) has only the chat to be seen in.
 */
export function inLearn(t: Turn, card: { kind: string; status: string }): boolean {
  if (!fromLearn(t) || card.kind !== GOAL_KIND) return false;
  const phase = cardPhase(card.status);
  return phase !== "failed" && (phase !== "wait" || t.learn !== undefined);
}

/** 👎 → 我说过不会 on a 细问 (QUESTION_CHIPS[1]). */
export const SAID_DONT = "我说过不会";
/** The option that says 不会 on a 细问: 不知道 on a quiz, else the last (a self-report runs from 会 to 不会). */
export function dontOption(options: readonly string[]): string {
  return options.find((option) => /^(?:不知道|I (?:do not|don't) know|Not sure)$/i.test(option)) ?? options[options.length - 1] ?? GOAL_RUN_COPY.idk;
}

export function rated(t: Turn): boolean {
  // a turn that ended on a question (ask_user) gets none: it is no answer yet (app.js `m.ask && !m.tail`)
  return t.status === "done" && !t.stopped && t.answer.trim() !== "" && t.answerId !== null && t.asks.length === 0;
}

/** A finished turn that ended on a question: rated on the question's own line (the same rating of its message). */
export function askRated(t: Turn): boolean {
  return t.status === "done" && t.answerId !== null && t.asks.length > 0;
}

/** In the document and not hidden (checkVisibility where the engine has it: display:none ancestors, hidden leaves). */
export function visible(e: HTMLElement): boolean {
  if (!e.isConnected || e.closest("[hidden]") !== null) return false;
  return typeof e.checkVisibility !== "function" || e.checkVisibility();
}

/** A wrong-answer question shows its own text, any other quote the selected words (cut; the whole on hover). */
export function quoteLabel(q: Quote): string {
  return quoteIsQuestion(q) ? q.text : C.quoteText(q.text, q.heading);
}
/** quoteLabel as an element: a question's own text is model-written, so its formulas are drawn; selected words stay as they are. */
export function quoteLabelEl(tag: "span" | "div", cls: string, q: Quote): HTMLElement {
  const e = quoteIsQuestion(q) ? inlineEl(tag, cls, q.text) : el(tag, cls, quoteLabel(q));
  e.title = q.text;
  return e;
}

/** A chip opens a wiki page (page_id) or an http(s) page; anything else (a segment, a javascript: url) is inert. */
export function openable(src: Source): boolean {
  return (src.page_id ?? "") !== "" || HTTP_URL.test(src.url ?? "");
}

export function materialLocation(src: Source): { id: string; page: number } | null {
  const { source_id: id, source_page: page } = src;
  return typeof id === "string" && id.length > 0 && typeof page === "number" &&
    Number.isSafeInteger(page) && page >= 1 ? { id, page } : null;
}

/** Tool evidence in arrival order, with an original page link only when the server supplies its location. */
export function turnSources(t: Turn): Source[] {
  const all = t.tools.filter((l) => l.status === "ok").flatMap((l) =>
    l.name === "read_source" || l.name === "search_source" ? l.sources.filter((s) => materialLocation(s) !== null) : l.refs);
  const seen = new Set<string>();
  return all.filter((src) => {
    const location = materialLocation(src);
    const key = location === null
      ? JSON.stringify([src.page_id ?? "", src.url ?? "", src.page_id || src.url ? "" : src.title])
      : JSON.stringify([location.id, location.page]);
    if (seen.has(key)) return false;
    seen.add(key);
    return true;
  });
}
