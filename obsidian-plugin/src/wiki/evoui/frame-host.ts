/**
 * The main window's side of an EvoUI block: the isolation boundary. A block (from any note, synced or imported, so nothing
 * here assumes the server checked it) runs in two nested frames, both `sandbox="allow-scripts"` under a CSP with no network:
 *
 *   main window > gate frame (no script of its own) > block frame (frame/entry.ts)
 *
 * The block frame has an opaque origin and no `require`, `app`, `parent.document`, storage or `eval`. The gate exists because
 * a frame may always navigate itself: only its parent's `frame-src` stops that request, and the block cannot navigate the gate.
 * A block with an `app` node gets `app`'s own CSP (a nested srcdoc inherits its parent's policy, so a stricter one would stop
 * the app); it still has no network beyond the app's CDNs and the same containment.
 *
 * Chromium keeps these frames off the main thread (measured on Obsidian 1.13.7: a 3 s busy loop in one moves the main thread's
 * timers by ~20 ms), but they share one process, so a hung block stops all of them. The watchdog removes what stopped
 * answering, shows each block's fallback, waits for a new process (Chromium drops the hung one ~10 s after its last frame is
 * gone) and restarts the blocks one at a time. A block involved in two hangs stays text for this session.
 */
import evouiFrame from "virtual:evoui-frame";
import type { BlockEvent, BlockProgressData } from "./block-event";
import { frameTheme } from "./frame-theme";
import { onLanguageChange, uiLanguage } from "../../i18n";
import { isTypeset, typeset } from "./math";
import { type FromFrame, readFromFrame, type ToFrame } from "./protocol";
import { attr, childOf, cspMeta, GATE_STYLE, innerFrame, SANDBOX, sandboxFrame, setFrameHeight, usableHeight } from "../frame-sandbox";

const NO_NETWORK = "connect-src 'none'; frame-src 'none'; worker-src 'none'; object-src 'none'; manifest-src 'none'; form-action 'none'; base-uri 'none'";
const plain = (t: string | null | undefined): string => (t ?? "").replace(/\s+/g, "").toLowerCase();
/**
 * Whether the block's container already says the block's `title` (an exam question card, or the heading / caption line right
 * above the block in the note, which an action card's 查看详情 lands on): the title inside the block is then not repeated.
 */
export function titleShownOutside(root: HTMLElement, block: unknown): boolean {
  if (root.closest(".ew-examq, [data-evoui-titled]") !== null) return true;
  const title = typeof (block as { title?: unknown } | null)?.title === "string" ? plain((block as { title: string }).title) : "";
  if (title === "") return false;
  // the markdown block's own container, then what stands right above it
  const box = root.closest("[data-evoui-block]") ?? root;
  const above = box.previousElementSibling ?? box.parentElement?.previousElementSibling ?? null;
  return above !== null && /^(H[1-6]|P)$/.test(above.tagName) && plain(above.textContent) === title;
}

const HIDE_OUTSIDE_TITLE_CSS = ".evowiki-evoui .evoui-title,.evowiki-evoui .evoui-pq-title{display:none}";

/** Builds the theme payload sent on both initial mount and retheme(), preserving the outside-title suppression rule. */
export function buildFrameTheme(root: HTMLElement, block: unknown): ReturnType<typeof frameTheme> {
  const theme = frameTheme(root);
  const css = titleShownOutside(root, block) ? `${theme.css}\n${HIDE_OUTSIDE_TITLE_CSS}` : theme.css;
  return { ...theme, css };
}

export const STRICT_CSP = `default-src 'none'; script-src '${evouiFrame.hash}'; style-src 'unsafe-inline'; img-src data:; font-src data:; ${NO_NETWORK}`;
const APP_CDNS = "https://cdn.jsdelivr.net/ https://unpkg.com/ https://cdnjs.cloudflare.com/";
/** evoui.js APP.csp's allowances (frame-host.test.ts compares them); the frame's own script runs through 'unsafe-inline'. */
export const APP_CSP = `default-src 'none'; script-src 'unsafe-inline' ${APP_CDNS}; style-src 'unsafe-inline' ${APP_CDNS}; img-src data: blob:; font-src data: ${APP_CDNS}; media-src data: blob:; ${NO_NETWORK}`;

