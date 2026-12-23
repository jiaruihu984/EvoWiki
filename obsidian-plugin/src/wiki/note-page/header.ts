import { tr, labelNode } from "../../i18n/index";
/**
 * The note page's header (app.js renderNote: `h1` with the page title, then `dl.meta` 目标 / 更新于 with the divider),
 * drawn by the plugin at the top of a wiki note in Reading view and Live Preview; Obsidian's inline title and
 * properties are hidden for these notes (styles.css). The values are the note's own frontmatter: evowiki_title
 * (fallback: the file's base name), 目标, 更新于. Nothing is written to the file.
 *
 * Where it goes: Reading view — Obsidian's `.mod-header` (the first block of `.markdown-preview-sizer`, holding the inline
 * title and the properties), else the top of the sizer; Live Preview — the editor's `.cm-sizer`, before
 * `.cm-contentContainer`. Obsidian rebuilds both now and then, so each view is watched (a MutationObserver on the sizer)
 * and the header is put back when it went missing; `ensureHeader` is idempotent (never two headers).
 *
 * The 用资料改这一页 bar (revise/overlay.ts `watchReviseBar`) lives in the same sizers, right after the header. The two
 * watchers must never chase each other: the header's place is computed with the bar's hosts skipped (it goes before
 * them), a correct header is never touched, and mutations that only move the bar's hosts are ignored here.
 */
import { btn, el, inFlight } from "../../ui/ew";
import { ASSISTANT_COPY } from "../../assistant/copy";
import { isModelFailure, writeFailureText } from "../format";
import { WIKI_COPY } from "../copy";
import { FM_KEYS, PAGE_CSS_CLASS, STATUS_WRITING } from "../note/format";

/**
 * `writing`: frontmatter `evowiki-status: writing`, so 「生成中」 shows at the top of the page even where the file tree has
 * no mark. The controller supplies the current run and its polled progress. A terminal state stored with
 * the note also gives an inactive tab its recovery controls.
 */
interface HeaderProgress { pass: number | null; section: number | null; of: number | null }
export interface HeaderInfo { pageId: string; title: string; goal: string; updated: string; writing?: boolean; run?: "writing" | "failed" | "stopped"; progress?: HeaderProgress; failure?: string | null }
/** What the line's buttons do (main.ts: the wiki controller's stop / restart). */
export interface HeaderHooks { stop(pageId: string): unknown; restart(pageId: string): void; switchModel?(): void }

export const HEADER_CLASS = "evowiki-note-header";
/** The host of the 用资料改这一页 bar (revise/overlay.ts), which sits right after the header. */
export const REVBAR_CLASS = "evowiki-revbar-host";
const isBar = (n: Node | null): n is HTMLElement => n?.instanceOf(HTMLElement) === true && n.classList.contains(REVBAR_CLASS);

/**
 * Whether a batch of mutations only placed our own hosts of these classes (no node of Obsidian's moved). A host that is
 * no longer in the document (Obsidian re-rendered and dropped it) does not count: that one must be put back.
 */
export function onlyHosts(records: readonly MutationRecord[], ...cls: string[]): boolean {
  return records.every((r) => [...r.addedNodes, ...r.removedNodes].every((n) => n.instanceOf(HTMLElement) && n.isConnected
    && cls.some((c) => n.classList.contains(c))));
}
const str = (v: unknown): string => (typeof v === "string" ? v.trim() : typeof v === "number" ? String(v) : "");

/** Whether the frontmatter's cssclasses (a list or a string) holds `evowiki-page`. */
function hasPageClass(fm: Record<string, unknown>): boolean {
  const c = fm.cssclasses ?? fm.cssclass;
  const items = Array.isArray(c) ? c : typeof c === "string" ? c.split(/[\s,]+/) : [];
  return items.some((x) => x === PAGE_CSS_CLASS);
}

/** The header of a wiki note (frontmatter evowiki_page_id + cssclasses evowiki-page), null for any other note. */
export function headerInfo(fm: unknown, basename: string): HeaderInfo | null {
  if (fm === null || typeof fm !== "object") return null;
  const f = fm as Record<string, unknown>;
  if (str(f[FM_KEYS.pageId]) === "" || !hasPageClass(f)) return null;
  const status = str(f[FM_KEYS.status]);
  return { pageId: str(f[FM_KEYS.pageId]), title: str(f[FM_KEYS.title]) || basename, goal: str(f[FM_KEYS.goal]), updated: str(f[FM_KEYS.updated]),
    ...(status === STATUS_WRITING ? { writing: true } : {}),
    ...(status === "failed" || status === "stopped" ? { run: status } : {}) };
}

