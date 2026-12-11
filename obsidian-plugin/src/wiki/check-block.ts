import { labelNode, tr } from "../i18n/index";
/**
 * The `evowiki-check` code block in a wiki note (note/format.ts writes it): the block names only the page and the
 * section; the question, the options and the answer come from the wiki controller and are drawn here,
 * never written to the file. Answering goes through the controller's answerCheck (POST checks/{sid}), exactly like
 * the sidebar. main.ts only registers the processor and feeds the hub the current controller.
 */
import { btn, el } from "../ui/ew";
import { inlineEl } from "../ui/inline-md";
import { ewNotice } from "../ui/ew-notice";
import { s as svg } from "../ui/svg";
import { WIKI_COPY } from "./copy";
import { type FollowupHost, renderCheckFollow } from "./followup";
import { errorText } from "./format";
import { isGoalCheck, isMasteredCheck } from "./goal-checks";
import { letter } from "./render-common";
import { type CheckOut, IDK } from "./schema";
import type { WikiState } from "./state";

type OpenCheckPage = (pageId: string) => void | Promise<void>;
type OpenPageView = Extract<WikiState["page"], { kind: "open" }>;

/** Where a check block points: the page and the section of its question. */
export interface CheckRef { pageId: string; sectionId: string }

/** What a check block reads and calls: WikiController satisfies it. */
export interface CheckSource extends Partial<FollowupHost> {
  readonly state: WikiState;
  subscribe(fn: () => void): () => void;
  answerCheck(sid: string, choice: number): unknown;
}

/** The 粗心答错 / 现已掌握 / 尚未掌握 row needs the three of the controller's follow-up methods. */
export function followupHostOf(x: Partial<FollowupHost>): FollowupHost | null {
  return x.followupView && x.followup && x.followupBlockedWhy ? x as FollowupHost : null;
}

/** `page: <id>` and `section: <id>` lines (blank lines and other keys ignored); null when either is missing. */
export function parseCheckBlock(source: string): CheckRef | null {
  let pageId: string | null = null, sectionId: string | null = null;
  for (const line of source.split(/\r\n?|\n/)) {
    const m = /^\s*(page|section)\s*:\s*(\S+)\s*$/.exec(line);
    if (!m) continue;
    if (m[1] === "page") pageId = m[2]!;
    else sectionId = m[2]!;
  }
  return pageId !== null && sectionId !== null ? { pageId, sectionId } : null;
}

/**
 * Holds the plugin's current wiki controller (null before the wiki is first used, or after it was disposed) and tells
 * every mounted block when the controller or its state changes. The section 「⋯」 menus (section-menu.ts) read the same
 * hub, so `T` may ask for more than a check block needs.
 */
export class CheckBlockHub<T extends CheckSource = CheckSource> {
  private source: T | null = null;
  private unsub: (() => void) | null = null;
  private readonly listeners = new Set<() => void>();
  /** A frame is pending after the last notification; changes until then are told once, at that frame. */
  private framePending = false;
  private dirty = false;
  /** Read views survive navigation and Markdown remounts; account/controller replacement clears them. */
  private readonly pages = new Map<string, OpenPageView>();
  /** Whether a note (its vault path; null when not known) is the current user's: another user's note gets no blocks (main.ts). */
  owns: (notePath: string | null) => boolean = () => true;

  get current(): T | null { return this.source; }

  set(source: T | null): void {
    if (source === this.source) return;
    this.unsub?.();
    this.unsub = null;
    this.pages.clear();
    this.source = source;
    if (source) this.unsub = source.subscribe(() => this.emit());
    this.record();
    this.notify();
  }

  subscribe(fn: () => void): () => void {
    this.listeners.add(fn);
    return () => { this.listeners.delete(fn); };
  }

  page(pageId: string): OpenPageView | null { return this.pages.get(pageId) ?? null; }

  private record(): void {
    const p = this.source?.state.page;
    if (p?.kind === "open") this.pages.set(p.page.page_id, p);
  }

  /**
   * A streamed section changes the state many times a frame (every section_delta), and every block and menu redraws on
   * each: while one streams, the first change is told at once and the rest of that frame once at the next. Any other
   * change (and the one that ends the stream) is told at once.
   */
  private emit(): void {
    this.record();
    const p = this.source?.state.page;
    const streaming = p?.kind === "open" && Object.keys(p.streaming).length > 0;
    if (streaming && this.framePending) { this.dirty = true; return; }
    this.notify();
    if (streaming) this.nextFrame();
  }

  private notify(): void {
    this.dirty = false;
    for (const fn of [...this.listeners]) fn();
  }

