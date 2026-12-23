// Adapted from HarryLuoo/unfold skills/unfold/assets/lecture.js (MIT): board/narration playback model.
import { labelNode, localizedAttribute, localizedText, tr } from "../../i18n";
import type { LectureBeat } from "../schema";
import { errorText } from "../format";
import { qTip } from "../q-tip";
import { anchorWords, clearAnchors } from "../reading/anchors";
import { LectureInk } from "./ink";
import { LECTURE_CSS } from "./style";

/** The teacher's talk (POST /wiki/pages/{id}/lecture) and how its Markdown is drawn. */
export interface Lecture {
  beats: LectureBeat[];
  heading: (sectionId: string) => string;
}
export type LectureRender = (md: string, into: HTMLElement) => Promise<void>;

const PENDING = "evowiki-lecture-pending";
const PAST = "evowiki-lecture-past";
const IN = "evowiki-lecture-in";
const QUIZ = ".ew-check,.evowiki-check,.block-language-evowiki-check";
/** The end of the lecture (ms): its text fades, the page behind stands still, the stage lifts, the 小测 card comes up. */
const FADE_OUT_MS = 280, SETTLED_MS = 250, LIFT_MS = 350, CARD_IN_MS = 800;
/** Longest wait for the page to stand still, and for a 小测 to be drawn at all. */
const SETTLE_LIMIT_MS = 2000, NO_QUIZ_MS = 600;
const editable = "input,textarea,select,[contenteditable='true']";
const interactive = `${editable},button,a,summary,.callout-title,.evoui`;

/** The blocks he works with (sandboxed frames), as Obsidian marks their fences. */
const PICTURE = ".block-language-evoui,.block-language-embedded-html";

/** What one step put on the board. */
interface Item { el: HTMLElement; at: number; section: string }

/**
 * The teacher's talk, one step a click: what goes on the board stays there, what is said stands under it until the next
 * step. It plays on a stage of its own over the reading pane, so the note's own view is never touched.
 */
export class LecturePlayer {
  private lecture: Lecture = { beats: [], heading: () => "" };
  private items: Item[] = [];
  private board: HTMLElement | null = null;
  private stage: HTMLElement | null = null;
  private pane: HTMLElement | null = null;
  /** The controls bar stands on the stage while it plays; the marker holds its place in the page. */
  private controls: { el: HTMLElement; marker: Comment } | null = null;
  private ink: LectureInk | null = null;
  private strip: HTMLElement | null = null;
  /** Whether the view still shows the lecture's note: a tab that switched to another one ends the lecture. */
  stillHere: () => boolean = () => true;
  private position = -1;
  private playing = false;
  /** The step being drawn: a later step makes an earlier one's late text stand back. */
  private run = 0;
  /** The last step was passed: the stage's content is fading out, then the lecture ends. */
  private closing: Animation[] = [];
  /** Lifts the empty stage still covering the page after the lecture, at once. */
  private liftCurtain: (() => void) | null = null;
  constructor(private readonly root: HTMLElement, private readonly draw: LectureRender,
    private readonly changed: () => void = () => undefined,
    private readonly isActive: () => boolean = () => !!root.closest(".workspace-leaf")?.classList.contains("mod-active")) {}

  get active(): boolean { return this.playing; }
  get index(): number { return this.position; }
  get total(): number { return this.lecture.beats.length; }

  start(lecture: Lecture): void {
    this.exit();
    this.liftCurtain?.();
    const page = this.root.closest<HTMLElement>(".markdown-preview-view");
    if (!page?.parentElement || !lecture.beats.length) return;
    this.lecture = lecture;
    const { stage, sheet } = this.mount(page, page.parentElement);
    this.playing = true;
    this.ink = new LectureInk(stage, sheet);
    this.root.ownerDocument.addEventListener("keydown", this.keydown);
    stage.addEventListener("click", this.click);
    this.changed();
    this.next();
  }

  private mount(page: HTMLElement, pane: HTMLElement): { stage: HTMLElement; sheet: HTMLElement } {
    const doc = this.root.ownerDocument;
    const stage = this.stage = doc.createElement("div"), sheet = doc.createElement("div"), board = this.board = doc.createElement("div");
    stage.className = `${page.className} evowiki-lecture-stage`;
    sheet.className = `${this.root.className.replace(/\bevowiki-points-on\b/g, "").trim()} evowiki-lecture-sheet`;
    board.className = "evowiki-lecture-board";
    const title = this.root.querySelector<HTMLElement>(":scope > .mod-header");
    if (title) sheet.append(title.cloneNode(true));
    const bar = this.root.querySelector<HTMLElement>(":scope > .evowiki-points-controls");
    if (bar) {
      const marker = doc.createComment("lecture-controls");
      bar.replaceWith(marker);
      this.controls = { el: bar, marker };
      sheet.append(bar);
    }
    sheet.append(board); stage.append(sheet); pane.append(stage);
    pane.classList.add("evowiki-lecture-pane");
    this.pane = pane;
    return { stage, sheet };
  }

