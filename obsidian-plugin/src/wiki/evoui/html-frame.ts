/**
 * The FrameHost side of an HTML interactive (a library component, `assets/<id>.html`; block.ts's `html` form): the file
 * runs only through `srcdoc` in an iframe sandboxed with `allow-scripts` alone (an opaque origin: no access to Obsidian, its
 * storage or `app://`), with the backend's asset CSP injected as the document's first element, inside a gate frame
 * (gateSrcdoc), all built from the shared core in frame-sandbox.ts. An EvoUI block's frame is frame-host.ts; both are
 * mounted by evoui-block.ts.
 *
 * The file talks to the page with three messages of its own (deep/components/AUTHORING.md): the opt-in height handshake
 * (`{ evowikiFrameHeight }`), a graded component's report (`{ evowikiComponentItem }`) and, for a file marked
 * `data-evowiki-locale`, the UI language it is sent (`{ t: "locale" }`). The host theme goes in as `:root` variables.
 */
import { onLanguageChange, uiLanguage } from "../../i18n";
import type { BlockEvent } from "./block-event";
import { cspMeta, GATE_STYLE, innerFrame, sandboxFrame, setFrameHeight, usableHeight } from "../frame-sandbox";
import { cssRgb, parseRgb, readable, type Rgb } from "./contrast";

/**
 * A height the interactive reports itself (frameHeightOf) is clamped to this range; the block's 400 floor does not apply.
 * The ceiling is above the block's 1600 desktop maximum: the same component in a narrow pane wraps into a taller page
 * (pairing-builder: 1,780 px at 280 px), which 1600 cut off into a scroll inside the frame (test/e2e/test_components.py).
 */
const REPORTED_MIN_HEIGHT = 80;
const REPORTED_MAX_HEIGHT = 2400;

/** deep/render.py ASSET_CSP without its `sandbox allow-scripts` part (the iframe's sandbox attribute does that). */
export const EMBED_CSP = "default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; "
  + "img-src data: blob:; font-src data:; media-src data: blob:; connect-src 'none'; form-action 'none'; base-uri 'none'";

/**
 * The host theme variables handed to the interactive (their computed values; an opaque origin cannot read them). First
 * Obsidian's own names (kept for existing assets), then the approved demo's tokens as a wiki note (`.evowiki-page`)
 * defines them in the EXACT block of styles.css: surfaces / text / border, the monochrome accent, the data palette
 * (--viz-1 primary series and highlight, --viz-2 second series) and the mastery colours (--known right, --gap wrong,
 * --shaky caution). Outside a wiki note the demo tokens are not defined, read as "" and are left out, so an asset keeps
 * its own fallbacks.
 */
export const THEME_VARS = [
  "--background-primary", "--background-secondary", "--text-normal", "--text-muted", "--text-faint",
  "--interactive-accent", "--text-on-accent", "--background-modifier-border", "--font-text", "--font-monospace",
  "--bg-0", "--bg-1", "--bg-2", "--border", "--tx-1", "--tx-2", "--tx-3", "--accent", "--accent-tx",
  "--viz-1", "--viz-2", "--known", "--likely", "--shaky", "--gap", "--none", "--font-ui", "--font-mono",
] as const;

/** Only a value that cannot leave the `<style>` rule it is put in (no markup, braces, semicolons or escapes). */
// eslint-disable-next-line no-control-regex -- a CSS value with a control character is refused
const safeCssValue = (v: string): boolean => v.length > 0 && v.length <= 300 && !/[<>{};\\@\u0000-\u001f]/.test(v);

/** The library components' base tokens (deep/components/AUTHORING.md) and the host variable each is read from. */
const COMPONENT_TOKENS = [
  ["--evowiki-bg", "--background-primary"], ["--evowiki-bg-1", "--background-secondary"], ["--evowiki-bg-2", "--background-modifier-hover"],
  ["--evowiki-line", "--background-modifier-border"], ["--evowiki-tx", "--text-normal"], ["--evowiki-tx-2", "--text-muted"],
  ["--evowiki-tx-3", "--text-faint"], ["--evowiki-accent", "--interactive-accent"],
] as const;

/** The text tokens a component reads as body text (tick labels, legends): each kept at WCAG AA on the note's surfaces. */
const TEXT_TOKENS = new Set(["--evowiki-tx", "--evowiki-tx-2", "--evowiki-tx-3"]);

