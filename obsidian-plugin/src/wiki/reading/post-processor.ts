import { MarkdownRenderChild, type Component, type MarkdownPostProcessorContext } from "obsidian";
import { NameBook } from "../names";
import { toWikiNoteInput } from "../note-input";
import { noteBlock, normalizeBody, parseWikiFile, renderWikiBody, sectionLines, wikiBodyLayout, WIKI_START } from "../note/format";
import type { WikiState } from "../state";
import type { PageOut } from "../schema";
import { createLectureView, type LectureSection } from "../lecture/player";
import { anchorKeys, clearAnchors, matchPositions, resolveRenderedTargets, type RenderedKey } from "./anchors";
import { createPointsView, type PointsView } from "./points";

export interface ReadingHub {
  readonly current: { readonly state: WikiState; prepareLecture?(pageId: string, sid: string): Promise<void> } | null;
  subscribe(fn: () => void): () => void;
  owns?(path: string | null): boolean;
  page?(pageId: string): Extract<WikiState["page"], { kind: "open" }> | null;
}
export type ReadingRender = (md: string, into: HTMLElement, owner: Component) => Promise<void>;
const normalized = (s: string): string => s.replace(/^(?:>[ \t]?)+/gm, "").replace(/\s+/gu, " ").trim();

/** Registration belongs with the existing Reading-view processors in main.ts. */
export function readingPostProcessor(hub: ReadingHub, render: ReadingRender) {
  /** `line`: the chunk's first source line, its place in reading order (offscreen chunks are detached). */
  type Chunk = { sectionIds: Set<string>; targets: Map<string, HTMLElement[]>; line: number };
  interface View {
    view: PointsView; lecture: ReturnType<typeof createLectureView>;
    chunks: Map<HTMLElement, Chunk>; page: PageOut; pageVersion: string;
    mountControls(): void;
    destroy(): void;
  }
  const views = new WeakMap<HTMLElement, View>();
  const claims = new WeakMap<HTMLElement, number>();
  // The one mounted annotation set per element, whichever duplicate processor run mounted it.
  const mounts = new WeakMap<HTMLElement, (remount?: boolean) => void>();
  const lectureSections = (entry: View): LectureSection[] => entry.page.sections.map((s) => {
    const chunks = [...entry.chunks].filter(([, chunk]) => chunk.sectionIds.has(s.id)).sort(([, a], [, b]) => a.line - b.line);
    const targets = new Map<string, HTMLElement[]>();
    for (const [, chunk] of chunks) for (const [id, elements] of chunk.targets) targets.set(id, [...(targets.get(id) ?? []), ...elements]);
    const needsKeys = s.body.trim() !== "" && !s.keys.length && !s.lecture_beats.length;
    return { id: s.id, roots: chunks.map(([block]) => block), targets, keyIds: s.keys.map((k) => k.id), folded: s.folded, beats: s.lecture_beats, needsKeys };
  });
  return async (element: HTMLElement, ctx: MarkdownPostProcessorContext): Promise<void> => {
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
    let own: (() => void) | null = null;
    let runUpdate: () => Promise<void> = async () => undefined;
    class ReadingChild extends MarkdownRenderChild {
      override onload(): void {
        void runUpdate().catch((error: unknown) => console.error("EvoWiki: reading annotations failed", error));
      }
    }
    const child = new ReadingChild(element);
    ctx.addChild(child);
    child.register(() => { active = false; if (own && mounts.get(element) === own) own(); });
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
      const nextVersion = JSON.stringify(page.sections.map((s) => [s.id, s.body, s.fingerprint, s.keys, s.lecture_beats, s.lecture_targets, s.folded]));
      if (nextVersion === version) return;
      version = nextVersion;
      const mine = (claims.get(element) ?? 0) + 1;
      claims.set(element, mine);
      // A page without keys still gets 讲课: it asks for keys of the sections it plays.
      const input = toWikiNoteInput(page, new NameBook());
      // Page-level feedback uses the controller's name book; validate only the section text suffix.
      // The note hash above independently rejects hand edits anywhere in the generated body.
      const sectionInput = { ...input, diffText: null, collapsed: false };
      const expected = normalizeBody(renderWikiBody(sectionInput));
      const actual = normalizeBody(parsed.body);
      if (!expected || !actual.endsWith(expected)) { mounts.get(element)?.(); return; }
      const sectionLine = bodyLine + actual.slice(0, actual.length - expected.length).split("\n").length - 1;
      const rendered: RenderedKey[] = [];
      const renderedBlocks: RenderedKey[] = [];
      const targetKinds = new Map<string, string>();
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
        for (const key of [...section.keys, ...section.lecture_targets]) {
          const quote = normalized(noteBlock(key.quote, page.sources));
          const position = matchPositions(raw, quote)[key.occurrence];
          if (position === undefined) continue;
          const target = starts[0]! + position - chunkAt;
          const occurrences = matchPositions(chunk, quote);
          const occurrence = occurrences.indexOf(target);
          if (occurrence < 0) continue;
          const into = element.ownerDocument.createElement("div");
          await render(noteBlock(key.quote, page.sources), into, child);
          const renderedTarget = { id: key.id, rendered: into, occurrence, expectedMatches: occurrences.length };
          if ("kind" in key && typeof key.kind === "string") { renderedBlocks.push(renderedTarget); targetKinds.set(key.id, key.kind); }
          else rendered.push(renderedTarget);
        }
      }
      if (!active || claims.get(element) !== mine) return;
      const liveRoot = findRoot();
      if (!liveRoot) { version = ""; mounts.get(element)?.(); return; }
      // The old annotations stay until the new ones are ready, so the page view (and a 准备中 lecture) is kept.
      mounts.get(element)?.(true);
      clearAnchors(element);
      const anchored = anchorKeys(element, rendered);
      const targets = new Map<string, HTMLElement[]>();
      for (const id of anchored) targets.set(id, [...element.querySelectorAll<HTMLElement>(".evowiki-key")].filter((e) => e.dataset.keyId === id));
      const selectors: Record<string, string> = {
        heading: "h1,h2,h3,h4,h5,h6", math: ".ew-math,.math-block,mjx-container[display='true']",
        figure: "figure,.internal-embed,.evowiki-embed,img,svg,iframe",
        definition: ".callout[data-callout='definition'],.callout[data-callout='theorem'],.callout[data-callout='lemma'],.callout[data-callout='proposition'],.callout[data-callout='corollary'],.callout[data-callout='axiom']",
      };
      for (const [id, elements] of resolveRenderedTargets(element, renderedBlocks)) {
        const selector = selectors[targetKinds.get(id)!];
        if (!selector) continue;
        const blocks = [...new Set(elements.flatMap((e) => {
          const block = (targetKinds.get(id) === "figure" ? e.closest<HTMLElement>("figure") : null) ?? e.closest<HTMLElement>(selector);
          return block && element.contains(block) ? [block] : [];
        }))];
        if (blocks.length) targets.set(id, blocks.filter((block) => !blocks.some((outer) => outer !== block && outer.contains(block))));
      }
      let entry = views.get(liveRoot);
      if (entry && entry.page.page_id !== page.page_id) { entry.destroy(); views.delete(liveRoot); entry = undefined; }
      if (!entry) {
        const view = createPointsView(element.ownerDocument);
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
        const win = element.ownerDocument.defaultView;
        const observer = win && typeof win.MutationObserver === "function"
          ? new win.MutationObserver(() => { if (!view.controls.isConnected) mountControls(); })
          : null;
        observer?.observe(liveRoot, { childList: true });
        const created: View = { view, chunks: new Map(), page, pageVersion: nextVersion,
          lecture: createLectureView(liveRoot, () => entry ? lectureSections(entry) : [], {
            prepare: async (sid) => {
              const c = hub.current;
              if (!c?.prepareLecture) throw new Error("EvoWiki 还没有连接");
              await c.prepareLecture(created.page.page_id, sid);
            },
            renderNarration: (md, into) => { void render(md, into, child).catch(() => { into.textContent = md; }); },
          }),
          mountControls,
          destroy() { observer?.disconnect(); created.lecture.destroy(); view.destroy(); } };
        entry = created;
        view.controls.append(created.lecture.controls);
        const switchView = (event: MouseEvent): void => {
          if (event.targetNode?.instanceOf(Element) && event.targetNode.closest("button")?.parentElement === view.controls) created.lecture.player.exit();
        };
        // Exit before a points toggle changes display, so its selected state wins.
        view.controls.addEventListener("click", switchView, true);
        views.set(liveRoot, entry);
      }
      const versionChanged = entry.pageVersion !== nextVersion;
      entry.page = page;
      entry.pageVersion = nextVersion;
      if (versionChanged) entry.lecture.player.exit();
      entry.chunks.set(element, { sectionIds, targets, line: info.lineStart });
      const keyed = page.sections.some((s) => sectionIds.has(s.id) && s.keys.length > 0);
      const off = entry.view.add(element, keyed);
      entry.view.setAvailable(page.sections.some((s) => s.keys.length > 0));
      entry.mountControls();
      entry.lecture.refresh();
      entry.lecture.anchored();
      const mounted = entry;
      /** `remount`: new annotations for this element follow at once, so the page view stays even if this was its last chunk. */
      const cleanup = (remount = false): void => {
        if (mounts.get(element) !== cleanup) return;
        mounts.delete(element);
        // The lecture's steps point into this element's anchors, which are about to go.
        mounted.lecture.player.exit();
        off(); clearAnchors(element); mounted.chunks.delete(element); mounted.lecture.refresh();
        if (!remount && !mounted.chunks.size && views.get(liveRoot) === mounted) { mounted.destroy(); views.delete(liveRoot); }
      };
      mounts.set(element, cleanup);
      own = cleanup;
    };
    runUpdate = update;
    child.register(hub.subscribe(() => { void update().catch((error: unknown) => console.error("EvoWiki: reading annotations failed", error)); }));
    await update();
  };
}