const HANG_MS = 5_000;
const TICK_MS = 1_000;
const PROBE_MS = 1_000;
/** Probes before the watchdog stops waiting for the hung process and restarts the blocks anyway (about half a minute). */
const MAX_PROBES = 30;
const STRIKES_TO_TEXT = 2;
const MESSAGE_WINDOW_MS = 10_000;
const MAX_MESSAGES_PER_WINDOW = 3_000;
/** Formulas a block may have typeset per MESSAGE_WINDOW_MS (one already typeset is not counted). */
const MAX_MATH_PER_WINDOW = 300;
const MAX_EVENTS = 2_000;
const FIRST_HEIGHT = 160;


/** The two nested documents of a block. */
export function gateDocument(policy: string, code: string): string {
  const block = `<!doctype html><html><head>${cspMeta(policy)}</head><body><div id="mount" class="evowiki-evoui evowiki-evoui-framed"></div><script>${code}</script></body></html>`;
  return `<!doctype html><html><head>${cspMeta(policy)}${GATE_STYLE}</head><body>${innerFrame(block, true)}</body></html>`;
}
const gates = new Map<string, string>();
const gateFor = (policy: string): string => {
  let g = gates.get(policy);
  if (g === undefined) { g = gateDocument(policy, evouiFrame.code); gates.set(policy, g); }
  return g;
};

/** The assets of the images an app in the block declares: the only ones its frame may ask for. */
export function declaredImages(v: unknown, out: Set<string> = new Set()): Set<string> {
  if (Array.isArray(v)) { for (const x of v) declaredImages(x, out); return out; }
  if (typeof v !== "object" || v === null) return out;
  const n = v as { kind?: unknown; images?: unknown };
  if ((n.kind === "app" || n.kind === "svg") && Array.isArray(n.images)) {
    for (const im of n.images as { asset?: unknown }[]) if (typeof im.asset === "string") out.add(im.asset);
  }
  for (const x of Object.values(v)) declaredImages(x, out);
  return out;
}

/** Whether anything in the block is an `app` node. A block that hides one only starves the app of its CSP: it fails closed. */
export function hasAppNode(v: unknown): boolean {
  if (Array.isArray(v)) return v.some(hasAppNode);
  if (typeof v !== "object" || v === null) return false;
  if ((v as { kind?: unknown }).kind === "app") return true;
  return Object.values(v).some(hasAppNode);
}

export interface FrameTransport {
  post(m: ToFrame): void;
  remove(): void;
  connected(): boolean;
  setHeight(h: number): void;
  /** Called once the session listens; the frame's `up` arrives after it. */
  start(): void;
}
export type MakeTransport = (host: HTMLElement, receive: (m: FromFrame) => void, policy: string, height: number) => FrameTransport;

const sandboxTransport: MakeTransport = (host, receive, policy, height) => {
  const win = host.ownerDocument.defaultView ?? window;
  const f = sandboxFrame(host.ownerDocument, "evowiki-evoui-frame", true);
  setFrameHeight(f, height, false);
  const inner = (): Window | null => childOf(f);
  let peer: Window | null = null;
  const onMessage = (e: MessageEvent): void => {
    peer = inner() ?? peer;
    if (e.source === null || e.source !== peer) return;
    const m = readFromFrame(e.data);
    if (m === null) { console.warn("EvoWiki: dropped a message from an evoui frame"); return; }
    receive(m);
  };
  return {
    post: (m) => { inner()?.postMessage(m, "*"); },
    remove: () => { win.removeEventListener("message", onMessage); f.remove(); },
    connected: () => f.isConnected,
    setHeight: (h) => { setFrameHeight(f, h, false); },
    start: () => {
      win.addEventListener("message", onMessage);
      f.srcdoc = gateFor(policy);
      host.append(f);
    },
  };
};
let makeTransport: MakeTransport = sandboxTransport;
let watchdogInTests = false;
/** Tests only: the runtime without an iframe (frame/inline-transport.ts); pass `withWatchdog=true` to exercise Watchdog. */
export function useTransportForTests(t: MakeTransport | null, withWatchdog = false): void {
  makeTransport = t ?? sandboxTransport;
  watchdogInTests = t !== null && withWatchdog;
}