  private nextFrame(): void {
    if (this.framePending || typeof requestAnimationFrame !== "function") return;
    this.framePending = true;
    window.requestAnimationFrame(() => {
      this.framePending = false;
      if (!this.dirty) return;
      this.notify();
      this.nextFrame();
    });
  }
}

/** app.js ICON_Q (the question mark in a circle); `.ew-check .ew-h svg` gives it size and stroke. */
export const questionIcon = (): SVGElement => svg("svg", { viewBox: "0 0 24 24" },
  svg("circle", { cx: 12, cy: 12, r: 9 }), svg("path", { d: "M9.5 9.5a2.5 2.5 0 1 1 3.5 2.3c-.6.3-1 .9-1 1.6V14" }), svg("path", { d: "M12 17h.01" }));

/** app.js checkCard: `.ew-check` > `.ew-h`, `.ew-stem`, `.ew-opts` (A–D + dashed 不知道), the follow-ups. */
function card(ref: CheckRef, pageTitle: string, c: CheckOut, s: WikiState, error: string | null, answer: (choice: number) => void, fu: FollowupHost | null,
  misconception: string | null = null): HTMLElement {
  const answered = c.answered !== null;
  const disabled = answered || s.busy !== null;
  const box = el("div", "check");
  box.dataset.answered = String(answered);
  // the question its buttons answer: part of the card's markup, so a redraw sees a replaced question (mountCheckBlock)
  box.dataset.artifact = String(c.artifact_id);
  const head = el("div", "h");
  head.append(questionIcon(), labelNode(() => (WIKI_COPY.checkTitle)));
  box.append(head, inlineEl("div", "stem", c.stem));
  const opts = el("div", "opts");
  const option = (i: number, label: string, cls: string): HTMLButtonElement => {
    const b = inlineEl("button", cls, label);
    b.type = "button";
    b.disabled = disabled;
    // app.js: the right option is .right; the picked one (an option or 不知道), when it is not the right one, is .wrong.
    if (answered && i === c.correct_index) b.classList.add("ew-right");
    else if (answered && i === c.answered) {
      b.classList.add("ew-wrong");
      if (misconception) b.append(inlineEl("span", "misconception", misconception));
    }
    b.onclick = () => answer(i);
    return b;
  };
  c.options.forEach((o, i) => opts.append(option(i, `${letter(i)}. ${o}`, "o")));
  opts.append(option(IDK, WIKI_COPY.idk, "o idk"));
  box.append(opts);
  // User review: no verdict sentence; the options' colours say it. Wrong or 不知道: the follow-ups under the options
  // (after 不知道 there is no 粗心答错).
  if (fu !== null && answered) {
    const target = { kind: "check" as const, pageId: ref.pageId, pageTitle, sid: ref.sectionId, idk: c.answered === IDK, artifactId: c.artifact_id };
    box.append(renderCheckFollow(fu, target, false, c.correct === true ? "right" : c.answered === IDK ? "miss" : "wrong"));
  }
  if (error !== null && !answered) {
    const e = el("div", "muted", error);
    e.setAttribute("role", "alert");
    box.append(e);
  } else if (!answered && s.busy !== null) box.append(el("div", "muted", WIKI_COPY.reviewBlockedBusy));   // why the options are off
  return box;
}

/** A plain line in place of the card when the question is not at hand. */
const line = (text: string): HTMLElement => el("div", "muted", text);

type Section = OpenPageView["page"]["sections"][number];

/** A page's checks are one quiz in two runs (the page's own checks and the goal checks at the end block), shown one question at a time. */
const sameRun = (a: Section, b: { id: string; role: string }): boolean => a.role === "check" && isGoalCheck(a) === isGoalCheck(b);
const shownIn = (p: OpenPageView, sec: Section): boolean =>
  !isMasteredCheck(sec) && !sec.folded && !(p.page.collapsed && !sec.pinned);
/** The question each run shows (page id + run), kept across redraws; a question that leaves the run gives way to the first unanswered one. */
const current = new Map<string, string>();

