import { MarkdownRenderChild, type Component, type MarkdownPostProcessorContext } from "obsidian";
import { tr } from "../../i18n";
import { NameBook } from "../names";
import { toWikiNoteInput } from "../note-input";
import { comparableNoteBody, noteBlock, parseWikiFile, renderWikiBody, sectionLines, visibleBlanks, wikiBodyLayout, WIKI_START } from "../note/format";
import type { WikiState } from "../state";
import type { LectureBeat, PageOut } from "../schema";
import { createLectureView } from "../lecture/player";
import { anchorKeys, clearAnchors, matchPositions, type RenderedKey } from "./anchors";
import { createPointsView, type PointsView } from "./points";

export interface ReadingHub {
  readonly current: { readonly state: WikiState; prepareLecture?(pageId: string): Promise<LectureBeat[]> } | null;
  subscribe(fn: () => void): () => void;
  owns?(path: string | null): boolean;
  page?(pageId: string): Extract<WikiState["page"], { kind: "open" }> | null;
  /** The vault path of the note the view holding `el` shows now (null: no file; undefined: not known). */
  fileOf?(el: HTMLElement): string | null | undefined;
  /** Tells `fn` whenever a tab may have switched to another note (file-open, layout change). */
  onFileChange?(fn: () => void): () => void;
}
type ReadingRender = (md: string, into: HTMLElement, owner: Component) => Promise<void>;
/**
 * Note Markdown as the reading view's text, roughly: what is compared has to be what Obsidian draws, not the source
 * (a wikilink is its label, bold has no `**` or `<strong>`, an escape is its character, a pill is its words), or a
 * quote's count and place differ from the rendered text's and the key is dropped.
 */
