/**
 * The one FrameHost core both sandboxed frames are built from: an HTML interactive (evoui/html-frame.ts) and an
 * EvoUI block (evoui/frame-host.ts). Each runs in two nested frames, both `sandbox="allow-scripts"` alone (an opaque origin:
 * no access to Obsidian, its storage or `app://`) under a CSP meta injected first:
 *
 *   main window > gate frame > content frame
 *
 * A frame may always navigate itself, and only its parent's CSP (`frame-src`) stops that request; the content cannot navigate
 * the gate, so the content sits one level down. Never add a `message` listener for these frames without checking
 * `event.source` against the frame's own window and the message's shape: an opaque-origin frame's `event.origin` is "null".
 */

/** allow-scripts only: never allow-same-origin (it would hand the content Obsidian's origin), nor any other token. */
export const SANDBOX = "allow-scripts";

/** An attribute value in double quotes. */
export const attr = (s: string): string => s.replace(/&/g, "&amp;").replace(/"/g, "&quot;");

/** The CSP meta that opens each nested document. */
export const cspMeta = (policy: string): string => `<meta http-equiv="Content-Security-Policy" content="${attr(policy)}">`;

/** The gate's own layout: the content frame fills it, nothing scrolls. */
export const GATE_STYLE = "<style>html,body{margin:0;height:100%;overflow:hidden;background:transparent}iframe{display:block;width:100%;height:100%;border:0}</style>";

/** The content frame inside a gate document (`allow=""` when the caller passes it: no feature policy at all). */
export const innerFrame = (srcdoc: string, allowNone: boolean): string =>
  `<iframe sandbox="${SANDBOX}"${allowNone ? ' allow=""' : ""} referrerpolicy="no-referrer" srcdoc="${attr(srcdoc)}"></iframe>`;

/** The outer (gate) iframe element, sandboxed and without a referrer. */
export function sandboxFrame(doc: Document, className: string, allowNone: boolean): HTMLIFrameElement {
  const f = doc.createElement("iframe");
  f.className = className;
  f.setAttribute("sandbox", SANDBOX);
  if (allowNone) f.setAttribute("allow", "");
  f.setAttribute("referrerpolicy", "no-referrer");
  return f;
}

/** The frame inside the gate; a missing index on a cross-origin window throws, so the length is read first. */
export const childOf = (f: HTMLIFrameElement): Window | null => {
  const w = f.contentWindow;
  return w !== null && w.length > 0 ? w.frames[0] ?? null : null;
};

/** Sets a frame's height in px (attribute too when asked: a lazy iframe reads it before layout). */
export function setFrameHeight(f: HTMLIFrameElement, px: number, attribute: boolean): void {
  if (attribute) f.setAttribute("height", String(px));
  f.style.height = `${String(px)}px`;
}

/**
 * Whether a reported height may be honoured: <= 0 means the page is hidden (a display:none view) and measures nothing;
 * honouring it would squeeze the frame, and keeping the last height spares a jump when it shows again.
 */
export const usableHeight = (n: unknown): n is number => typeof n === "number" && Number.isFinite(n) && n > 0;
