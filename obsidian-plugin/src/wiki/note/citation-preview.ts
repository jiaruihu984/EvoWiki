/** Citation cards: hover/focus/tap interaction, shared by wiki notes and chat answers.
 * Interaction ideas reviewed in HarryLuoo/unfold (MIT); implementation uses EvoWiki's floatAt.
 */
import { MarkdownRenderChild, type MarkdownPostProcessorContext } from "obsidian";
import { floatAt } from "../../ui/floating";
import type { WikiConfig, WikiHttp } from "../api";
import type { PageOut, SectionOut } from "../schema";
import { NameBook } from "../names";
import { toWikiNoteInput } from "../note-input";
import { citationLinkText, normalizeBody, parseWikiFile, renderWikiBody, wikiBodyLayout, WIKI_START } from "./format";

export type OriginalState = "opened" | "gone" | "failed";
export interface PreviewPassage {
  title: string; quote: string; deleted?: boolean;
  /** The printed page, e.g. 「p.2」, shown at the right of the title. */
  page?: string;
  open?: () => void | Promise<OriginalState>;
  image?: () => Promise<Blob>;
}
export class PreviewError extends Error {
  constructor(readonly deleted: boolean) { super(deleted ? "资料已删除" : "无法读取原件"); }
}

/** Lucide file-text, stroked in the card's muted colour (styles.css). */
function fileIcon(doc: Document): SVGElement {
  const ns = "http://www.w3.org/2000/svg";
  const svg = doc.createElementNS(ns, "svg");
  svg.setAttribute("viewBox", "0 0 24 24"); svg.setAttribute("aria-hidden", "true");
  for (const d of ["M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8z", "M14 2v6h6"]) {
    const path = doc.createElementNS(ns, "path"); path.setAttribute("d", d); svg.append(path);
  }
  return svg;
}

let active: { close: () => void; anchor: HTMLElement } | null = null;
let serial = 0;
const originalClicks = new WeakSet<Event>();
/** Preserve the chat renderer's delegated source-opening handler. */
export function dispatchCitationOpen(anchor: HTMLElement): void {
  const event = new MouseEvent("click", { bubbles: true });
  originalClicks.add(event); anchor.dispatchEvent(event);
}
export function closeCitationPreview(): void { active?.close(); }