/** What the header's shape follows; 更新于 and the write progress change in place (refresh), so the spinner keeps turning. */
const keyOf = (i: HeaderInfo): string => JSON.stringify([i.pageId, i.title, i.goal, i.updated !== "", i.writing, i.run, i.failure]);
/** A drawn header's info and the nodes refresh changes. */
interface Drawn { info: HeaderInfo; updated: HTMLElement | null; progress: Text | null }
const drawn = new WeakMap<HTMLElement, Drawn>();

/** The progress text, read from the header's current info (a language change redraws it too). */
function progressNode(d: Drawn): Text {
  d.progress = labelNode(() => progressLabel(d.info));
  return d.progress;
}

/** A header of the same shape: only 更新于 and the progress text change. */
function refresh(host: HTMLElement, info: HeaderInfo): void {
  const d = drawn.get(host);
  if (d === undefined) return;
  d.info = info;
  if (d.updated !== null && d.updated.textContent !== info.updated) d.updated.textContent = info.updated;
  const label = progressLabel(info);
  if (d.progress !== null && d.progress.data !== label) d.progress.data = label;
}

function progressLabel(i: HeaderInfo): string {
  const p = i.progress;
  const parts = [WIKI_COPY.sectionWritingShort];
  if (p?.pass != null) parts.push(tr("note.header.pass", { pass: p.pass }));
  if (p?.section != null && p.of != null && p.of > 0) parts.push(tr("note.header.sections", { section: p.section, of: p.of }));
  return parts.join(" · ");
}

/**
 * One line below the metadata for a live write or the last failure/stop, including after reload.
 */
function writeLine(i: HeaderInfo, hooks: HeaderHooks | null, d: Drawn): HTMLElement | null {
  const ws = el("div", "topline note-write-progress");
  ws.setAttribute("role", "status");
  ws.setAttribute("aria-live", "polite");
  if ((i.run === "writing" || (!i.run && i.writing === true)) && hooks !== null) {
    const b = btn(() => (WIKI_COPY.stop), "xs", inFlight(() => hooks.stop(i.pageId)));
    b.dataset.action = "stop";
    ws.append(el("i", "spin"), progressNode(d), b);
    return ws;
  }
  if (i.run === "stopped" || i.run === "failed") {
    ws.append(labelNode(() => i.run === "failed" ? writeFailureText(i.failure) : WIKI_COPY.stopped));
    if (hooks === null) return ws;
    const b = btn(() => (WIKI_COPY.restart), "xs", () => hooks.restart(i.pageId));
    b.dataset.action = "restart";
    ws.append(b);
    if (i.run === "failed" && isModelFailure(i.failure) && hooks.switchModel) {
      const model = btn(() => ASSISTANT_COPY.switchModel, "xs", () => hooks.switchModel?.());
      model.dataset.action = "model";
      ws.append(model);
    }
    return ws;
  }
  if (i.writing === true) { ws.append(el("i", "spin"), progressNode(d)); return ws; }
  return null;
}

/**
 * `div.ew.ew-inline.evowiki-note-header` > `h1` + `dl.ew-meta` (dt 目标 / dd, dt 更新于 / dd; a row without a value is
 * left out), exactly app.js's DOM inside the wrapper.
 */
export function buildHeader(i: HeaderInfo, hooks: HeaderHooks | null = null): HTMLElement {
  const host = el("div");
  host.className = `ew ew-inline ${HEADER_CLASS}`;
  host.dataset.key = keyOf(i);
  const m = el("dl", "meta");
  if (i.goal !== "") m.append(el("dt", "", () => tr("note.header.goal")), el("dd", "", i.goal));
  const updated = i.updated === "" ? null : el("dd", "", i.updated);
  if (updated !== null) m.append(el("dt", "", () => tr("note.header.updated")), updated);
  host.append(el("h1", "", i.title));
  host.append(m);
  const d: Drawn = { info: i, updated, progress: null };
  drawn.set(host, d);
  const line = writeLine(i, hooks, d);
  if (line !== null) host.append(line);
  return host;
}

/**
 * Puts the header for `info` into `parent` (before `before`, else at the end) unless the same one is already there;
 * replaces a stale one; removes it when `info` is null. Returns whether the DOM changed.
 */