/**
 * `:root { --var: <computed value>; …; color-scheme: dark|light }` — values that are not safe are left out. With `rgb` (a
 * resolver of CSS colours, hostTheme's), the components' text tokens and accent are moved until they reach AA (contrast.ts):
 * text against the note's background and secondary background, the accent against those and its own text colour.
 */
export function themeStyle(read: (name: string) => string, dark: boolean, rgb?: (value: string) => Rgb | null): string {
  const decls: string[] = [];
  for (const name of THEME_VARS) {
    const v = read(name).trim();
    if (safeCssValue(v)) decls.push(`${name}: ${v};`);
  }
  const color = (name: string): Rgb | null => { const v = read(name).trim(); return rgb && safeCssValue(v) ? rgb(v) : null; };
  const bgRgb = color("--background-primary"), bg1Rgb = color("--background-secondary") ?? bgRgb, txRgb = color("--text-normal");
  const surfaces = bgRgb && bg1Rgb ? [bgRgb, bg1Rgb] : null;
  const accentTx: Rgb = dark ? [0x17, 0x14, 0x1f] : [255, 255, 255];
  /** A text token at AA: toward the note's normal text (or black / white). */
  const readableText = (c: Rgb): string => cssRgb(readable(c, surfaces!, txRgb ?? (dark ? [255, 255, 255] : [0, 0, 0])));
  // the library components' base tokens: without them they follow the OS, not the note
  for (const [token, from] of COMPONENT_TOKENS) {
    const v = read(from).trim();
    if (!safeCssValue(v)) continue;
    const c = TEXT_TOKENS.has(token) && surfaces ? color(from) : null;
    decls.push(`${token}: ${c ? readableText(c) : v};`);
  }
  let accent = read("--interactive-accent").trim();
  const bg = read("--background-primary").trim();
  const accentRgb = color("--interactive-accent");
  if (accentRgb && surfaces) {
    // filled chips carry --evowiki-accent-tx on the accent; lines and labels sit on the note: both at AA
    accent = cssRgb(readable(accentRgb, [...surfaces, accentTx], dark ? [255, 255, 255] : [0, 0, 0]));
    const i = decls.findIndex((d) => d.startsWith("--evowiki-accent:"));
    if (i >= 0) decls[i] = `--evowiki-accent: ${accent};`;
  }
  if (safeCssValue(accent) && safeCssValue(bg)) decls.push(`--evowiki-accent-soft: color-mix(in srgb, ${accent} 18%, ${bg});`);
  // Status colours follow Obsidian's theme, not the OS (a light system with a dark Obsidian gave a 2.59:1 error red):
  // the same hand-picked pairs the components fall back to per scheme (deep/components/AUTHORING.md), still at AA on
  // this note's surfaces (#a66a00 is 4.15:1 on Obsidian's #f6f6f6 secondary background).
  const status = (hex: string): string => { const c = surfaces ? rgb!(hex) : null; return c ? readableText(c) : hex; };
  decls.push(...(dark ? [`--evowiki-good: ${status("#5cc98a")};`, `--evowiki-warn: ${status("#e0a43a")};`, `--evowiki-bad: ${status("#f0786b")};`, "--evowiki-accent-tx: #17141f;"]
    : [`--evowiki-good: ${status("#22804d")};`, `--evowiki-warn: ${status("#a66a00")};`, `--evowiki-bad: ${status("#c23b2e")};`, "--evowiki-accent-tx: #ffffff;"]));
  decls.push(`--evowiki-scheme: ${dark ? "dark" : "light"};`, `color-scheme: ${dark ? "dark" : "light"};`);
  return `<style>:root { ${decls.join(" ")} }</style>`;
}

/** The theme a block reads: computed variables, whether the dark theme is on and (optionally) a CSS colour resolver. */
export interface HostTheme { read(name: string): string; dark: boolean; rgb?: (value: string) => Rgb | null }

/**
 * Read at the note's `.evowiki-page` element (where the EXACT block defines the demo's tokens, --viz-1 and the mastery
 * colours included; Obsidian's own variables are inherited there too). A block not (yet) in the DOM, or in a note that is
 * not a wiki note, reads the body: Obsidian's names only, and the asset keeps its own fallbacks.
 */