/** A single document-owned card; listeners and object URLs live only as long as the card. */
export function bindCitationPreview(anchor: HTMLElement, passages: PreviewPassage[]): () => void {
  if (anchor.closest("pre, code")) return () => {};
  const doc = anchor.ownerDocument;
  const win = doc.defaultView!;
  let showTimer: number | undefined, hideTimer: number | undefined;
  let card: HTMLElement | null = null;
  let stopFloat: (() => void) | null = null;
  let disconnected: MutationObserver | null = null;
  const urls: string[] = [];
  const oldTab = anchor.getAttribute("tabindex");
  const oldRole = anchor.getAttribute("role");
  const oldAriaLabel = anchor.getAttribute("aria-label");
  anchor.tabIndex = 0;
  if (anchor.tagName !== "A") anchor.setAttribute("role", "button");
  anchor.removeAttribute("aria-label");
  anchor.setAttribute("aria-haspopup", "dialog");
  anchor.setAttribute("aria-expanded", "false");
  const cancelTimers = (): void => { win.clearTimeout(showTimer); win.clearTimeout(hideTimer); };
  const close = (): void => {
    cancelTimers();
    if (!card) return;
    if (card.contains(doc.activeElement)) anchor.focus({ preventScroll: true });
    stopFloat?.(); stopFloat = null;
    disconnected?.disconnect(); disconnected = null;
    card.remove(); card = null;
    for (const url of urls.splice(0)) URL.revokeObjectURL(url);
    anchor.setAttribute("aria-expanded", "false"); anchor.removeAttribute("aria-controls");
    doc.removeEventListener("keydown", escape, true);
    doc.removeEventListener("pointerdown", outside, true);
    if (active?.anchor === anchor) active = null;
  };
  const escape = (event: KeyboardEvent): void => {
    if (event.key === "Escape") { event.preventDefault(); event.stopPropagation(); close(); }
  };
  const outside = (event: Event): void => {
    const target = event.target as Node;
    if (!anchor.contains(target) && !card?.contains(target)) close();
  };
  const keep = (): void => { win.clearTimeout(hideTimer); };
  const hideSoon = (): void => {
    win.clearTimeout(showTimer);
    hideTimer = win.setTimeout(() => {
      if (!card?.contains(doc.activeElement) && doc.activeElement !== anchor) close();
    }, 220);
  };
  const show = (): void => {
    cancelTimers();
    if (card) return;
    closeCitationPreview();
    const box = doc.createElement("div");
    box.className = "evowiki-citation-preview"; box.id = `ew-citation-${++serial}`;
    box.setAttribute("role", "dialog"); box.setAttribute("aria-label", "引用原文");
    card = box;
    active = { anchor, close };
    anchor.setAttribute("aria-expanded", "true"); anchor.setAttribute("aria-controls", box.id);
    for (const passage of passages) {
      const part = doc.createElement("section");
      const head = doc.createElement("div"); head.className = "evowiki-citation-head";
      const title = doc.createElement("strong"); title.textContent = passage.title;
      head.append(fileIcon(doc), title);
      if (passage.page) { const at = doc.createElement("span"); at.className = "evowiki-citation-page"; at.textContent = passage.page; head.append(at); }
      const quote = doc.createElement("blockquote"); quote.textContent = passage.quote;
      const status = doc.createElement("div"); status.className = "evowiki-citation-state";
      status.setAttribute("role", "status");
      part.append(head, quote, status); box.append(part);
      if (passage.deleted) { status.textContent = "资料已删除"; continue; }
      if (passage.open) {
        const actions = doc.createElement("div"); actions.className = "evowiki-citation-actions";
        const open = doc.createElement("button"); open.type = "button"; open.textContent = "打开原件";
        open.addEventListener("click", () => {
          open.disabled = true;
          void Promise.resolve().then(async () => await passage.open!()).then((result) => {
            if (result === "gone") { status.textContent = "资料已删除"; open.remove(); }
            else if (result === "failed") status.textContent = "无法读取原件";
            else close();
          }).catch(() => { status.textContent = "无法读取原件"; }).finally(() => { open.disabled = false; });
        });
        actions.append(open); part.append(actions);
      }
      if (passage.image) {
        status.textContent = "正在读取原件…";
        void Promise.resolve().then(passage.image).then((blob) => {
          if (card !== box) return;
          const url = URL.createObjectURL(blob); urls.push(url);
          const img = doc.createElement("img"); img.alt = passage.title + " 原文片段";
          // The crop of the original replaces the extracted text; the text stays if the crop cannot be shown.
          img.addEventListener("load", () => { if (card === box) { status.textContent = ""; quote.hidden = true; } });
          img.addEventListener("error", () => { img.remove(); status.textContent = "无法读取原件"; });
          img.src = url; part.insertBefore(img, status);
        }).catch((error: unknown) => {
          if (card === box) {
            status.textContent = error instanceof PreviewError ? error.message : "无法读取原件";
            if (error instanceof PreviewError && error.deleted) part.querySelector("button")?.remove();
          }
        });
      }
    }
    doc.body.append(box);
    disconnected = new MutationObserver(() => { if (!anchor.isConnected) close(); });
    disconnected.observe(doc.body, { childList: true, subtree: true });
    box.addEventListener("mouseenter", keep); box.addEventListener("mouseleave", hideSoon);
    box.addEventListener("focusin", keep); box.addEventListener("focusout", hideSoon);
    stopFloat = floatAt(anchor, box, { placement: "bottom-start", gap: 8 });
    doc.addEventListener("keydown", escape, true); doc.addEventListener("pointerdown", outside, true);
  };
  const hover = (): void => { cancelTimers(); showTimer = win.setTimeout(show, 160); };
  // Suppress Obsidian's native internal-link hover preview so it does not cover this card.
  const suppressNativeHover = (event: Event): void => { event.stopPropagation(); };
  const click = (event: Event): void => { if (originalClicks.has(event)) return; event.preventDefault(); event.stopImmediatePropagation(); show(); };
  const key = (event: KeyboardEvent): void => {
    if (event.key === "Enter" || event.key === " ") { event.preventDefault(); show(); card?.querySelector("button")?.focus(); }
    else if (event.key === "Tab" && !event.shiftKey && card?.querySelector("button")) {
      event.preventDefault(); card.querySelector("button")?.focus();
    }
  };
  anchor.addEventListener("mouseover", suppressNativeHover);
  anchor.addEventListener("mouseenter", hover); anchor.addEventListener("mouseleave", hideSoon);
  anchor.addEventListener("focus", show); anchor.addEventListener("blur", hideSoon);
  anchor.addEventListener("click", click, true); anchor.addEventListener("keydown", key);
  return () => {
    close(); cancelTimers();
    anchor.removeEventListener("mouseover", suppressNativeHover);
    anchor.removeEventListener("mouseenter", hover); anchor.removeEventListener("mouseleave", hideSoon);
    anchor.removeEventListener("focus", show); anchor.removeEventListener("blur", hideSoon);
    anchor.removeEventListener("click", click, true); anchor.removeEventListener("keydown", key);
    if (oldTab === null) anchor.removeAttribute("tabindex"); else anchor.setAttribute("tabindex", oldTab);
    if (oldRole === null) anchor.removeAttribute("role"); else anchor.setAttribute("role", oldRole);
    if (oldAriaLabel !== null) anchor.setAttribute("aria-label", oldAriaLabel);
    anchor.removeAttribute("aria-haspopup"); anchor.removeAttribute("aria-expanded"); anchor.removeAttribute("aria-controls");
  };
}

