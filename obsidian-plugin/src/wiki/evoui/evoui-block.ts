/**
 * Draws an interactive block in place: the one entry for every interactive fence (block.ts says what a fence holds).
 *
 * - An EvoUI block (inline JSON, or an `asset: <id>` read from the vault's `Wiki/assets/<id>.json`) goes to a sandboxed frame
 *   (frame-host.ts), which validates it and runs D1's renderer. Nothing of the block is evaluated in this window. A block
 *   that fails the spec, a renderer that throws or a block that stops responding shows the block's own fallback text, or one
 *   plain line; the note never breaks.
 * - An HTML interactive (a library component: the `kind: html` asset reference, or the old ```embedded-html fence the server
 *   still writes) reads its file (`assets/<id>.html`) and runs it in its own sandboxed frame (html-frame.ts).
 *
 * Both read their asset the same way (assetFlow): the cached vault file, fetched once by itself when it is missing, and 取回
 * while it stays missing.
 *
 * What the reader does in an asset block comes back as result events (an EvoUI renderer's item / summary / route / request,
 * a component's report), handed to `port.onEvent` with the asset id. An inline block reports nothing: the server grades
 * against its stored copy, and an inline block has none.
 *
 * A block that runs a program (an EvoUI block with an `app` node, every HTML interactive) runs by itself only when the
 * server says it wrote exactly this content (`port.isGenerated`: a content hash, nothing in the note counts). Otherwise, and
 * when the server cannot be asked, it shows its text (or title) and 运行这个交互; one press runs this block in this mount,
 * the same sandbox, and trusts nothing else.
 */
import { h } from "../../ui/dom";
import { WIKI_COPY } from "../copy";
import { assetIdOfSrc, EMBED_FENCE, type EmbedBlock, embedSource, fallbackOf, parseEvouiSource, resolveSrc } from "./block";
import type { EmbedHub } from "./hub";
import { askThenRun, isTrusted, runOffer } from "../run-offer";
import { type BlockFrame, forgetHangs, hasAppNode, knownHeight, openBlockFrame } from "./frame-host";
import { componentEvent, type HostTheme, hostTheme, htmlFrameHeight, openHtmlFrame, themeStyle } from "./html-frame";
import type { BlockEvent, BlockProgressData } from "./block-event";

export type { BlockEvent };

/** An asset's kind as the vault caches it: an EvoUI block (`<id>.json`) or an HTML interactive (`<id>.html`). */
type BlockAssetKind = "evoui" | "html";

/** What a block reads and calls; main.ts binds it to the vault, the connection, the asset fetcher and the controller. */
export interface EvouiPort {
  /** Whether EvoWiki stored an asset with exactly this content (POST /wiki/assets/generated); absent or failing = not known. */
  isGenerated?(text: string, kind: BlockAssetKind): Promise<boolean>;
  /** The text of the vault file at `path`, or null when there is none. */
  read(path: string): Promise<string | null>;
  /** Server set, online and not the demo: 取回 may be shown. */
  canFetch(): boolean;
  /** Where a fetched asset lands (`<notes>/assets/<id>.json`, or `.html` for an HTML interactive). */
  assetPath(assetId: string, kind?: BlockAssetKind): string | null;
  /** Fetches one asset into the vault; true when the file is there afterwards. */
  retrieve(assetId: string, kind?: BlockAssetKind): Promise<boolean>;
  /** A result event of an asset block (evidence, graded by the server); absent = nobody listens. */
  onEvent?(assetId: string, ev: BlockEvent): void;
  /** The progress saved for an asset block (null = none, or the server cannot be reached: render fresh); absent = no restore. */
  progress?(assetId: string): Promise<BlockProgressData | null>;
  /** The renderer's `onProgress` of an asset block: the newest progress, to be kept until the server has it. */
  onProgress?(assetId: string, progress: BlockProgressData): void;
  /** The WebP of an image asset (fetched when it is not in the vault yet), null when there is none. */
  image?(assetId: string): Promise<ArrayBuffer | null>;
  /** The theme an HTML interactive is handed, read at `at` (the block's box); absent = hostTheme. */
  theme?(at: HTMLElement): HostTheme;
}

/** Where a block sits: its fence (evoui by default) and the vault path of its note ("" = a draft or a chat preview). */
interface BlockPlace { fence?: string; notePath?: string }

