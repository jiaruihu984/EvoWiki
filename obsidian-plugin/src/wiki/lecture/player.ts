// Adapted from HarryLuoo/unfold skills/unfold/assets/lecture.js (MIT): board/narration playback model.
import { OfflineError } from "../../api/errors";
import { labelNode, localizedAttribute, localizedText, tr } from "../../i18n";
import type { LectureBeat } from "../schema";
import { isFolded } from "./geometry";
import { LectureInk, type InkMark } from "./ink";
import { errorText } from "../format";
import { qTip } from "../q-tip";
import { LECTURE_CSS } from "./style";

export interface LectureSection {
  id: string;
  /** The section's rendered blocks in reading order (one Obsidian block each). */
  roots: HTMLElement[];
  beats: LectureBeat[];
  targets: Map<string, HTMLElement[]>;
  /** Which of `targets` are key sentences: marked as their block appears. */
  keyIds?: string[];
  folded?: boolean;
  /** The section has a body but no keys or beats for it (an old or hand-edited section): 讲课 asks for them first. */
  needsKeys?: boolean;
}
/** What appears in one step: a whole block (a list item for lists), with the headings just before it. */
interface Unit { section: string; els: HTMLElement[]; roots: HTMLElement[] }
type Step =
  | { kind: "reveal"; unit: Unit; keys: HTMLElement[] }
  | { kind: "say"; unit: Unit; beat: LectureBeat; targets: HTMLElement[] };
const PENDING = "evowiki-lecture-pending";
const PAST = "evowiki-lecture-past";
const IN = "evowiki-lecture-in";
const HEADING = "h1,h2,h3,h4,h5,h6";
const editable = "input,textarea,select,[contenteditable='true']";
const interactive = `${editable},button,a,summary,.callout-title,.evoui,.ew-check,.evowiki-check`;

const isHeadingBlock = (root: HTMLElement): boolean =>
  root.matches(HEADING) || (root.children.length === 1 && root.firstElementChild!.matches(HEADING));
/** A list block's items; any other block is one piece. */
function pieces(root: HTMLElement): HTMLElement[] {
  const list = root.matches("ul,ol") ? root
    : root.children.length === 1 && root.firstElementChild!.matches("ul,ol") ? root.firstElementChild as HTMLElement : null;
  const items = list ? [...list.children].filter((c): c is HTMLElement => c.instanceOf(HTMLElement) && c.matches("li")) : [];
  return items.length > 1 ? items : [root];
}

/** Display-only state machine: no file, controller, mastery or persistence dependency. */
export class LecturePlayer {
  private steps: Step[] = [];
  private units: Unit[] = [];
  private readonly saved = new Map<HTMLElement, boolean>();
  private readonly pinned = new Set<HTMLElement>();
  /** Blocks after the lecture's last block (feedback, 下一块, 我的笔记): hidden until the last step. */
  private readonly trailing = new Set<HTMLElement>();
  /** All lecture blocks in reading order, and the ones shown so far (they must stay on the page). */
  private order: HTMLElement[] = [];
  private needed: HTMLElement[] = [];
  private pinObserver: MutationObserver | null = null;
  /** Images, cards and narration that finish rendering change the page's height: what is being read is brought back. */
  private sizeObserver: ResizeObserver | null = null;
  private reading: HTMLElement[] = [];
  private pinning = false;
  private ink: LectureInk | null = null;
  private narration: HTMLElement | null = null;
  /** Narration is Markdown (bold, inline $…$ math); the reading view passes Obsidian's renderer. */
  renderNarration: (md: string, into: HTMLElement) => void = (md, into) => { into.textContent = md; };
  private position = -1;
  private playing = false;
  constructor(private readonly root: HTMLElement, private readonly getSections: () => LectureSection[],
    private readonly changed: () => void = () => undefined,
    private readonly isActive: () => boolean = () => {
      const leaf = root.closest(".workspace-leaf");
      return leaf ? leaf.classList.contains("mod-active") : root.contains(root.ownerDocument.activeElement);
    }) {}

  get active(): boolean { return this.playing; }
  get index(): number { return this.position; }
  get total(): number { return this.steps.length; }