const normalized = (s: string): string => s.replace(/^(?:>[ \t]?)+/gm, "")
  .replace(/\[\[[^\]\n|]*\|([^\]\n]*)\]\]/g, "$1")
  .replace(/\[([^\]\n]*)\]\(#p:[^)\n]*\)/g, "$1")
  .replace(/<\/?(?:strong|span)\b[^>]*>/g, "").replace(/\*\*/g, "")
  .replace(/\\([!-/:-@[-`{-~])/g, "$1")
  .replace(/\s+/gu, " ").trim();

/** Registration belongs with the existing Reading-view processors in main.ts. */
export function readingPostProcessor(hub: ReadingHub, render: ReadingRender) {
  interface View {
    view: PointsView; lecture: ReturnType<typeof createLectureView>;
    chunks: Set<HTMLElement>; page: PageOut; pageVersion: string;
    /** Every chunk was unloaded while the lecture was playing: the view goes when it ends. */
    idle: boolean;
    /** The view still shows the note it was built for. */
    stillHere(): boolean;
    mountControls(): void;
    destroy(): void;
  }
  const views = new WeakMap<HTMLElement, View>();
  const open = new Set<View>();
  let disposed = false;
  const claims = new WeakMap<HTMLElement, number>();
  // The one mounted annotation set per element, whichever duplicate processor run mounted it.
  const mounts = new WeakMap<HTMLElement, (remount?: boolean, unloaded?: boolean) => void>();
  const process = async (element: HTMLElement, ctx: MarkdownPostProcessorContext): Promise<void> => {
    if (hub.owns?.(ctx.sourcePath) === false) return;
    const info = ctx.getSectionInfo(element);
    if (!info) return;
    const parsed = parseWikiFile(info.text);
    if (parsed.kind !== "one" || parsed.version !== 2 || parsed.edited) return;
    const source = info.text.split(/\r\n?|\n/);
    const bodyLine = source.indexOf(WIKI_START) + 1;
    const endLine = bodyLine + parsed.body.split("\n").length - 1;
    if (info.lineEnd < bodyLine || info.lineStart >= endLine) return;
    let active = true, version = "";
    let own: ((remount?: boolean, unloaded?: boolean) => void) | null = null;
    let runUpdate: () => Promise<void> = () => Promise.resolve();
    class ReadingChild extends MarkdownRenderChild {
      override onload(): void {
        void runUpdate().catch((error: unknown) => console.error("EvoWiki: reading annotations failed", error));
      }
    }
    const child = new ReadingChild(element);
    ctx.addChild(child);
    child.register(() => { active = false; if (own && mounts.get(element) === own) own(false, true); });
    const findRoot = (): HTMLElement | null => {
      const direct = element.closest<HTMLElement>(".markdown-preview-sizer, .markdown-preview-view");
      if (direct) return direct;
      const container = (ctx as { containerEl?: HTMLElement }).containerEl;
      const fromContainer = container?.closest<HTMLElement>(".markdown-preview-sizer, .markdown-preview-view");
      if (fromContainer) return fromContainer;
      if (!element.isConnected) return null;
      if (element.parentElement && element.parentElement !== element.ownerDocument.body) return element.parentElement;
      return null;
    };
    const update = async (): Promise<void> => {
      const root = findRoot();
      if (!root) {
        if (active) {
          const win = element.ownerDocument.defaultView;
          const timer = win?.setTimeout(() => {
            if (active && element.isConnected) void update().catch((error: unknown) => console.error("EvoWiki: reading annotations failed", error));
          }, 0);
          if (timer !== undefined) child.register(() => win?.clearTimeout(timer));
        }
        return;
      }
      const current = hub.current?.state.page;
      const state = current?.kind === "open" && current.page.page_id === parsed.pageId ? current : hub.page?.(parsed.pageId);
      // A note remains readable while the controller follows another open page.
      if (!active || state?.kind !== "open" || state.page.page_id !== parsed.pageId) return;
      const page = state.page;
      const nextVersion = JSON.stringify(page.sections.map((s) => [s.id, s.body, s.fingerprint, s.keys, s.folded]));
      if (nextVersion === version) return;
      version = nextVersion;
      const mine = (claims.get(element) ?? 0) + 1;
      claims.set(element, mine);
      const input = toWikiNoteInput(page, new NameBook());
      // Page-level feedback uses the controller's name book; validate only the section text suffix.
      // The note hash above independently rejects hand edits anywhere in the generated body.
      const sectionInput = { ...input, diffText: null, collapsed: false };
      const expected = comparableNoteBody(renderWikiBody(sectionInput), page.sections);
      const actual = comparableNoteBody(parsed.body, page.sections);
      if (!expected || !actual.endsWith(expected)) { mounts.get(element)?.(); return; }
      const sectionLine = bodyLine + actual.slice(0, actual.length - expected.length).split("\n").length - 1;
      const rendered: RenderedKey[] = [];
      const sectionIds = new Set<string>();
      const chunk = normalized(source.slice(info.lineStart, info.lineEnd + 1).join("\n"));
      for (const range of wikiBodyLayout(sectionInput).sections) {
        const section = page.sections.find((s) => s.id === range.id)!;
        const written = input.sections.find((s) => s.id === range.id)!;
        const from = sectionLine + range.from, to = sectionLine + range.to;
        if (info.lineEnd < from || info.lineStart >= to) continue;
        sectionIds.add(section.id);
        const whole = normalized(sectionLines(page.page_id, written, page.sources).join("\n"));
        const raw = normalized(noteBlock(section.body, page.sources));
        const starts = matchPositions(whole, raw);
        if (starts.length !== 1) continue;
        const prefix = normalized(source.slice(from, Math.max(from, info.lineStart)).join("\n"));
        // A chunk that starts before the section (the first one holds the start marker) carries that text first.
        const lead = normalized(source.slice(info.lineStart, Math.max(info.lineStart, from)).join("\n"));
        const chunkAt = (prefix.length ? prefix.length + 1 : 0) - (lead.length ? lead.length + 1 : 0);
        for (const key of section.keys) {
          const quote = normalized(noteBlock(key.quote, page.sources));
          const position = matchPositions(raw, quote)[key.occurrence];
          if (position === undefined) continue;
          const target = starts[0]! + position - chunkAt;
          const occurrences = matchPositions(chunk, quote);
          const occurrence = occurrences.indexOf(target);
          if (occurrence < 0) continue;
          const into = element.ownerDocument.createElement("div");
          // A fill-in blank (___) is drawn as the note writes it: escaped, not a rule or an empty emphasis.
          await render(visibleBlanks(noteBlock(key.quote, page.sources)), into, child);
          rendered.push({ id: key.id, rendered: into, occurrence, expectedMatches: occurrences.length });
        }
      }
      if (!active || disposed || claims.get(element) !== mine) return;
      const liveRoot = findRoot();
      if (!liveRoot) { version = ""; mounts.get(element)?.(); return; }
      // The old annotations stay until the new ones are ready, so the page view is kept.
      mounts.get(element)?.(true);
      clearAnchors(element);
      anchorKeys(element, rendered);
      let entry = views.get(liveRoot);
      if (entry && entry.page.page_id !== page.page_id) { entry.destroy(); views.delete(liveRoot); entry = undefined; }
      if (!entry) {
        // Controls an earlier load of the plugin left behind (0.1.3 and before) put themselves back when removed: hidden.
        for (const old of liveRoot.querySelectorAll<HTMLElement>(":scope > .evowiki-points-controls")) old.hidden = true;
        const view = createPointsView(element.ownerDocument, liveRoot);
        let mounting = false;
        const mountControls = (): void => {
          if (mounting || !created.chunks.size) return;
          if (view.controls.parentElement === liveRoot) return;
          mounting = true;
          try {
            const anchor = liveRoot.querySelector(":scope > .evowiki-revbar-host")
              ?? liveRoot.querySelector(":scope > .evowiki-note-header")
              ?? liveRoot.querySelector(":scope > .mod-header");
            if (anchor) anchor.after(view.controls);
            else liveRoot.prepend(view.controls);
          } finally { mounting = false; }
        };
        // What the lecture draws lives as long as it plays (not with a block of the page, which Obsidian may unload meanwhile).
        let board = new MarkdownRenderChild(liveRoot);
        const win = element.ownerDocument.defaultView;
        const observer = win && typeof win.MutationObserver === "function"
          ? new win.MutationObserver(() => { if (!view.controls.isConnected) mountControls(); })
          : null;
        observer?.observe(liveRoot, { childList: true });
        // The note this view was built for: a tab that switched to another note ends the lecture (its virtual-scroll unloads do not).
        const notePath = ctx.sourcePath;
        const stillHere = (): boolean => {
          if (!liveRoot.isConnected) return false;
          const shown = hub.fileOf?.(liveRoot);
          return shown === undefined || shown === notePath;
        };
        const created: View = { view, chunks: new Set(), page, pageVersion: nextVersion, idle: false, stillHere,
          lecture: createLectureView(liveRoot, {
            prepare: async () => {
              const c = hub.current;
              if (!c?.prepareLecture) throw Object.assign(new Error(tr("reading.notConnected")), { i18nKey: "reading.notConnected" });
              const { page } = created, beats = await c.prepareLecture(page.page_id);
              return { heading: (id) => page.sections.find((x) => x.id === id)?.heading ?? "",
                beats: beats.map((b) => ({ ...b, board: visibleBlanks(noteBlock(b.board, page.sources)) })) };
            },
            draw: (md, into) => render(md, into, board).catch(() => { into.textContent = md; }),
            stillHere,
            onActive: (on) => {
              view.setLecture(on);
              if (on) { board = new MarkdownRenderChild(liveRoot); board.load(); } else board.unload();
              // The unloads that came while the lecture played end this view with it.
              if (!on && created.idle) { created.idle = false; created.destroy(); if (views.get(liveRoot) === created) views.delete(liveRoot); }
            },
          }),
          mountControls,
          destroy() { open.delete(created); offFile?.(); observer?.disconnect(); created.lecture.destroy(); view.destroy(); } };
        const offFile = hub.onFileChange?.(() => { if (created.lecture.player.active && !stillHere()) created.lecture.player.exit(); });
        entry = created;
        view.controls.append(created.lecture.controls);
        const switchView = (event: MouseEvent): void => {
          if (event.targetNode?.instanceOf(Element) && event.targetNode.closest("button")?.parentElement === view.controls) { created.lecture.cancel(); created.lecture.player.exit(); }
        };
        // Exit before a points toggle changes display, so its selected state wins.
        view.controls.addEventListener("click", switchView, true);
        views.set(liveRoot, entry);
        open.add(created);
      }
      const versionChanged = entry.pageVersion !== nextVersion;
      entry.page = page;
      entry.pageVersion = nextVersion;
      if (versionChanged) { entry.lecture.cancel(); entry.lecture.player.exit(); }
      entry.chunks.add(element);
      entry.idle = false;
      const keyed = page.sections.some((s) => sectionIds.has(s.id) && s.keys.length > 0);
      const off = entry.view.add(element, keyed);
      entry.view.setAvailable(page.sections.some((s) => s.keys.length > 0));
      entry.mountControls();
      const mounted = entry;
      /** `remount`: new annotations for this element follow at once, so the page view stays even if this was its last chunk. */
      const cleanup = (remount = false, unloaded = false): void => {
        if (mounts.get(element) !== cleanup) return;
        mounts.delete(element);
        // The lecture stands on its own stage: an unload (Obsidian's virtual scrolling) leaves it alone, anything else
        // (a changed or hand-edited note, another note in the tab) ends it.
        const keepPlaying = remount || (unloaded && mounted.lecture.player.active && mounted.stillHere());
        if (!keepPlaying) mounted.lecture.player.exit();
        off(); clearAnchors(element); mounted.chunks.delete(element);
        if (!remount && !mounted.chunks.size && views.get(liveRoot) === mounted) {
          if (keepPlaying) { mounted.idle = true; return; }
          mounted.destroy(); views.delete(liveRoot);
        }
      };
      mounts.set(element, cleanup);
      own = cleanup;
    };
    runUpdate = update;
    child.register(hub.subscribe(() => { void update().catch((error: unknown) => console.error("EvoWiki: reading annotations failed", error)); }));
    await update();
  };
  /** The plugin is unloaded: Obsidian keeps the pages it has drawn, so what stands on them goes here. */
  const dispose = (): void => { disposed = true; for (const view of [...open]) view.destroy(); };
  return Object.assign(process, { dispose });
}