  next(): void {
    if (!this.playing || this.closing.length) return;
    if (this.position + 1 >= this.total) { this.finish(); return; }
    this.position++; void this.show();
  }
  back(): void {
    if (!this.playing || this.closing.length || this.position <= 0) return;
    this.position--; void this.show();
  }

  /** 完成并去答题: what is on the stage fades out before the lecture ends and the page's 小测 comes up. */
  private finish(): void {
    const fading = [...this.stage?.children ?? []].flatMap((el) =>
      el.animate?.([{ opacity: 1 }, { opacity: 0 }], { duration: FADE_OUT_MS, easing: "ease-in", fill: "forwards" }) ?? []);
    if (!fading.length) { this.exit(true); return; }
    this.closing = fading;
    void Promise.allSettled(fading.map((a) => a.finished)).then(() => { if (this.closing === fading) this.exit(true); });
  }

  private readonly keydown = (event: KeyboardEvent): void => {
    if (!this.stillHere()) { this.exit(); return; }
    if (!this.isActive() || event.defaultPrevented || event.altKey || event.ctrlKey || event.metaKey) return;
    if (event.targetNode?.instanceOf(Element) && event.targetNode.closest(editable)) return;
    // Space on a focused button presses that button; it does not also advance the lecture.
    if (event.key === " " && event.targetNode?.instanceOf(Element) && event.targetNode.closest("button, a[href], summary, [role='button']")) return;
    if (event.key === " " || event.key === "ArrowRight") { event.preventDefault(); this.next(); }
    else if (event.key === "ArrowLeft") { event.preventDefault(); this.back(); }
    else if (event.key === "Escape") {
      // Escape closes whatever floats over the page first (a menu, a dialog, a preview); only then the lecture.
      if (this.root.ownerDocument.querySelector(".modal-container, .menu, .popover.hover-popover, .ew-modal, .ew-pop")) return;
      event.preventDefault(); this.exit();
    }
  };
  private readonly click = (event: MouseEvent): void => {
    if (!this.stillHere()) { this.exit(); return; }
    if (event.defaultPrevented || event.button !== 0 || event.altKey || event.ctrlKey || event.metaKey || event.shiftKey) return;
    if (event.targetNode?.instanceOf(Element) && event.targetNode.closest(interactive)) return;
    if (this.root.ownerDocument.getSelection()?.toString()) return;
    this.next();
  };

  /** What this step writes on the board (a section's first step also its heading), null when it only speaks. */
  private async write(at: number, beat: LectureBeat, board: HTMLElement): Promise<void> {
    if (this.items.some((i) => i.at === at)) return;
    const opens = !this.items.some((i) => i.section === beat.section);
    if (!opens && !beat.board) return;
    const el = this.root.ownerDocument.createElement("div");
    el.className = "evowiki-lecture-item evowiki-lecture-writing";
    if (opens) { const h = el.ownerDocument.createElement("h2"); h.textContent = this.lecture.heading(beat.section); el.append(h); }
    this.items.push({ el, at, section: beat.section });
    board.append(el);
    if (beat.board) {
      const text = el.ownerDocument.createElement("div");
      el.append(text);
      await this.draw(beat.board, text);
    }
  }

  private async show(): Promise<void> {
    const run = ++this.run, at = this.position, beat = this.lecture.beats[at]!, board = this.board!;
    this.changed();
    const strip = this.root.ownerDocument.createElement("div"), quote = this.root.ownerDocument.createElement("div");
    strip.className = "evowiki-lecture-narration evowiki-lecture-fade";
    strip.setAttribute("aria-live", "polite");
    await Promise.all([this.write(at, beat, board), this.draw(beat.say, strip), beat.point ? this.draw(beat.point, quote) : null]);
    if (run !== this.run || !this.playing) return;
    clearAnchors(board);
    for (const item of this.items) {
      item.el.classList.remove("evowiki-lecture-writing");
      item.el.classList.toggle(PENDING, item.at > at);
      item.el.classList.toggle(PAST, item.section !== beat.section);
      item.el.classList.toggle(IN, item.at === at);
    }
    const shown = this.items.filter((i) => i.at <= at), last = shown[shown.length - 1]!.el;
    this.strip?.remove(); this.strip = strip;
    // What to do with a picture is said above it: it loads late and fills the view, and below it nobody would see it.
    const picture = last === shown.find((i) => i.at === at)?.el ? last.querySelector(PICTURE) : null;
    if (picture) picture.before(strip); else last.after(strip);
    const written = shown.filter((i) => i.at === at).map((i) => i.el);
    this.ink?.set(beat.point ? this.pointed(shown, quote) : [], written);
    this.bringIntoView([...written, strip], picture !== null);
  }