/** A previously read note keeps its question while another page is active. Unread notes offer to load theirs. */
export function renderCheckBlock(source: string, from: CheckSource | null, open: OpenCheckPage = () => undefined, retained: OpenPageView | null = null,
  redraw: () => void = () => undefined): HTMLElement {
  const ref = parseCheckBlock(source);
  if (ref === null) return line(WIKI_COPY.checkUnreadable);
  const opener = (): HTMLElement => {
    const b = btn(() => (WIKI_COPY.checkOpen), "sm", () => { void Promise.resolve(open(ref.pageId)).catch((e: unknown) => ewNotice(errorText(e))); });
    b.dataset.action = "check-open";
    b.disabled = (from?.state.busy ?? null) !== null;
    return b;
  };
  if (from === null) return opener();
  const s = from.state;
  const p = s.page.kind === "open" && s.page.page.page_id === ref.pageId ? s.page : retained ?? s.page;
  if (p.kind === "loading" && p.pageId === ref.pageId) return line(WIKI_COPY.checkLoading);
  if (p.kind !== "open" || p.page.page_id !== ref.pageId) return opener();
  const sec = p.page.sections.find((x) => x.id === ref.sectionId);
  if (!sec || sec.check === null) return line(WIKI_COPY.checkGone);
  const hidden = (): HTMLElement => { const h = el("span"); h.hidden = true; return h; };
  if (!shownIn(p, sec)) return hidden();
  // The run's first shown block draws the whole run; the others draw nothing.
  const run = p.page.sections.filter((x) => x.check !== null && sameRun(x, sec) && shownIn(p, x));
  if (run[0]?.id !== ref.sectionId) return hidden();
  const runKey = `${ref.pageId}:${isGoalCheck(sec) ? "goal" : "page"}`;
  const firstOpen = run.find((x) => x.check!.answered === null) ?? run[0];
  const kept = run.findIndex((x) => x.id === current.get(runKey));
  const shown = kept < 0 ? run.indexOf(firstOpen) : kept;
  const q = run[shown]!;
  const box = questionCard(from, ref.pageId, p, q, open);
  if (run.length > 1) {
    const go = (i: number) => { current.set(runKey, run[i]!.id); redraw(); };
    const nav = (label: string, text: string, i: number): HTMLButtonElement => {
      const b = el("button", "qpg-step", text);
      b.type = "button";
      b.setAttribute("aria-label", label);
      b.disabled = i < 0 || i >= run.length;
      b.onclick = () => { go(i); };
      return b;
    };
    const pager = el("span", "qpg");
    pager.append(nav(tr("wiki.check.prev"), "‹", shown - 1), el("span", "qpg-n", `${shown + 1}/${run.length}`), nav(tr("wiki.check.next"), "›", shown + 1));
    box.querySelector(".ew-h")?.append(pager);
    if (q.check!.answered !== null && shown < run.length - 1) {
      const next = btn(() => tr("wiki.check.next"), "primary qpg-next", () => { go(shown + 1); });
      box.append(next);
    }
  }
  return box;
}

/** One question of the run, answered through the controller like the sidebar. */
function questionCard(from: CheckSource, pageId: string, p: OpenPageView, sec: Section, open: OpenCheckPage): HTMLElement {
  const s = from.state;
  const sid = sec.id;
  const note = p.sectionNotes[sid];
  const error = s.page.kind === "error" && s.page.pageId === pageId ? s.page.message
    : note && note.tone === "error" ? note.text : null;
  const artifact = sec.check!.artifact_id;
  const answer = async (choice: number): Promise<void> => {
    if (from.state.busy !== null) return;
    const now = from.state.page;
    if (now.kind !== "open" || now.page.page_id !== pageId) await open(pageId);
    const loaded = from.state.page;
    // Navigation may win while loading, or a rewrite may replace the question: never apply an old choice elsewhere.
    if (loaded.kind !== "open" || loaded.page.page_id !== pageId
      || loaded.page.sections.find((x) => x.id === sid)?.check?.artifact_id !== artifact) return;
    await from.answerCheck(sid, choice);
  };
  return card({ pageId, sectionId: sid }, p.page.title, sec.check!, s, error, (choice) => { void answer(choice).catch((e: unknown) => ewNotice(errorText(e))); }, followupHostOf(from),
    p.misconceptions?.[sid] ?? null);
}

/** Draws the block into `host` (inside a `div.ew.ew-inline`) and redraws it on every hub change; returns the cleanup. */
export function mountCheckBlock(host: HTMLElement, source: string, hub: CheckBlockHub, open: OpenCheckPage = () => undefined): () => void {
  const root = el("div");
  root.className = "ew ew-inline evowiki-check";
  host.replaceChildren(root);
  const ref = parseCheckBlock(source);
  let shown: string | null = null;
  const draw = () => {
    const content = renderCheckBlock(source, hub.current, open, ref === null ? null : hub.page(ref.pageId), () => { draw(); });
    // Every state change redraws (each streamed section of the page): an unchanged card stays, with its focus and hover.
    const key = content.hidden ? "" : content.outerHTML;
    if (key === shown) return;
    shown = key;
    host.hidden = content.hidden;
    root.replaceChildren(...(content.hidden ? [] : [content]));
  };
  draw();
  return hub.subscribe(draw);
}