  /** Every block of the unfolded sections in reading order; each model narration right after the block holding its targets. */
  private build(sections: LectureSection[]): void {
    const seen = new Set<HTMLElement>();
    this.units = []; this.steps = [];
    for (const section of sections) {
      if (section.folded || section.roots.some(isFolded)) continue;
      const units: Unit[] = [];
      let headings: HTMLElement[] = [];
      for (const root of section.roots) {
        if (seen.has(root)) continue;
        seen.add(root);
        if (isHeadingBlock(root)) { headings.push(root); continue; }
        for (const piece of pieces(root)) {
          units.push({ section: section.id, els: [...headings, piece], roots: [...headings, root] });
          headings = [];
        }
      }
      if (headings.length) units.push({ section: section.id, els: headings, roots: headings });
      const unitOf = (target: HTMLElement): number => units.findIndex((u) => u.els.some((e) => e.contains(target)));
      const says: { at: number; beat: LectureBeat; targets: HTMLElement[] }[] = [];
      for (const beat of section.beats) {
        if (beat.kind !== "narration") continue;
        const targets = beat.target_ids.flatMap((id) => section.targets.get(id) ?? []);
        if (!beat.target_ids.length || beat.target_ids.some((id) => !section.targets.get(id)?.length) || targets.some((t) => unitOf(t) < 0)) {
          console.warn("EvoWiki: lecture target missing; beat dropped", beat.id); continue;
        }
        says.push({ at: Math.max(...targets.map(unitOf)), beat, targets });
      }
      const keys = (section.keyIds ?? []).flatMap((id) => section.targets.get(id) ?? []);
      units.forEach((unit, i) => {
        this.steps.push({ kind: "reveal", unit, keys: keys.filter((k) => unit.els.some((e) => e.contains(k))) });
        for (const say of says) if (say.at === i) this.steps.push({ kind: "say", unit, beat: say.beat, targets: say.targets });
      });
      this.units.push(...units);
    }
  }

  start(): void {
    this.exit();
    const sections = this.getSections();
    this.build(sections);
    if (!this.steps.length) return;
    this.playing = true;
    this.root.classList.add("evowiki-lecture-on");
    // 要点 hides the prose inside paragraphs; a lecture shows whole blocks.
    for (const section of sections) for (const block of section.roots) {
      if (this.saved.has(block)) continue;
      this.saved.set(block, block.classList.contains("evowiki-points"));
      block.classList.remove("evowiki-points");
    }
    const container = this.root.closest<HTMLElement>(".markdown-preview-view") ?? this.root;
    this.ink = new LectureInk(container, this.root);
    this.root.ownerDocument.addEventListener("keydown", this.keydown);
    this.root.addEventListener("click", this.click);
    const win = this.root.ownerDocument.defaultView;
    if (win && typeof win.MutationObserver === "function") {
      this.pinObserver = new win.MutationObserver(() => this.ensurePinned());
      this.pinObserver.observe(this.root, { childList: true });
    }
    if (win && typeof win.ResizeObserver === "function") {
      this.sizeObserver = new win.ResizeObserver(() => { if (this.playing) this.bringIntoView(this.reading); });
      this.sizeObserver.observe(this.root);
    }
    this.next();
  }

  /**
   * Obsidian's reading view keeps only the blocks it thinks are near the viewport, and hidden blocks throw its guess off:
   * every block shown so far is put back in reading order when it has taken one out.
   */
  private ensurePinned(): void {
    if (!this.playing || this.pinning || this.needed.every((b) => b.isConnected)) return;
    this.pinning = true;
    try {
      for (const block of this.needed) {
        if (block.isConnected) continue;
        const i = this.order.indexOf(block);
        const drawn = (b: HTMLElement): boolean => b.isConnected && b.parentElement === this.root;
        const after = this.order.slice(i + 1).find(drawn), before = this.order.slice(0, i).reverse().find(drawn);
        if (after) after.before(block); else if (before) before.after(block); else this.root.append(block);
        this.pinned.add(block);
      }
    } finally { this.pinning = false; }
  }

  next(): void {
    if (!this.playing) return;
    if (this.position + 1 >= this.steps.length) { this.exit(); return; }
    this.position++; this.render();
  }
  back(): void {
    if (!this.playing || this.position <= 0) return;
    this.position--; this.render();
  }

  private readonly keydown = (event: KeyboardEvent): void => {
    if (!this.isActive() || event.defaultPrevented || event.altKey || event.ctrlKey || event.metaKey) return;
    if (event.targetNode?.instanceOf(Element) && event.targetNode.closest(editable)) return;
    if (event.key === " " || event.key === "ArrowRight") { event.preventDefault(); this.next(); }
    else if (event.key === "ArrowLeft") { event.preventDefault(); this.back(); }
    else if (event.key === "Escape") { event.preventDefault(); this.exit(); }
  };
  private readonly click = (event: MouseEvent): void => {
    if (event.defaultPrevented || event.button !== 0 || event.altKey || event.ctrlKey || event.metaKey || event.shiftKey) return;
    if (event.targetNode?.instanceOf(Element) && event.targetNode.closest(interactive)) return;
    if (this.root.ownerDocument.getSelection()?.toString()) return;
    this.next();
  };