export function hostTheme(at: HTMLElement): HostTheme {
  const doc = at.ownerDocument;
  const page = at.isConnected ? at.closest<HTMLElement>(".evowiki-page") : null;
  const win = doc.defaultView ?? window;
  const cs = win.getComputedStyle(page ?? doc.body);
  /** Any CSS colour (a hex, hsl(), a color-mix()) as the browser computes it, read off a probe span for a moment. */
  const rgb = (value: string): Rgb | null => {
    const probe = doc.createElement("span");
    probe.style.color = value;
    if (probe.style.color === "") return null;
    (page ?? doc.body).append(probe);
    const c = parseRgb(win.getComputedStyle(probe).color);
    probe.remove();
    return c;
  };
  return { read: (name) => cs.getPropertyValue(name), dark: doc.body.classList.contains("theme-dark"), rgb };
}

/**
 * The iframe's srcdoc: the CSP meta first, then the theme style, then the file. Prepending (instead of searching the
 * file for `<head>`) makes the parser open an implied `<head>` holding the meta and the style before any of the file
 * is parsed; the file's own doctype / `<html>` / `<head>` tags that follow are ignored parse errors, and an iframe
 * srcdoc document is never put into quirks mode for a missing doctype.
 */
export function buildSrcdoc(html: string, theme: string): string {
  return `${cspMeta(EMBED_CSP)}${theme}${html}`;
}

/**
 * A frame may always navigate itself, and only its parent's CSP (`default-src 'none'` covers `frame-src`) stops the request;
 * the file cannot navigate the gate. So the file sits one level down. The gate's script hands the file's messages up (a file
 * says `parent.postMessage`, deep/components.py) and reports a second load of the file, which only a blocked navigation
 * makes: the gate itself reloading (a frame Obsidian moved in the DOM) starts the count over.
 */
const GATE_SCRIPT = "var f=document.querySelector('iframe'),n=0,locale=null;"
  + "f.addEventListener('load',function(){if(++n>1){f.remove();parent.postMessage({evowikiFrameNavigated:true},'*')}else if(locale)f.contentWindow.postMessage(locale,'*')});"
  + "addEventListener('message',function(e){if(e.source===f.contentWindow)parent.postMessage(e.data,'*');else if(e.source===parent&&e.data&&e.data.t==='locale'&&(e.data.locale==='zh'||e.data.locale==='en')){locale={t:'locale',locale:e.data.locale};f.contentWindow.postMessage(locale,'*')}})";
function gateSrcdoc(fileDoc: string): string {
  return `${cspMeta(EMBED_CSP)}${GATE_STYLE}${innerFrame(fileDoc, false)}<script>${GATE_SCRIPT}</script>`;
}

const plainObject = (v: unknown): v is Record<string, unknown> =>
  typeof v === "object" && v !== null && Object.prototype.toString.call(v) === "[object Object]";

/**
 * The height an interactive asks for: a message whose data is exactly `{ evowikiFrameHeight: <finite number> }` (a plain
 * object with that one key), clamped to REPORTED_MIN_HEIGHT–REPORTED_MAX_HEIGHT and rounded up; null for anything else.
 * The sender is checked by the caller (event.source), never here.
 */
export function frameHeightOf(data: unknown): number | null {
  if (!plainObject(data)) return null;
  const keys = Object.keys(data);
  if (keys.length !== 1 || keys[0] !== "evowikiFrameHeight") return null;
  const n = data.evowikiFrameHeight;
  // <= 0: the page is hidden (display:none view); honouring it would squeeze a 819px frame to 80px
  if (!usableHeight(n)) return null;
  return Math.ceil(Math.min(REPORTED_MAX_HEIGHT, Math.max(REPORTED_MIN_HEIGHT, n)));
}

/** A graded library component's report: its config's item id, and where the reader put it (null: the answer was shown first). */
interface ComponentItem { item: string; target: string | null }

const COMPONENT_ID_MAX = 64;
const componentId = (v: unknown): v is string => typeof v === "string" && v.length > 0 && v.length <= COMPONENT_ID_MAX;

/**
 * A message whose data is exactly `{ evowikiComponentItem: { item, target } }` (deep/components/AUTHORING.md rule 11), else
 * null. Evidence goes no further than this shape: the server grades it against the asset's stored config and records one
 * result per item. The sender is checked by the caller (event.source), never here.
 */