interface FrameOptions {
  host: HTMLElement;
  /** The block's `.evowiki-evoui` box in the note: where theme values are read. */
  root: HTMLElement;
  /** The fence text: remembers height and hangs for this block across mounts. */
  source: string;
  block: unknown;
  blockId: string | null;
  progress: BlockProgressData | null;
  onEvent(ev: BlockEvent): void;
  onProgress(p: BlockProgressData): void;
  /** The bytes of an image asset the block declares; absent or null = the app's `evowiki.image` rejects. */
  image?(asset: string): Promise<ArrayBuffer | null>;
  /** The frame is about to load (first, or again after a hang): `host` must be in the document for it to run. */
  onStart(): void;
  /**
   * The block cannot be shown (refused, hung, flooding): show its fallback. `recoverable`: it stopped responding or
   * flooded, so a reload (forgetHangs, then a new frame) may draw it; a refused block would be refused again.
   */
  onFallback(why: string, recoverable: boolean): void;
}
export interface BlockFrame { retheme(): void; stop(): Promise<void> }

/** cyrb53: a 53-bit hash of the fence text, so a remembered block costs a number, not its whole source. */
function blockKey(source: string): number {
  let h1 = 0xdeadbeef, h2 = 0x41c6ce57;
  for (let i = 0; i < source.length; i++) {
    const c = source.charCodeAt(i);
    h1 = Math.imul(h1 ^ c, 2654435761); h2 = Math.imul(h2 ^ c, 1597334677);
  }
  h1 = Math.imul(h1 ^ (h1 >>> 16), 2246822507) ^ Math.imul(h2 ^ (h2 >>> 13), 3266489909);
  h2 = Math.imul(h2 ^ (h2 >>> 16), 2246822507) ^ Math.imul(h1 ^ (h1 >>> 13), 3266489909);
  return 4294967296 * (2097151 & h2) + (h1 >>> 0);
}

/** Per-block numbers for this session, keyed by the fence text's hash; the least recently used go past MAX_REMEMBERED. */
const MAX_REMEMBERED = 500;
class BlockMemo {
  private readonly m = new Map<number, number>();
  get(source: string): number | undefined {
    const k = blockKey(source), v = this.m.get(k);
    if (v !== undefined) { this.m.delete(k); this.m.set(k, v); }
    return v;
  }
  set(source: string, v: number): void {
    const k = blockKey(source);
    this.m.delete(k); this.m.set(k, v);
    if (this.m.size > MAX_REMEMBERED) this.m.delete(this.m.keys().next().value!);
  }
  delete(source: string): void { this.m.delete(blockKey(source)); }
  clear(): void { this.m.clear(); }
}
const heights = new BlockMemo();
const strikes = new BlockMemo();
/** The height this block's frame last reported (by fence text), null when it never drew: a remount reserves it. */
export const knownHeight = (source: string): number | null => heights.get(source) ?? null;
/** 重新加载 on a block left as text: its hangs are forgotten, so its next frame starts. */
export const forgetHangs = (source: string): void => { strikes.delete(source); };

class Session implements BlockFrame {
  private offLanguage: (() => void) | null = null;
  private transport: FrameTransport | null = null;
  private latest: BlockProgressData | null;
  private lastCss: string | null = null;
  private stopped = false;
  private stopping: Promise<void> | null = null;
  private stoppedResolve: (() => void) | null = null;
  private stopTimer: number | null = null;
  private initialized = false;
  private boot: string | null = null;
  private generation = 0;
  private messages = 0;
  private windowStart = 0;
  private mathWindowStart = 0;
  private mathRequests = 0;
  private events = 0;
  lastPong = 0;
  wasConnected = true;
  wasHidden = false;