  private render(): void {
    this.narration?.remove(); this.narration = null;
    const played = this.steps.slice(0, this.position + 1);
    const current = this.steps[this.position]!;
    const revealed = new Set(played.filter((s) => s.kind === "reveal").map((s) => s.unit));
    const shownEls = new Set([...revealed].flatMap((u) => u.els));
    const shownRoots = new Set([...revealed].flatMap((u) => u.roots));
    for (const el of this.root.querySelectorAll(`.${IN}, .${PAST}`)) el.classList.remove(IN, PAST);
    for (const unit of this.units) {
      for (const el of unit.els) el.classList.toggle(PENDING, !shownEls.has(el));
      for (const r of unit.roots) if (!unit.els.includes(r)) r.classList.toggle(PENDING, !shownRoots.has(r));
      // What was read before fades back; the block being read stays bright.
      if (revealed.has(unit) && unit !== current.unit) for (const el of unit.els) el.classList.add(PAST);
    }
    if (current.kind === "reveal") for (const el of current.unit.els) el.classList.add(IN);
    this.order = [...new Set(this.units.flatMap((u) => u.roots))];
    this.pinning = true;
    try {
      for (const block of [...this.pinned]) if (!shownRoots.has(block)) { block.remove(); this.pinned.delete(block); }
    } finally { this.pinning = false; }
    this.needed = this.order.filter((b) => shownRoots.has(b));
    this.ensurePinned();
    this.pinning = true;
    try { this.hideTrailing(this.order, this.position < this.steps.length - 1); } finally { this.pinning = false; }
    if (current.kind === "say") {
      const strip = this.root.ownerDocument.createElement("div");
      strip.className = "evowiki-lecture-narration evowiki-lecture-fade";
      strip.setAttribute("aria-live", "polite");
      this.renderNarration(current.beat.narration, strip);
      const after = current.unit.els[current.unit.els.length - 1]!;
      if (!after.isConnected || isFolded(after)) this.root.append(strip);
      else if (after.matches("li")) after.append(strip);
      else after.after(strip);
      this.narration = strip;
    }
    const marks: InkMark[] = [];
    // Kept ink stays to the end of its section.
    played.forEach((s, i) => {
      if (s.kind === "say" && s.beat.ink !== "none" && (i === this.position || (s.beat.keep && s.unit.section === current.unit.section))) marks.push({ targets: s.targets, ink: s.beat.ink, keep: s.beat.keep });
    });
    if (current.kind === "reveal" && current.keys.length) marks.push({ targets: current.keys, ink: "line", keep: false });
    this.ink?.set(marks, current.kind === "reveal" ? current.keys.length > 0 : current.beat.ink !== "none");
    this.reading = current.kind === "say" && this.narration ? [current.unit.els[current.unit.els.length - 1]!, this.narration] : current.unit.els;
    this.bringIntoView(this.reading);
    this.changed();
  }

  /** What is being read sits in the upper part of the view, clear of the sticky controls, with room below it. */
  private bringIntoView(els: HTMLElement[]): void {
    const scroller = this.root.closest<HTMLElement>(".markdown-preview-view");
    const shown = els.filter((e) => e.isConnected);
    if (!scroller || !shown.length) { shown[shown.length - 1]?.scrollIntoView?.({ block: "nearest" }); return; }
    const view = scroller.getBoundingClientRect();
    const top = Math.min(...shown.map((e) => e.getBoundingClientRect().top)), bottom = Math.max(...shown.map((e) => e.getBoundingClientRect().bottom));
    const ceiling = view.top + 96, floor = view.top + view.height * 0.75;
    if (bottom > floor) scroller.scrollTop += Math.max(0, Math.min(bottom - floor, top - ceiling));
    else if (top < ceiling) scroller.scrollTop -= ceiling - top;
  }

  /** The page's blocks after the lecture's last block stay hidden until its last step. */
  private hideTrailing(order: HTMLElement[], hide: boolean): void {
    for (const el of this.trailing) el.classList.remove(PENDING);
    this.trailing.clear();
    if (!hide) return;
    const last = [...order].reverse().find((b) => b.isConnected && b.parentElement === this.root);
    for (let n = last?.nextElementSibling ?? null; n; n = n.nextElementSibling) {
      if (!(n.instanceOf(HTMLElement)) || order.includes(n) || n.matches(".evowiki-lecture-narration")) continue;
      n.classList.add(PENDING); this.trailing.add(n);
    }
  }