export function componentItemOf(data: unknown): ComponentItem | null {
  if (!plainObject(data)) return null;
  const keys = Object.keys(data);
  if (keys.length !== 1 || keys[0] !== "evowikiComponentItem") return null;
  const v = data.evowikiComponentItem;
  if (!plainObject(v) || Object.keys(v).length !== 2) return null;
  const { item, target } = v;
  return componentId(item) && (target === null || componentId(target)) ? { item, target } : null;
}

/** The wire form of a component's report (BlockEventIn; wikiapp/block_results.py, kind `component`). */
export const componentEvent = (c: ComponentItem): BlockEvent =>
  ({ type: "item", node: "component", kind: "component", item: c.item, attempt: 1, response: c.target, revision: 0 });

/** The height each file (by vault path) last reported: a remount draws its frame at that height, not the block's. */
const reportedHeights = new Map<string, number>();
/** The height to draw the file at `path` with: what it last reported, else the block's own. */
export const htmlFrameHeight = (path: string, blockHeight: number): number => reportedHeights.get(path) ?? blockHeight;
/** Tests only: forget the reported heights. */
export function forgetEmbedHeightsForTests(): void { reportedHeights.clear(); }

interface HtmlFrameOptions {
  /** The block's box in the note: the frame replaces its children; the message listener is on its window. */
  root: HTMLElement;
  /** The vault path of the file: remembers its reported height. */
  path: string;
  title: string;
  /** The frame's first height (htmlFrameHeight). */
  height: number;
  html: string;
  /** The theme style the frame gets (themeStyle). */
  theme: string;
  /** Called with a graded component's report; null = nobody listens (a draft, a chat preview, a file not EvoWiki's). */
  onItem: ((c: ComponentItem) => void) | null;
  /** The file navigated (the gate took it away): the block shows a line instead. */
  onNavigated(): void;
}

/**
 * Shows the file in its sandboxed frame inside `root` and listens to it; returns the cleanup (the listener and the locale
 * subscription go; the frame stays until the caller replaces it).
 *
 * Never add a `message` listener for these frames without checking `event.source === frame.contentWindow` and the
 * message's shape: an opaque-origin frame's `event.origin` is "null", so the origin proves nothing. The one listener
 * here does both: only the shown frame's own window, only frameHeightOf's or componentItemOf's exact shape, or the gate's
 * report of a navigation. All it can do is set that frame's height within REPORTED_MIN/MAX_HEIGHT, hand on a component's
 * report, or take that frame away.
 */
export function openHtmlFrame(o: HtmlFrameOptions): () => void {
  const f = sandboxFrame(activeDocument, "evowiki-embed-frame ew-u-w-full", false);
  f.setAttribute("loading", "lazy");
  f.setAttribute("title", o.title);
  setFrameHeight(f, o.height, true);
  f.setAttribute("srcdoc", gateSrcdoc(buildSrcdoc(o.html, o.theme)));
  o.root.replaceChildren(f);
  const win = o.root.ownerDocument.defaultView ?? window;
  let live = true;
  const onMessage = (ev: MessageEvent): void => {
    if (!live || ev.source === null || ev.source !== f.contentWindow || !o.root.contains(f)) return;
    if (plainObject(ev.data) && ev.data.evowikiFrameNavigated === true) { stop(); o.onNavigated(); return; }
    const px = frameHeightOf(ev.data);
    if (px !== null) { reportedHeights.set(o.path, px); setFrameHeight(f, px, true); return; }
    const answer = o.onItem === null ? null : componentItemOf(ev.data);
    if (answer !== null) o.onItem!(answer);
  };
  win.addEventListener("message", onMessage);
  let stopLocale: (() => void) | null = null;
  const sendLocale = (): void => { f.contentWindow?.postMessage({ t: "locale", locale: uiLanguage() }, "*"); };
  if (o.html.includes("data-evowiki-locale")) {
    f.addEventListener("load", sendLocale); sendLocale();
    stopLocale = onLanguageChange(sendLocale);
  }
  const stop = (): void => {
    if (!live) return;
    live = false;
    win.removeEventListener("message", onMessage);
    stopLocale?.(); f.removeEventListener("load", sendLocale);
  };
  return stop;
}