export interface CitationAddress { pageId: string; sectionId: string; citationId: string; index: number }
export interface CitationPreviewPort {
  image(address: CitationAddress): Promise<Blob>;
  open(sourceId: string, page: number): Promise<OriginalState>;
}
/** Binary requests use the same authenticated transport as other wiki requests. */
export function citationImageLoader(http: WikiHttp, config: () => WikiConfig): CitationPreviewPort["image"] {
  return async ({ pageId, sectionId, citationId, index }) => {
    const cfg = config();
    const path = [pageId, sectionId, citationId].map(encodeURIComponent);
    const url = `${cfg.baseUrl.replace(/\/$/, "")}/wiki/pages/${path[0]}/sections/${path[1]}/citations/${path[2]}/passages/${index}/image`;
    const result = await http.request({ method: "GET", url, headers: { "X-EvoWiki-User": cfg.userId }, binary: true });
    if (result.status !== 200 || !result.bytes) throw new PreviewError(result.status === 410);
    return new Blob([result.bytes], { type: "image/png" });
  };
}

/** The section is already identified from note line ranges; never infer it from the source title. */
export function decorateWikiCitations(root: HTMLElement, pageId: string, section: SectionOut, port: CitationPreviewPort): () => void {
  const cleanups: (() => void)[] = [];
  for (const group of section.citations) {
    const label = group.mark.slice(1, -1).split("｜")[0]!;
    const passages: PreviewPassage[] = group.passages.map((p, index) => ({
      title: p.source_title, ...(p.printed_page ? { page: `p.${p.printed_page}` } : {}), quote: p.quote, deleted: p.deleted,
      ...(p.page !== null ? { open: () => port.open(p.source_id, p.page!) } : {}),
      ...(p.has_locator ? { image: () => port.image({ pageId, sectionId: section.id, citationId: group.id, index }) } : {}),
    }));
    for (const link of root.querySelectorAll<HTMLElement>("a")) {
      if ((link.textContent === label || link.textContent === citationLinkText(label)) && !link.closest("pre, code") && !link.dataset.ewPreview) {
        link.dataset.ewPreview = "true";
        cleanups.push(bindCitationPreview(link, passages), () => { delete link.dataset.ewPreview; });
      }
    }
    const walker = root.ownerDocument.createTreeWalker(root, NodeFilter.SHOW_TEXT);
    const nodes: Text[] = [];
    while (walker.nextNode()) {
      const text = walker.currentNode as Text;
      if (text.textContent?.includes(label) && !text.parentElement?.closest("pre, code, a, .evowiki-citation-anchor")) nodes.push(text);
    }
    for (const text of nodes) {
      const parts = text.data.replaceAll(group.mark, label).split(label);
      const replacement = root.ownerDocument.createDocumentFragment();
      parts.forEach((part, i) => {
        if (i) {
          const span = root.ownerDocument.createElement("span"); span.className = "evowiki-citation-anchor";
          span.textContent = label; replacement.append(span); cleanups.push(bindCitationPreview(span, passages), () => { span.replaceWith(...span.childNodes); });
        }
        replacement.append(root.ownerDocument.createTextNode(part));
      });
      text.replaceWith(replacement);
    }
  }
  return () => { for (const off of cleanups) off(); };
}

