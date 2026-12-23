import { localizedAttribute, localizedText, tr } from "../../i18n";
import { POINTS_CSS } from "./points-style";

const KEEP = "h1,h2,h3,h4,h5,h6,.ew-math,.math-block,mjx-container[display='true'],.ew-check,.evowiki-check,.evowiki-points-controls,.evowiki-topline-host,.evowiki-heading-host,.evowiki-trk-host,.callout-title";
/** Figures and embeds fold away in 要点 like prose. */
const FIGURES = "figure,img,iframe,.internal-embed,.evowiki-embed,.evoui";
const DEFINITIONS = ".callout[data-callout='definition'],.callout[data-callout='theorem'],.callout[data-callout='lemma'],.callout[data-callout='proposition'],.callout[data-callout='corollary'],.callout[data-callout='axiom']";
const CLASSES = ["evowiki-points-hide", "evowiki-points-partial", "evowiki-points-keep", "evowiki-points-more", "evowiki-points-open",
  "evowiki-points-fig", "evowiki-points-lead", "evowiki-points-trail", "evowiki-points-folded"];
const KEPT = ".evowiki-key, .evowiki-points-keep";

/** Whether hidden prose comes before the first kept part of `e`, and after the last one. */
function hiddenSides(e: Element): { lead: boolean; trail: boolean } {
  const walker = e.ownerDocument.createTreeWalker(e, NodeFilter.SHOW_TEXT);
  let seenKept = false, lead = false, trail = false;
  while (walker.nextNode()) {
    const text = walker.currentNode as Text;
    if (!text.data.trim()) continue;
    const kept = text.parentElement?.closest(KEPT);
    if (kept && e.contains(kept)) { seenKept = true; trail = false; }
    else if (seenKept) trail = true;
    else lead = true;
  }
  return { lead, trail };
}

/** Classify once after anchoring. The toggle only flips a class and aria-pressed. */
export function preparePoints(root: HTMLElement): void {
  const visit = (e: Element): boolean => {
    e.classList.remove(...CLASSES);
    // An unmarked inline formula belongs to its prose; its MathJax SVG is not a standalone figure.
    if (e.matches(".math-inline,mjx-container:not([display='true'])")) { e.classList.add("evowiki-points-hide"); return false; }
    if (e.matches(`${KEEP},${DEFINITIONS},.evowiki-key`)) { e.classList.add("evowiki-points-keep"); return true; }
    if (e.matches(FIGURES)) { e.classList.add("evowiki-points-hide", "evowiki-points-fig"); return false; }
    const children = [...e.children];
    const kept = children.map(visit).some(Boolean);
    if (!kept) { e.classList.add("evowiki-points-hide"); return false; }
    if (e.matches("p,li,blockquote,pre,.callout-content")) {
      e.classList.add("evowiki-points-partial");
      const { lead, trail } = hiddenSides(e);
      if (lead || trail) e.classList.add("evowiki-points-more");
      if (lead) e.classList.add("evowiki-points-lead");
      if (trail) e.classList.add("evowiki-points-trail");
    }
    return true;
  };
  root.classList.remove(...CLASSES);
  const kept = [...root.children].map(visit).some(Boolean);
  // A block with nothing kept shows as one 「⋯」; consecutive ones merge (styles.css).
  if (!kept && root.children.length) root.classList.add("evowiki-points-folded");
}

function clearPoints(root: HTMLElement): void {
  root.classList.remove(...CLASSES);
  for (const e of root.querySelectorAll(CLASSES.map((c) => `.${c}`).join(","))) e.classList.remove(...CLASSES);
}

export interface PointsView {
  controls: HTMLElement;
  /** `keyed` false: the block's sections have no key sentences (yet), so 要点 shows it in full. */
  add(block: HTMLElement, keyed?: boolean): () => void;
  /** The buttons report 全文 while a lecture stands over the page. */
  setLecture(active: boolean): void;
  /** Switches between 全文 (false) and 要点 (true) when 要点 is available. */
  setPoints(on: boolean): void;
  /** 全文 / 要点 only while some section has key sentences; without them the page shows in full. */
  setAvailable(available: boolean): void;
  destroy(): void;
}

/** On the preview's stable root (the element the controls sit in): styles.css keys 要点 on it, so blocks Obsidian redraws need no bookkeeping. */
const POINTS_ON = "evowiki-points-on";

/** One display state per preview, no controller action and no note/vault dependency. */
export function createPointsView(doc: Document, root?: HTMLElement): PointsView {
  const blocks = new Set<HTMLElement>();
  const controls = doc.createElement("div");
  controls.className = "evowiki-points-controls";
  controls.setAttribute("role", "group");
  localizedAttribute(controls, "aria-label", () => tr("points.group"));
  const style = doc.createElement("style");
  style.textContent = POINTS_CSS;
  controls.append(style);
  let points = false, lecture = false, host: HTMLElement | null = null;
  const sync = (): void => {
    const next = root ?? controls.parentElement;
    if (host && host !== next) host.classList.remove(POINTS_ON);
    host = next;
    host?.classList.toggle(POINTS_ON, points);
    buttons.forEach((button, n) => button.setAttribute("aria-pressed", String((n === 1) === (points && !lecture))));
  };
  const show = (on: boolean): void => { points = on; sync(); };
  const buttons = (["points.full", "points.points"] as const).map((key, index) => {
    const b = doc.createElement("button");
    b.type = "button";
    localizedText(b, () => tr(key));
    b.className = "evowiki-points-mode";
    b.setAttribute("aria-pressed", String(index === 0));
    b.onclick = () => show(index === 1);
    return b;
  });
  controls.append(...buttons);
  return {
    controls,
    add(block, keyed = true) {
      if (!keyed) return () => undefined;
      preparePoints(block);
      blocks.add(block);
      sync();
      const toggleMore = (event: MouseEvent): void => {
        if (!points || event.defaultPrevented || !(event.targetNode?.instanceOf(Element))) return;
        if (event.targetNode.closest("a, button, input, textarea, select")) return;
        if (block.classList.contains("evowiki-points-folded")) {
          // 「⋯」 opens the whole run of folded blocks it stands for.
          for (let b: Element | null = block; b?.classList.contains("evowiki-points-folded"); b = b.nextElementSibling) b.classList.toggle("evowiki-points-open");
          return;
        }
        const p = event.targetNode.closest<HTMLElement>(".evowiki-points-more");
        if (p && block.contains(p)) p.classList.toggle("evowiki-points-open");
      };
      block.addEventListener("click", toggleMore);
      return () => { block.removeEventListener("click", toggleMore); blocks.delete(block); clearPoints(block); };
    },
    setLecture(active) { lecture = active; sync(); },
    setPoints(on) { if (!on || !buttons[1]!.hidden) show(on); },
    setAvailable(available) {
      for (const b of buttons) b.hidden = !available;
      if (!available && points) show(false);
    },
    destroy() { for (const block of blocks) clearPoints(block); blocks.clear(); host?.classList.remove(POINTS_ON); host = null; controls.remove(); },
  };
}