// A replacement mount restores only after the previous mount handed off its last snapshot.
const pendingStops = new Map<string, Promise<void>>();

const line = (text: string, cls = "evowiki-embed-hint"): HTMLElement => h("div", { class: cls }, text);

interface AssetFlowOptions {
  root: HTMLElement;
  port: EvouiPort;
  path: string;
  assetId: string;
  kind: BlockAssetKind;
  /** Whether a fetch writes where this block reads (the 取回 button, the fetch by itself). */
  fetchable(): boolean;
  missingText(): string;
  /** What stands above the 还没取回 line (an HTML interactive's title); null = nothing. */
  head(): HTMLElement | null;
  release(): void;
  /** The missing line replaces whatever was shown: a running frame goes first. */
  leave(): void;
  /** The file's text; `live()` false = a newer read or the cleanup came since. */
  show(text: string, live: () => boolean): void;
}

/**
 * The one asset flow: read the cached file; a missing one is fetched once by itself (a note not synced yet, a review
 * answer) and offers 取回 while it stays missing (also after a failed fetch, which says so). A file written meanwhile
 * redraws the block only if it waits for it: it shows the missing line, or its read is in flight (the read may have looked
 * before the write, so a fresh one supersedes it).
 */
function assetFlow(o: AssetFlowOptions): { load(): void; written(id: string): void; stop(): void } {
  let gen = 0, fetching = false, triedFetch = false, failed = false, stopped = false, reading = false, missingShown = false;
  const canFetch = (): boolean => o.fetchable() && o.port.canFetch();
  const showMissing = (): void => {
    o.leave();
    missingShown = true;
    o.release();
    const button = canFetch()
      ? h("button", { class: "evowiki-embed-fetch", disabled: fetching, onclick: () => void fetchNow() }, () => (fetching ? WIKI_COPY.embedFetching : WIKI_COPY.embedFetch))
      : null;
    o.root.replaceChildren(...[o.head(), h("div", { class: "evowiki-embed-missing" }, line(o.missingText()), button,
      failed ? line(WIKI_COPY.embedFetchFailed, "evowiki-embed-error") : null)].filter((x): x is HTMLElement => x !== null));
  };
  const load = (): void => {
    const mine = ++gen;
    reading = true;
    void o.port.read(o.path).then((text) => {
      if (stopped || mine !== gen) return;
      reading = false;
      if (text === null) {
        showMissing();
        if (canFetch() && !triedFetch) { triedFetch = true; void fetchNow(); }
        return;
      }
      missingShown = false;
      o.show(text, () => !stopped && mine === gen);
    }, (e: unknown) => {
      if (stopped || mine !== gen) return;
      reading = false;
      console.warn("EvoWiki: could not read an interactive asset", e);
      showMissing();
    });
  };
  const fetchNow = async (): Promise<void> => {
    if (fetching) return;
    fetching = true; failed = false;
    load();
    let got = false;
    try { got = await o.port.retrieve(o.assetId, o.kind); } catch (e) { console.warn("EvoWiki: could not fetch an interactive asset", e); }
    fetching = false; failed = !got;
    if (!stopped) load();
  };
  return {
    load,
    written: (id) => { if (id === o.assetId && !fetching && (missingShown || reading)) load(); },
    stop: () => { stopped = true; },
  };
}