  /** The pointed words where they were last written; nothing when they are not on the board. */
  private pointed(shown: readonly Item[], quote: HTMLElement): HTMLElement[] {
    for (const { el } of [...shown].reverse()) {
      const found = anchorWords(el, quote);
      if (found.length) return found;
    }
    return [];
  }

  /**
   * What is being read sits a little above the middle of the view (its top near 38% down, the line the eye rests on),
   * clear of the sticky controls. It only moves when the passage has drifted out of the comfortable band, and smoothly.
   */
  private bringIntoView(els: HTMLElement[], tall: boolean): void {
    const scroller = this.stage;
    if (!scroller) return;
    const view = scroller.getBoundingClientRect();
    const top = Math.min(...els.map((e) => e.getBoundingClientRect().top)), bottom = Math.max(...els.map((e) => e.getBoundingClientRect().bottom));
    const ceiling = view.top + 96, floor = view.top + view.height * 0.75;
    if (!tall && bottom <= floor && top >= ceiling) return;
    const rest = tall ? ceiling : Math.max(ceiling, view.top + view.height * 0.38);
    const by = top - rest;
    if (Math.abs(by) < 1) return;
    if (typeof scroller.scrollTo === "function") scroller.scrollTo({ top: scroller.scrollTop + by, behavior: "smooth" });
    else scroller.scrollTop += by;
  }

  exit(completed = false): void {
    if (!this.playing) return;
    this.playing = false; this.position = -1; this.closing = []; this.run++;
    this.ink?.destroy(); this.ink = null;
    this.strip = null; this.board = null; this.items = [];
    this.root.ownerDocument.removeEventListener("keydown", this.keydown);
    const { controls, stage, pane } = this;
    this.controls = null; this.stage = null; this.pane = null;
    stage?.removeEventListener("click", this.click);
    if (controls?.marker.isConnected) controls.marker.replaceWith(controls.el);
    if (stage && pane) {
      if (completed) this.toQuiz(stage, pane);
      else { stage.remove(); pane.classList.remove("evowiki-lecture-pane"); }
    }
    this.changed();
  }

  private quiz(): HTMLElement | null {
    const all = [...this.root.querySelectorAll<HTMLElement>(QUIZ)];
    return all.find((el) => el.getBoundingClientRect().height > 0) ?? all[0] ?? null;
  }

  /**
   * Behind the empty stage the page scrolls to its 小测 and settles: Obsidian mounts the blocks there, frames go back, the
   * 全文 / 要点 bar returns, and each of them moves the page. Only when the card has stood still for SETTLED_MS is the
   * stage lifted, and the card comes up slowly.
   */
  private toQuiz(stage: HTMLElement, pane: HTMLElement): void {
    const scroller = this.root.closest<HTMLElement>(".markdown-preview-view");
    const win = this.root.ownerDocument.defaultView!;
    let timer = 0, stood = "", since = Date.now();
    const began = since;
    const lift = (): void => {
      win.clearTimeout(timer);
      stage.remove();
      if (this.liftCurtain !== lift) return;
      this.liftCurtain = null;
      pane.classList.remove("evowiki-lecture-pane");
    };
    this.liftCurtain?.();
    this.liftCurtain = lift;
    const settle = (): void => {
      if (!stage.isConnected || !this.stillHere() || !scroller) { lift(); return; }
      const now = Date.now(), found = this.quiz();
      const card = found && found.getBoundingClientRect().height > 0 ? found : null;
      const box = card?.getBoundingClientRect();
      const at = box ? `${Math.round(box.top)} ${Math.round(box.height)}` : "";
      if (at !== stood || !card) {
        stood = at;
        since = now;
        // Not mounted yet: a long note's end is drawn once the view is scrolled there.
        if (card) card.scrollIntoView?.({ behavior: "instant", block: "center" }); else scroller.scrollTop = scroller.scrollHeight;
        scroller.dispatchEvent(new Event("scroll"));
      }
      if (now - since < SETTLED_MS && now - began < (card ? SETTLE_LIMIT_MS : NO_QUIZ_MS)) { timer = win.setTimeout(settle, 30); return; }
      if (!stage.animate) { lift(); return; }
      stage.classList.add("evowiki-lecture-lifting");
      card?.animate([{ opacity: 0, transform: "translateY(18px)" }, { opacity: 1, transform: "none" }],
        { duration: CARD_IN_MS, delay: LIFT_MS / 2, easing: "cubic-bezier(.2,.7,.3,1)", fill: "backwards" });
      void stage.animate([{ opacity: 1 }, { opacity: 0 }], { duration: LIFT_MS, easing: "ease-out", fill: "forwards" }).finished.then(lift, lift);
    };
    settle();
  }
}