  constructor(private readonly o: FrameOptions) { this.latest = o.progress; }

  get running(): boolean { return this.transport !== null; }
  get connected(): boolean { return this.transport?.connected() ?? false; }
  /** Whether this session's own window/document is hidden (multi-window safe: never reads global activeDocument). */
  get hidden(): boolean { return this.o.host.ownerDocument.hidden === true; }

  start(): void {
    if (this.stopped) return;
    this.offLanguage ??= onLanguageChange(() => { if (this.initialized) this.post({ t: "locale", locale: uiLanguage() }); });
    if ((strikes.get(this.o.source) ?? 0) >= STRIKES_TO_TEXT) { this.end("this block stopped responding twice", true); return; }
    this.lastPong = Date.now();
    this.initialized = false; this.boot = null;
    const generation = ++this.generation;
    this.wasConnected = true;
    this.wasHidden = this.hidden;
    this.lastCss = null;
    this.o.onStart();
    this.transport = makeTransport(this.o.host, (m) => { if (this.generation === generation) this.receive(m); }, hasAppNode(this.o.block) ? APP_CSP : STRICT_CSP,
      heights.get(this.o.source) ?? FIRST_HEIGHT);
    this.transport.start();
  }

  post(m: ToFrame): void { this.transport?.post(m); }

  /** Terminal: the frame goes and the fallback stays. */
  private end(why: string, recoverable = false): void {
    this.offLanguage?.(); this.offLanguage = null;
    this.halt();
    if (!this.stopped) this.o.onFallback(why, recoverable);
    watchdog.forget(this);
  }

  /** Removes the frame; the session can start again. */
  private halt(): void {
    this.generation++; this.transport?.remove(); this.transport = null;
    this.stoppedResolve?.(); this.stoppedResolve = null;
  }

  get source(): string { return this.o.source; }
  /** The watchdog restarts it once the hung process is gone: no reload offered meanwhile. */
  showHung(): void { this.halt(); if (!this.stopped) this.o.onFallback("the block stopped responding", false); }

