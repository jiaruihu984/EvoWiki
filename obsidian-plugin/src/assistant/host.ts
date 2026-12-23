/**
 * The Obsidian side of the reading-assistant panel: which note is active, when it changes, and Markdown rendering.
 * Reads only (the active file's cached text and frontmatter); nothing here sends anything. No app API is touched at
 * construction: listeners exist only between onActiveChange and its returned unsubscribe.
 */
import { type App, type Component, TFile } from "obsidian";
import { finishMath, renderMarkdown } from "../ui/render-markdown";
import { readConceptId } from "../concept/mapping";
import { isInternalPath } from "../notes/note-format";
import { isSupportedName } from "../wiki/sources/sources-copy";
import { openEvoWikiSettings } from "../wiki/wiring";
import type { ActiveNote } from "./session-store";
import type { Source } from "./types";
import { renderMarkdownSafely } from "./safe-markdown";
import { resolveActiveNote } from "./target";

export interface AssistantHost {
  activeNote(): Promise<ActiveNote>;
  onActiveChange(cb: () => void): () => void;
  /** owner = the view (MarkdownRenderer needs a Component); the view binds it into RenderHooks.renderMarkdown(el, md). */
  /** waitMs: how long to wait for the renderer before sanitizing what is there (a streamed answer waits less). */
  renderMarkdown(el: HTMLElement, md: string, owner: Component, waitMs?: number): Promise<void>;
  conceptName(id: string): string;
  /** A source chip in an answer: a wiki page (page_id) opens in the wiki, an http(s) url in the browser. */
  openSource?(src: Source): void;
  openSettings?(): void;
  openKeySetup?(): void;
  openPageModel?(): void;
  openVisionModel?(): void;
  /** 「帮我复习」's card in the chat: 今天's review round as it stands now (main.ts); `owner` owns its rendered Markdown. */
  reviewCard?(owner: Component): HTMLElement;
  reviewLive?(): boolean;
  /** A materials draft card: the page in review mode, at its first mark. */
  openRevise?(pageId: string, actionId?: string): void;
  /** Mounts an interactive EvoUI visual preview card in chat outside Markdown (returns dispose cleanup). */
  mountVisual?(el: HTMLElement, blockJson: string): () => void;
  /**
   * A file dragged in from Obsidian's file explorer: the drop's text (an obsidian:// link or a vault path), read through
   * the vault (reads only). A File when it reads; "unreadable" for an obsidian:// link that does not (or not a kind the
   * backend reads); null when the text is no vault reference at all (nothing happens).
   */
  readDropped?(text: string): Promise<File | "unreadable" | null>;
}

/** A file read from the vault has no MIME type; an image gets one from its extension (so the card shows its thumbnail). */
const IMAGE_MIME: Readonly<Record<string, string>> = {
  png: "image/png", jpg: "image/jpeg", jpeg: "image/jpeg", gif: "image/gif", webp: "image/webp", bmp: "image/bmp",
};

/** The vault path a drop's text names: an obsidian://open?...&file=<path> link, else the text's first line. */
export function droppedVaultPath(text: string): { path: string; link: boolean } | null {
  const line = text.split(/\r?\n/).map((l) => l.trim()).find((l) => l !== "");
  if (line === undefined) return null;
  if (/^obsidian:\/\//i.test(line)) {
    try {
      const path = new URL(line).searchParams.get("file");
      return { path: path ?? "", link: true };
    } catch { return { path: "", link: true }; }
  }
  return /^(https?|file):/i.test(line) ? null : { path: line, link: false };
}

export function createObsidianHost(app: App, conceptName: (id: string) => string, openPage?: (pageId: string) => void,
  openRevise?: (pageId: string, actionId?: string) => void): AssistantHost {
  return {
    ...(openRevise ? { openRevise } : {}),
    async activeNote() {
      const f = app.workspace.getActiveFile();
      const text = f && f.extension === "md" && !isInternalPath(f.path) ? await app.vault.cachedRead(f) : null;
      const conceptId = f ? readConceptId(app.metadataCache.getFileCache(f)?.frontmatter) : null;
      return resolveActiveNote(f, conceptId, text);
    },
    onActiveChange(cb) {
      const opened = app.workspace.on("file-open", () => cb());
      const leaf = app.workspace.on("active-leaf-change", () => cb());
      const changed = app.metadataCache.on("changed", (file: TFile) => {
        if (file.path === app.workspace.getActiveFile()?.path) cb();
      });
      return () => { app.workspace.offref(opened); app.workspace.offref(leaf); app.metadataCache.offref(changed); };
    },
    // Remote media (images, frames, audio/video) never load: see safe-markdown.ts.
    renderMarkdown(el, md, owner, waitMs) { return renderMarkdownSafely((m, into) => renderMarkdown(app, m, into, owner), el, md, waitMs).then(() => finishMath(el)); },
    conceptName,
    async readDropped(text) {
      const ref = droppedVaultPath(text);
      if (ref === null) return null;
      const f = ref.path === "" ? null
        : (app.vault.getAbstractFileByPath(ref.path) ?? app.metadataCache.getFirstLinkpathDest(ref.path, ""));
      if (!(f instanceof TFile)) return ref.link ? "unreadable" : null;
      if (!isSupportedName(f.name)) return "unreadable";
      try { return new File([await app.vault.readBinary(f)], f.name, { type: IMAGE_MIME[f.extension.toLowerCase()] ?? "" }); } catch { return "unreadable"; }
    },
    openSettings() { openEvoWikiSettings(app, "usage-limit"); },
    openKeySetup() { openEvoWikiSettings(app, "api-keys"); },
    openPageModel() { openEvoWikiSettings(app, "page-model"); },
    openVisionModel() { openEvoWikiSettings(app, "vision-model"); },
    openSource(src) {
      const pageId = src.page_id ?? "";
      const url = src.url ?? "";
      if (pageId !== "" && openPage) openPage(pageId);
      else if (/^https?:\/\//i.test(url)) window.open(url, "_blank", "noopener");
    },
  };
}