  exit(): void {
    this.playing = false; this.position = -1;
    this.pinObserver?.disconnect(); this.pinObserver = null;
    this.sizeObserver?.disconnect(); this.sizeObserver = null; this.reading = [];
    this.order = []; this.needed = [];
    this.root.classList.remove("evowiki-lecture-on");
    for (const el of this.root.querySelectorAll(`.${IN}, .${PAST}`)) el.classList.remove(IN, PAST);
    this.ink?.destroy(); this.ink = null;
    this.narration?.remove(); this.narration = null;
    for (const block of this.pinned) block.remove();
    const hadPinned = this.pinned.size > 0;
    this.pinned.clear();
    for (const el of this.trailing) el.classList.remove(PENDING);
    this.trailing.clear();
    for (const unit of this.units) for (const el of [...unit.els, ...unit.roots]) el.classList.remove(PENDING, PAST, IN);
    this.units = []; this.steps = [];
    for (const [block, wasPoints] of this.saved) block.classList.toggle("evowiki-points", wasPoints);
    this.saved.clear();
    if (hadPinned) this.root.ownerDocument.defaultView?.dispatchEvent(new Event("resize"));
    this.root.ownerDocument.removeEventListener("keydown", this.keydown);
    this.root.removeEventListener("click", this.click);
    this.changed();
  }
}

export interface LectureViewOptions {
  isActive?: () => boolean;
  /** Asks the server for keys and beats of a section that has none for its current body (POST …/keys). */
  prepare?: (sectionId: string) => Promise<void>;
  renderNarration?: (md: string, into: HTMLElement) => void;
}
/** How long 准备中 waits for the prepared sections to be anchored in the rendered note before it plays what it has. */
const ANCHOR_WAIT_MS = 3000;

export function createLectureView(root: HTMLElement, getSections: () => LectureSection[], opts: LectureViewOptions = {}) {
  const doc = root.ownerDocument;
  let preparing = false;
  let waiting: { ids: Set<string>; timer: number } | null = null;
  const controls = doc.createElement("div"); controls.className = "evowiki-lecture-controls";
  controls.setAttribute("role", "group"); localizedAttribute(controls, "aria-label", () => tr("lecture.start"));
  const style = doc.createElement("style"); style.textContent = LECTURE_CSS; controls.append(style);
  const button = (text: () => string, fn: () => void): HTMLButtonElement => {
    const b = doc.createElement("button"); b.type = "button"; localizedText(b, text); b.onclick = fn; controls.append(b); return b;
  };
  const startLabel = () => preparing || waiting ? tr("lecture.preparing") : tr("lecture.start");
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
  const win = doc.defaultView!;
  const play = (): void => {
    if (waiting) win.clearTimeout(waiting.timer);
    waiting = null;
    player.start();
    refresh();
  };
  /** Plays once every prepared section's keys and narration point at rendered targets (the note re-anchors after the write-back). */
  const anchored = (): void => {
    if (!waiting) return;
    const sections = getSections();
    const ready = [...waiting.ids].every((id) => {
      const s = sections.find((x) => x.id === id);
      return !s || (!s.needsKeys && [...(s.keyIds ?? []), ...s.beats.flatMap((b) => b.target_ids)].every((t) => s.targets.get(t)?.length));
    });
    if (ready) play();
  };
  async function begin(): Promise<void> {
    if (preparing || waiting) return;
    failure.hidden = true; failure.replaceChildren();
    const keyless = opts.prepare ? getSections().filter((s) => s.needsKeys && !s.folded) : [];
    if (!keyless.length) { play(); return; }
    preparing = true; refresh();
    const ready = new Set<string>();
    let error: unknown = null;
    // One section at a time; a section that fails still plays its blocks, without keys.
    for (const s of keyless) {
      try { await opts.prepare!(s.id); ready.add(s.id); } catch (e) {
        error ??= e;
        if (e instanceof OfflineError) break;
      }
    }
    preparing = false;
    if (error !== null) {
      failure.append(labelNode(() => tr("lecture.prepareFailed")), qTip(() => errorText(error), () => tr("lecture.reason")));
      failure.hidden = false;
    }
    if (!ready.size) { play(); return; }
    waiting = { ids: ready, timer: win.setTimeout(play, ANCHOR_WAIT_MS) };
    refresh();
    anchored();
  }
  const refresh = (): void => {
    const busy = preparing || waiting !== null;
    controls.classList.toggle("evowiki-lecture-active", player.active);
    start.hidden = player.active;
    start.disabled = busy;
    localizedText(start, startLabel);
    step.hidden = back.hidden = next.hidden = exit.hidden = !player.active;
    step.textContent = player.active ? `${player.index + 1} / ${player.total}` : "";
    back.disabled = player.index <= 0;
    next.disabled = player.index >= player.total - 1;
    controls.hidden = !getSections().some((s) => !s.folded && s.roots.length > 0);
  };
  const player = new LecturePlayer(root, getSections, refresh, opts.isActive);
  if (opts.renderNarration) player.renderNarration = opts.renderNarration;
  refresh();
  return { controls, player, refresh, anchored,
    destroy() { if (waiting) win.clearTimeout(waiting.timer); waiting = null; player.exit(); controls.remove(); } };
}