interface PreviewHub {
  owns(path: string | null): boolean;
  page(id: string): { page: PageOut } | null;
  subscribe(fn: () => void): () => void;
}
/** Reading view only. A stale/edited note cannot borrow evidence from a different version. */
export function citationPreviewPostProcessor(hub: PreviewHub, port: CitationPreviewPort) {
  return (root: HTMLElement, ctx: MarkdownPostProcessorContext): void => {
    if (!hub.owns(ctx.sourcePath) || root.closest(".cm-editor")) return;
    const info = ctx.getSectionInfo(root);
    if (!info) return;
    const parsed = parseWikiFile(info.text);
    if (parsed.kind !== "one" || parsed.version !== 2) return;
    const child = new MarkdownRenderChild(root);
    let off = (): void => {};
    let seen: PageOut | null = null;
    const update = (): void => {
      const page = hub.page(parsed.pageId)?.page ?? null;
      if (page === seen) return;
      seen = page;
      off(); off = () => {};
      if (!page) return;
      const input = { ...toWikiNoteInput(page, new NameBook()), diffText: null, collapsed: false };
      const labels = new Map<string, string>();
      for (const s of page.sections) for (const group of s.citations) {
        const label = group.mark.slice(1, -1).split("｜")[0]!;
        labels.set(label, label); labels.set(citationLinkText(label), label);
      }
      // Source deletion changes its link's presentation, while the section text version stays the same.
      const comparable = (text: string): string => {
        let value = text.replace(/\[\[[^\]\n|]+\|([^\]\n]+)\]\]/g,
          (link: string, label: string) => labels.get(label) ?? link);
        for (const [label, plain] of labels) value = value.replaceAll(label + "（已删除）", plain);
        return normalizeBody(value);
      };
      const sectionsBody = comparable(renderWikiBody(input));
      const body = comparable(parsed.body);
      if (!sectionsBody || !body.endsWith(sectionsBody)) return;
      // Page-level change summaries depend on concept names, not on section evidence.
      const prefix = body.slice(0, body.length - sectionsBody.length);
      const start = info.text.split(/\r?\n/).indexOf(WIKI_START) + 1 + (prefix.match(/\n/g)?.length ?? 0);
      const range = wikiBodyLayout(input).sections.find((s) => info.lineStart >= start + s.from && info.lineStart < start + s.to);
      const section = page.sections.find((s) => s.id === range?.id);
      if (section) off = decorateWikiCitations(root, page.page_id, section, port);
    };
    update();
    const unsubscribe = hub.subscribe(update);
    child.register(() => { off(); unsubscribe(); }); ctx.addChild(child);
  };
}