  private receive(m: FromFrame): void {
    // A snapshot posted before the parent's close can still be queued in another renderer process.
    // Drain only this closing transport's newer snapshots; its final acknowledgment/timeout revokes the generation.
    if (this.stopped && m.t === "progress" && this.transport !== null) {
      if (this.latest === null || m.progress.revision > this.latest.revision) {
        this.latest = m.progress;
        if (this.o.blockId !== null) this.o.onProgress(m.progress);
      }
      return;
    }
    if (this.stopped && m.t === "stopped" && this.transport !== null) {
      if (this.stopTimer !== null) { window.clearTimeout(this.stopTimer); this.stopTimer = null; }
      try {
        if (m.progress !== null && this.o.blockId !== null && (this.latest === null || m.progress.revision > this.latest.revision)) {
          this.latest = m.progress;
          this.o.onProgress(m.progress);
        }
      }
      finally { this.halt(); }
      return;
    }
    if (this.stopped || this.transport === null || (!this.initialized && m.t !== "up")) return;
    const now = Date.now();
    if (now - this.windowStart > MESSAGE_WINDOW_MS) { this.windowStart = now; this.messages = 0; }
    if (++this.messages > MAX_MESSAGES_PER_WINDOW) { strikes.set(this.o.source, STRIKES_TO_TEXT); this.end("too many messages", true); return; }
    this.lastPong = now;
    switch (m.t) {
      case "up": {
        // A srcdoc document can reload when Obsidian moves its iframe. Its WindowProxy
        // survives, but a new document boot needs init again; duplicate handshakes do not.
        if (m.boot === this.boot) break;
        this.boot = m.boot;
        this.initialized = true;
        this.lastCss = null;    // a reloaded document has none of the MathJax rules sent to the old one
        this.post({ t: "init", locale: uiLanguage(), block: this.o.block, blockId: this.o.blockId, progress: this.latest, theme: buildFrameTheme(this.o.root, this.o.block) });
        break;
      }
      case "pong": break;
      case "rendered":
        watchdog.settled(this);
        break;
      case "refused":
        console.warn("EvoWiki: an evoui block was not drawn:", m.why);
        this.end(m.why);
        break;
      case "height":
        // 0: drawn in a view that is not showing; keeping the last height spares a jump when it shows again
        if (usableHeight(m.h)) { heights.set(this.o.source, m.h); this.transport.setHeight(m.h); }
        break;
      case "event":
        if (this.o.blockId === null || ++this.events > MAX_EVENTS) break;     // an inline block has no stored copy to grade against
        this.o.onEvent({ ...m.ev, block: this.o.blockId });
        break;
      case "progress":
        this.latest = m.progress;
        if (this.o.blockId !== null) this.o.onProgress(m.progress);
        break;
      case "math": {
        const generation = this.generation;
        if (!isTypeset(m.tex, m.display)) {
          if (now - this.mathWindowStart > MESSAGE_WINDOW_MS) { this.mathWindowStart = now; this.mathRequests = 0; }
          if (++this.mathRequests > MAX_MATH_PER_WINDOW) { this.post({ t: "math", id: m.id, html: null, css: null }); break; }
        }
        void typeset(m.tex, m.display, this.o.root.ownerDocument).then((r) => {
          if (this.generation !== generation || this.stopped) return;
          // MathJax's sheet grows as formulas need new glyphs: only the new rules go, so the frame does not re-read
          // (and re-decode the inline fonts of) the whole sheet for each formula.
          const last = this.lastCss;
          const css = r === null || r.css === last ? null
            : last !== null && last.trimEnd().endsWith("}") && r.css.startsWith(last) ? { text: r.css.slice(last.length), append: true }
            : { text: r.css, append: false };
          if (r !== null) this.lastCss = r.css;
          this.post({ t: "math", id: m.id, html: r?.html ?? null, css });
        });
        break;
      }
      case "image": {
        const generation = this.generation;
        const asked = declaredImages(this.o.block).has(m.asset) ? this.o.image?.(m.asset) : undefined;
        void (asked ?? Promise.resolve(null)).catch((e: unknown) => {
          console.warn("EvoWiki: an evoui image could not be read", e);
          return null;
        }).then((bytes) => { if (this.generation === generation && !this.stopped) this.post({ t: "image", id: m.id, bytes }); });
        break;
      }
    }
  }

  retheme(): void { if (this.running) this.post({ t: "theme", theme: buildFrameTheme(this.o.root, this.o.block) }); }
  stop(): Promise<void> {
    this.offLanguage?.(); this.offLanguage = null;
    if (this.stopping !== null) return this.stopping;
    if (this.stopped) return Promise.resolve();
    this.stopped = true;
    watchdog.forget(this);
    if (this.transport === null) return Promise.resolve();
    this.stopping = new Promise<void>((resolve) => {
      this.stoppedResolve = resolve;
      // A frame that left the document cannot acknowledge: nothing will answer, so do not wait the full second.
      if (!this.transport?.connected()) { this.halt(); return; }
      // A responsive frame flushes before acknowledging; a killed frame cannot supply a final snapshot.
      this.stopTimer = window.setTimeout(() => {
        this.stopTimer = null;
        console.warn("EvoWiki: frame closed without acknowledging its final progress");
        this.halt();
      }, 1_000);
      this.post({ t: "stop" });
    });
    return this.stopping;
  }

}

/** The one timer for all frames. */
class Watchdog {
  private readonly sessions = new Set<Session>();
  private timer: number | null = null;
  private lastTick = 0;
  private n = 0;
  private recovering = false;
  private probes = 0;
  private probeFrame: { remove(): void } | null = null;
  /** Sessions waiting to restart after a hang, one at a time. */
  private queue: Session[] = [];
  private restarting: Session | null = null;

  add(s: Session): void {
    this.sessions.add(s);
    if (this.recovering || this.restarting !== null) this.queue.push(s); else s.start();
    if (this.timer === null) { this.lastTick = Date.now(); this.timer = window.setInterval(() => { this.tick(); }, TICK_MS); }
  }