interface LectureViewOptions {
  /** The page's talk: the one it has, or written now (a model call). */
  prepare: () => Promise<Lecture>;
  draw: LectureRender;
  /** The lecture started or ended: the page's 要点 buttons report 全文 while it plays. */
  onActive?: (active: boolean) => void;
  /** Whether the view still shows the lecture's note (LecturePlayer.stillHere). */
  stillHere?: () => boolean;
}

export function createLectureView(root: HTMLElement, opts: LectureViewOptions) {
  const doc = root.ownerDocument;
  let preparing = false, epoch = 0;
  const controls = doc.createElement("div"); controls.className = "evowiki-lecture-controls";
  controls.setAttribute("role", "group"); localizedAttribute(controls, "aria-label", () => tr("lecture.start"));
  const style = doc.createElement("style"); style.textContent = LECTURE_CSS; controls.append(style);
  const button = (text: () => string, fn: () => void): HTMLButtonElement => {
    const b = doc.createElement("button"); b.type = "button"; localizedText(b, text); b.onclick = fn; controls.append(b); return b;
  };
  const startLabel = () => preparing ? tr("lecture.preparing") : tr("lecture.start");
  const start = button(startLabel, () => { void begin(); });
  const back = button(() => tr("lecture.back"), () => player.back());
  const next = button(() => tr("lecture.next"), () => player.next());
  next.classList.add("evowiki-lecture-primary");
  const exit = button(() => tr("lecture.exit"), () => player.exit());
  const step = doc.createElement("span");
  step.className = "evowiki-lecture-step";
  const failure = doc.createElement("span");
  failure.className = "ew evowiki-lecture-error";
  failure.setAttribute("role", "alert");
  failure.hidden = true;
  controls.append(step, failure);
  async function begin(): Promise<void> {
    if (preparing) return;
    failure.hidden = true; failure.replaceChildren();
    const run = ++epoch;
    preparing = true; refresh();
    try {
      const lecture = await opts.prepare();
      // Switched, closed, or another view chosen meanwhile: this run plays nothing.
      if (run !== epoch) return;
      preparing = false;
      player.start(lecture);
    } catch (error) {
      if (run !== epoch) return;
      preparing = false;
      const reason = (): string => {
        const key = (error as { i18nKey?: unknown } | null)?.i18nKey;
        return typeof key === "string" ? tr(key) : errorText(error);
      };
      failure.append(labelNode(() => tr("lecture.prepareFailed")), qTip(reason, () => tr("lecture.reason")));
      failure.hidden = false;
    }
    refresh();
  }
  let wasActive = false;
  /** Gives up a lecture that is still preparing (the reader switched view): it never starts by itself afterwards. */
  const cancel = (): void => {
    if (!preparing) return;
    epoch++; preparing = false; refresh();
  };
  const refresh = (): void => {
    if (wasActive !== player.active) { wasActive = player.active; opts.onActive?.(wasActive); }
    controls.classList.toggle("evowiki-lecture-active", player.active);
    start.hidden = player.active;
    start.disabled = preparing;
    start.classList.toggle("evowiki-lecture-busy", preparing);
    localizedText(start, startLabel);
    step.hidden = back.hidden = next.hidden = exit.hidden = !player.active;
    step.textContent = player.active ? `${player.index + 1} / ${player.total}` : "";
    back.disabled = player.index <= 0;
    localizedText(next, () => (player.active && player.index >= player.total - 1 ? tr("lecture.finishAndQuiz") : tr("lecture.next")));
  };
  const player = new LecturePlayer(root, opts.draw, refresh);
  if (opts.stillHere) player.stillHere = opts.stillHere;
  refresh();
  return { controls, player, cancel, destroy() { epoch++; player.exit(); controls.remove(); } };
}