/** Draws the block into `el`; returns the cleanup. */
export function mountEvouiBlock(el: HTMLElement, source: string, port: EvouiPort, hub: EmbedHub, at: BlockPlace = {}): () => void {
  const parsed = at.fence === EMBED_FENCE ? embedSource(source) : parseEvouiSource(source);
  if (parsed.kind === "html" || at.fence === EMBED_FENCE) {
    return mountHtml(el, parsed.kind === "html" ? parsed.block : null, at.notePath ?? "", port, hub);
  }
  const root = h("div", { class: "evowiki-evoui" });
  // A remount (every note switch) keeps the frame's last height while it reads and asks, so the note does not jump.
  const reserved = knownHeight(source);
  if (reserved !== null) root.style.minHeight = `${String(reserved)}px`;
  const release = (): void => { root.style.removeProperty("min-height"); };
  el.replaceChildren(root);
  let stopped = false;
  let frame: BlockFrame | null = null;
  let drawn = 0;
  let frameAsset: string | null = null;
  const stopFrame = (): Promise<void> | null => {
    const previous = frame;
    frame = null;
    if (previous === null) return null;
    const pending = previous.stop();
    if (frameAsset !== null) {
      const asset = frameAsset;
      pendingStops.set(asset, pending);
      void pending.then(() => { if (pendingStops.get(asset) === pending) pendingStops.delete(asset); });
    }
    return pending;
  };

  const showFallback = (block: unknown): void => {
    const text = fallbackOf(block);
    root.replaceChildren(h("div", { class: text === null ? "evowiki-embed-hint" : "evowiki-evoui-fallback" }, () => (text ?? WIKI_COPY.evouiUnreadable)));
  };

  /** The block's text with 运行这个交互. */
  const offerRun = (raw: unknown, run: () => void): void => {
    release();
    showFallback(raw);
    root.append(runOffer(run));
  };

  /** `text`: what `raw` was parsed from, the content the server is asked about. */
  const draw = (raw: unknown, text: string, assetId: string | null, saved: BlockProgressData | null = null): void => {
    const mine = ++drawn;
    const previous = stopFrame();
    if (previous !== null) {
      void previous.then(async () => {
        const latest = assetId !== null && port.progress ? await port.progress(assetId).catch(() => saved) : saved;
        if (!stopped && mine === drawn) draw(raw, text, assetId, latest);
      });
      return;
    }
    if (!hasAppNode(raw) || isTrusted(text)) { open(raw, assetId, saved); return; }
    showFallback(raw);        // while the server is asked: nothing running
    askThenRun({
      text, isGenerated: port.isGenerated ? (t) => port.isGenerated!(t, "evoui") : undefined, what: "an evoui block",
      live: () => !stopped && mine === drawn, run: () => { open(raw, assetId, saved); },
      offer: (run) => { offerRun(raw, run); },
    });
  };

  const open = (raw: unknown, assetId: string | null, saved: BlockProgressData | null): void => {
    frameAsset = assetId;
    const host = h("div", { class: "evowiki-evoui-host" });
    frame = openBlockFrame({
      host, root, source, block: raw, blockId: assetId, progress: saved,
      onEvent: (ev) => {
        if (stopped || assetId === null) return;
        try { port.onEvent?.(assetId, ev); } catch (e) { console.warn("EvoWiki: block event not delivered", e); }
      },
      onProgress: (p) => {
        if (assetId === null) return;
        try { port.onProgress?.(assetId, p); } catch (e) { console.warn("EvoWiki: block progress not delivered", e); }
      },
      image: (asset) => port.image?.(asset) ?? Promise.resolve(null),
      onStart: () => { release(); root.replaceChildren(host); },
      onFallback: (_why, recoverable) => {
        release(); showFallback(raw);
        if (!recoverable) return;
        root.append(h("div", { class: "ew evowiki-evoui-offer" }, h("button", { class: "ew-btn", onclick: () => {
          if (stopped) return;
          forgetHangs(source);
          void stopFrame();
          open(raw, assetId, saved);
        } }, () => WIKI_COPY.evouiReload)));
      },
    });
  };

  if (parsed.kind === "invalid") {
    root.replaceChildren(line(WIKI_COPY.evouiUnreadable));
    return () => undefined;
  }
  if (parsed.kind === "block") {
    draw(parsed.block, source, null);
    const offTheme = hub.add({ themeChanged: () => { frame?.retheme(); }, assetWritten: () => undefined });
    return () => { stopped = true; void stopFrame(); offTheme(); };
  }

  // asset reference: read the cached file; a missing one offers 取回 (the same flow as an HTML interactive)
  const id = parsed.id;
  const path = port.assetPath(id, "evoui");
  if (path === null) {
    root.replaceChildren(line(WIKI_COPY.evouiUnreadable));
    return () => undefined;
  }
  const flow = assetFlow({
    root, port, path, assetId: id, kind: "evoui", fetchable: () => true, missingText: () => WIKI_COPY.evouiMissing, head: () => null,
    release, leave: () => undefined,
    show: (text, live) => {
      let raw: unknown;
      try { raw = JSON.parse(text) as unknown; } catch { release(); root.replaceChildren(line(WIKI_COPY.evouiUnreadable)); return; }
      if (port.progress === undefined) { draw(raw, text, id); return; }
      void (pendingStops.get(id) ?? Promise.resolve()).then(() => port.progress!(id)).catch(() => null).then((saved) => {
        if (live()) draw(raw, text, id, saved);
      });
    },
  });
  flow.load();
  const off = hub.add({ themeChanged: () => { frame?.retheme(); }, assetWritten: (written) => { flow.written(written); } });
  return () => { stopped = true; flow.stop(); void stopFrame(); off(); };
}

