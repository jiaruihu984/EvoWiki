/**
 * The demo's notices (app.js `notice`, shell.html `.notices` / `.notice`), used instead of Obsidian's Notice for every
 * EvoWiki message from the new UI. One `div.ew.ew-layer` on document.body (created once, reused; re-attached if something
 * removed it) holds `div.ew-notices` (aria-live=polite). A notice stays 4200 ms, or 7000 ms when it carries an action.
 */
import { el } from "./ew";

export const NOTICE_MS = 4200;
export const NOTICE_ACTION_MS = 7000;

export interface EwNoticeAction { label: string; run: () => void }

interface Layer { layer: HTMLDivElement; notices: HTMLDivElement }
/** One notice layer per window: a popout window has its own Document, and a layer appended to another window's body is invisible. */
const layers = new WeakMap<Document, Layer>();

/** The `.ew-notices` container inside the shared `.ew.ew-layer` on the body of `doc` (default: the focused window's). */
export function noticeHost(doc: Document = activeDocument): HTMLDivElement {
  let held = layers.get(doc);
  if (held === undefined) {
    const layer = doc.createElement("div");
    layer.className = "ew ew-layer";
    const notices = el("div", "notices");
    notices.setAttribute("aria-live", "polite");
    layer.append(notices);
    held = { layer, notices };
    layers.set(doc, held);
  }
  if (!held.layer.isConnected) doc.body.append(held.layer);
  return held.notices;
}

/** app.js `notice(text, action)`: span + one `.ew-lk` button per action (one or a list); clicking an action runs it and removes the notice. */
export function ewNotice(text: string, action?: EwNoticeAction | readonly EwNoticeAction[]): HTMLDivElement {
  const n = el("div", "notice");
  n.append(el("span", "", text));
  const acts: readonly EwNoticeAction[] = action === undefined ? [] : Array.isArray(action) ? action : [action as EwNoticeAction];
  for (const x of acts) {
    const a = el("button", "lk", x.label);
    a.type = "button";
    a.onclick = () => { x.run(); n.remove(); };
    n.append(a);
  }
  const doc = activeDocument;
  noticeHost(doc).append(n);
  (doc.defaultView ?? window).setTimeout(() => n.remove(), acts.length ? NOTICE_ACTION_MS : NOTICE_MS);
  return n;
}