  forget(s: Session): void {
    this.sessions.delete(s);
    this.queue = this.queue.filter((x) => x !== s);
    if (this.sessions.size === 0) {
      if (this.timer !== null) { window.clearInterval(this.timer); this.timer = null; }
      this.probeFrame?.remove(); this.probeFrame = null; this.recovering = false;   // every block gone (plugin unloaded)
    }
    this.settled(s);
  }

  settled(s: Session): void { if (this.restarting === s) { this.restarting = null; this.next(); } }

  private tick(): void {
    const now = Date.now();
    // Main timer was asleep or busy (timers throttled): silence proves nothing about any frame.
    const timerStalled = now - this.lastTick > 2 * TICK_MS + 500;
    this.lastTick = now;
    this.n++;
    const hung: Session[] = [];
    for (const s of this.sessions) {
      if (!s.running) continue;
      const connected = s.connected;
      const hidden = s.hidden;
      // Check each session's own ownerDocument.hidden independently so an occluded secondary window never kills visible windows.
      if (timerStalled || hidden || s.wasHidden || !connected || !s.wasConnected) s.lastPong = now;
      s.wasConnected = connected;
      s.wasHidden = hidden;
      if (!connected || hidden) continue;
      s.post({ t: "ping", n: this.n });
      if (now - s.lastPong > HANG_MS) hung.push(s);
    }
    if (hung.length > 0) this.recover(hung);
  }

  /** Every frame shares the hung process: all of them go, and come back once it is gone. */
  private recover(hung: Session[]): void {
    console.warn(`EvoWiki: ${String(hung.length)} evoui block(s) stopped responding; restarting`);
    for (const source of new Set(hung.map((s) => s.source))) strikes.set(source, (strikes.get(source) ?? 0) + 1);
    this.restarting = null;
    this.queue = [...this.sessions];
    for (const s of this.sessions) s.showHung();
    this.recovering = true;
    this.probes = 0;
    this.probe();
  }

  /** A throwaway frame each second runs once the hung process is gone. A frame left waiting would pin that process, so each is removed. */
  private probe(): void {
    if (!this.recovering) return;
    if (++this.probes > MAX_PROBES) { this.recovering = false; this.next(); return; }
    // the probe lives in one window and listens on that same window: a focused popout is not the main window
    const doc = activeDocument;
    const win = doc.defaultView ?? window;
    const f = doc.createElement("iframe");
    f.setAttribute("sandbox", SANDBOX);
    f.classList.add("ew-u-hide");
    f.srcdoc = `<iframe sandbox="${SANDBOX}" srcdoc="${attr("<script>parent.parent.postMessage('evoui-probe','*')</script>")}"></iframe>`;
    const done = (): void => { win.clearTimeout(timer); win.removeEventListener("message", onMessage); f.remove(); this.probeFrame = null; };
    const onMessage = (e: MessageEvent): void => {
      if (e.source === null || e.source !== childOf(f) || e.data !== "evoui-probe") return;
      done();
      this.recovering = false;
      this.next();
    };
    const timer = win.setTimeout(() => { done(); this.probe(); }, PROBE_MS);
    win.addEventListener("message", onMessage);
    this.probeFrame = { remove: done };
    doc.body.append(f);
  }

  private next(): void {
    if (this.recovering || this.restarting !== null) return;
    const s = this.queue.shift();
    if (s === undefined) return;
    this.restarting = s;
    s.start();
    if (!s.running) { this.restarting = null; this.next(); }
  }
}
const watchdog = new Watchdog();

/** Draws the block in its frame. Returns at once; `onFallback` says when it cannot. */
export function openBlockFrame(o: FrameOptions): BlockFrame {
  const s = new Session(o);
  if (makeTransport === sandboxTransport || watchdogInTests) watchdog.add(s); else s.start();
  return s;
}

/** Tests only: forget hangs and heights. */
export function resetFramesForTests(): void { heights.clear(); strikes.clear(); }