export function ensureHeader(parent: HTMLElement, info: HeaderInfo | null, before: Node | null = null, hooks: HeaderHooks | null = null): boolean {
  const found = [...parent.children].filter((c) => c.classList.contains(HEADER_CLASS));
  if (info === null) { found.forEach((c) => c.remove()); return found.length > 0; }
  // At the end of .mod-header its place among Obsidian's (hidden) children does not matter; before a node it must be right there.
  // the 用资料改这一页 bar sits between the header and `before`: it does not count as being out of place
  let next = found[0]?.nextSibling ?? null;
  while (isBar(next)) next = next.nextSibling;
  const ok = found.length === 1 && (found[0] as HTMLElement).dataset.key === keyOf(info)
    && (before === null || next === before);
  if (ok) { refresh(found[0] as HTMLElement, info); return false; }
  found.forEach((c) => c.remove());
  // a new header goes above any bar right before `before`, so the bar never has to move for it
  let at = before !== null && before.parentNode === parent ? before : null;
  while (at !== null && isBar(at.previousSibling)) at = at.previousSibling;
  parent.insertBefore(buildHeader(info, hooks), at);
  return true;
}

/** Reading view: the header's parent (Obsidian's `.mod-header`, else the sizer) inside a preview container. */
export function readingSlot(preview: HTMLElement): { parent: HTMLElement; before: Node | null } | null {
  const sizer = preview.querySelector<HTMLElement>(".markdown-preview-sizer");
  if (sizer === null) return null;
  const mod = sizer.querySelector<HTMLElement>(":scope > .mod-header");
  if (mod !== null) return { parent: mod, before: null };
  const pusher = sizer.querySelector(":scope > .markdown-preview-pusher");
  let before = pusher !== null ? pusher.nextSibling : sizer.firstChild;
  // skip our own nodes (the header, the bar after it): `before` is the first of Obsidian's blocks, as ensureHeader checks it
  while (before?.instanceOf(HTMLElement) && (before.classList.contains(HEADER_CLASS) || isBar(before))) before = before.nextSibling;
  return { parent: sizer, before };
}

/** Live Preview: before `.cm-contentContainer` in the editor's `.cm-sizer`. */
export function editorSlot(source: HTMLElement): { parent: HTMLElement; before: Node | null } | null {
  const content = source.querySelector<HTMLElement>(".cm-sizer > .cm-contentContainer");
  return content === null || content.parentElement === null ? null : { parent: content.parentElement, before: content };
}

/** Puts / refreshes / removes the header in both of a Markdown view's modes. */
export function applyHeader(viewEl: HTMLElement, info: HeaderInfo | null, hooks: HeaderHooks | null = null): void {
  for (const preview of viewEl.querySelectorAll<HTMLElement>(".markdown-preview-view")) {
    const slot = readingSlot(preview);
    if (slot !== null) ensureHeader(slot.parent, info, slot.before, hooks);
  }
  for (const source of viewEl.querySelectorAll<HTMLElement>(".markdown-source-view")) {
    const slot = editorSlot(source);
    if (slot !== null) ensureHeader(slot.parent, info, slot.before, hooks);
  }
}

/**
 * Keeps one Markdown view's header current: applies it now, and again whenever Obsidian changes the children of the
 * reading sizer / its `.mod-header` or the editor sizer (re-render, scroll virtualisation). Returns the stop function.
 */
export function watchHeader(viewEl: HTMLElement, info: () => HeaderInfo | null, hooks: HeaderHooks | null = null): () => void {
  let busy = false;
  const run = (records?: readonly MutationRecord[]): void => {
    // the bar's own moves never put the header out of place (ensureHeader skips the bar's hosts)
    if (busy || (records !== undefined && onlyHosts(records, REVBAR_CLASS))) return;
    busy = true;
    try { applyHeader(viewEl, info(), hooks); } finally { busy = false; }
  };
  run();
  const win = viewEl.ownerDocument.defaultView;
  if (win === null || typeof win.MutationObserver !== "function") return () => undefined;
  const obs = new win.MutationObserver(run);
  const watch = (): void => {
    for (const s of viewEl.querySelectorAll(".markdown-preview-sizer")) obs.observe(s, { childList: true });
    for (const m of viewEl.querySelectorAll(".markdown-preview-sizer > .mod-header")) obs.observe(m, { childList: true });
    for (const s of viewEl.querySelectorAll(".cm-sizer")) obs.observe(s, { childList: true });
  };
  watch();
  // The sizers themselves are created lazily (the reading view on first switch): watch the view's subtree shallowly too.
  const top = new win.MutationObserver(() => { watch(); run(); });
  for (const c of viewEl.querySelectorAll(".markdown-reading-view, .markdown-source-view")) top.observe(c, { childList: true });
  return () => { obs.disconnect(); top.disconnect(); };
}