/**
 * An HTML interactive: its title and sandboxed frame (html-frame.ts), the 还没取回 line with 取回, or one plain line.
 * `notePath` is the vault path of the note holding the block (src is relative to its folder).
 */
function mountHtml(el: HTMLElement, b: EmbedBlock | null, notePath: string, port: EvouiPort, hub: EmbedHub): () => void {
  const root = h("div", { class: "evowiki-embed" });
  el.replaceChildren(root);
  const assetId = b === null ? null : assetIdOfSrc(b.src);
  // An EvoWiki asset (`assets/<id>.html`) in a wiki note lives in the wiki's one assets folder, also for a note in a topic
  // folder and for a draft rendered without a note path; any other src (and a note outside the wiki) is relative to the
  // note's folder.
  const wikiAsset = assetId === null ? null : port.assetPath(assetId, "html");
  const wikiDir = wikiAsset === null ? null : wikiAsset.slice(0, wikiAsset.length - b!.src.length);
  const inWiki = wikiDir !== null && (notePath === "" || notePath.startsWith(wikiDir));
  const path = b === null ? null : inWiki ? wikiAsset : resolveSrc(b.src, notePath);
  if (b === null || path === null) {
    root.replaceChildren(line(WIKI_COPY.embedUnreadable));
    return () => undefined;
  }
  const height = (): number => htmlFrameHeight(path, b.height);
  // While it reads and asks, the block keeps the frame's height, so a remount (every note switch) does not jump.
  root.style.minHeight = `${String(height())}px`;
  const release = (): void => { root.style.removeProperty("min-height"); };
  const theme = (): string => { const t = (port.theme ?? hostTheme)(root); return themeStyle((name) => t.read(name), t.dark, t.rgb); };
  let stopped = false;
  /** The frame shown and the theme it got; null while nothing runs. */
  let shown: { theme: string; stop(): void } | null = null;
  /** The file the server confirmed or the reader chose to run, in this mount only: a redraw does not ask again. */
  let cleared: string | null = null;
  const leave = (): void => { shown?.stop(); shown = null; };
  const head = (): HTMLElement => h("div", { class: "evowiki-embed-title" }, b.title);
  // Only a saved wiki note reports a component's answer: a draft or a chat preview (no note path) is not an answer.
  const onItem = assetId !== null && inWiki && notePath !== ""
    ? (c: Parameters<typeof componentEvent>[0]) => { port.onEvent?.(assetId, componentEvent(c)); } : null;
  const show = (html: string): void => {
    leave();
    cleared = html;
    const t = theme();
    const stop = openHtmlFrame({ root, path, title: b.title, height: height(), html, theme: t, onItem,
      onNavigated: () => { shown = null; release(); root.replaceChildren(line(WIKI_COPY.embedPaused)); } });
    shown = { theme: t, stop };
    release();
  };
  const run = (html: string, live: () => boolean): void => {
    if (cleared === html || isTrusted(html)) { show(html); return; }
    leave();
    root.replaceChildren(head());       // while the server is asked: nothing running
    askThenRun({
      text: html, isGenerated: port.isGenerated ? (t) => port.isGenerated!(t, "html") : undefined, what: "an interactive",
      live: () => !stopped && live(), run: () => { show(html); },
      offer: (go) => { release(); root.replaceChildren(head(), runOffer(go)); },
    });
  };
  const flow = assetFlow({
    // a src that is not an EvoWiki asset is read, never fetched ("" names no asset)
    root, port, path, assetId: assetId ?? "", kind: "html",
    fetchable: () => assetId !== null && port.assetPath(assetId, "html") === path,
    missingText: () => WIKI_COPY.embedMissing, head, release, leave, show: run,
  });
  flow.load();
  const off = hub.add({
    themeChanged: () => { if (shown !== null && shown.theme !== theme()) flow.load(); },
    assetWritten: (id) => { flow.written(id); },
  });
  return () => { stopped = true; flow.stop(); leave(); off(); };
}
