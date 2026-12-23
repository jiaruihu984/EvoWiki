/** The plugin's workspace events: every window's document, the selection quote, following the active note, hand-edit watch, note headers, Bot pulls. */
import { ReadingReporter } from "../wiki/reading-reporter";
import { ItemView, MarkdownView, TFile, type WorkspaceLeaf } from "obsidian";
import { quoteFor, resolveActiveNote } from "../assistant/target";
import { readConceptId } from "../concept/mapping";
import { modelText } from "../model-section";
import { headingAt, readingSelection } from "../selection-ask";
import { quoteArtifactId } from "../assistant/quote-artifact";
import type { Quote } from "../assistant/turn";
import { ewNotice } from "../ui/ew-notice";
import { isWikiNote, pageToFollow } from "../wiki/follow-note";
import { exclusiveBusy } from "../wiki/state";
import { FM_KEYS } from "../wiki/note/format";
import { watchReviseBar } from "../wiki/revise/overlay";
import { applyHeader, type HeaderHooks, type HeaderInfo, headerInfo, watchHeader } from "../wiki/note-page/header";
import { wikiNotesFolder } from "../wiki/wiring";
import { LEAVE_DELAY_MS, BOT_FOCUS_MIN_MS, BOT_POLL_MS } from "./shared";
import type { PluginHost } from "./host";
import { ASSISTANT_COPY } from "../assistant/copy";
import { TICK_MS as READING_TICK_MS } from "../wiki/reading-reporter";
import { LearnView } from "../wiki/learn/learn-view";

const READING_RETRY_MS = 100, READING_TRIES = 50;

export class WorkspaceEvents {
  /** the note page header (h1 + 目标 / 更新于) watched per open Markdown view. */
  private readonly headerWatch = new Map<MarkdownView, () => void>();
  /** The 用资料改这一页 bar of each open Markdown view (review mode), stopped with its header watch. */
  private readonly barWatch = new Map<MarkdownView, () => void>();
  /** The note each watched view showed when its bar was set up: a tab that opens another note gets a fresh watch. */
  private readonly barPath = new WeakMap<MarkdownView, string | null>();
  /** The page note each tab was last switched to Reading view for (readWikiPage). */
  private readonly readIn = new WeakMap<WorkspaceLeaf, string>();
  /** When the window-focus Bot refresh last ran (throttle). */
  private botFocusAt = 0;
  /** B5 reading time of wiki notes (sent only for the real wiki, online and configured, isolated per server + user). */
  readonly reading = new ReadingReporter({
    now: () => Date.now(),
    currentPage: () => this.activeWikiPageId(),
    attentive: () => activeDocument.visibilityState === "visible" && activeDocument.hasFocus(),
    canSend: () => this.host.wiki !== null && !this.host.wikiDemo && this.host.wiki.canReportReading(),
    send: (id, entries) => (this.host.wiki === null || this.host.wikiDemo ? Promise.reject(new Error("no wiki")) : this.host.wiki.reportReading(id, entries)),
    newBatchId: () => `rd-${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 10)}`,
    accountKey: () => {
      const s = this.host.data?.settings;
      return s && s.serverUrl !== "" && s.userId !== "" ? JSON.stringify([s.serverUrl, s.userId]) : null;
    },
    accountGen: () => this.host.settingsSide?.currentAccountGen?.() ?? 0,
  });
  /** The note header's 停止 / 重新写: the wiki controller's stop and restart. */
  private readonly headerHooks: HeaderHooks = {
    stop: (pageId) => this.host.wikiHost.wikiController().stopPage(pageId),
    restart: (pageId) => { void this.host.wikiHost.wikiController().restart(pageId); },
  };

  constructor(private readonly host: PluginHost) {}

  /** Unload: the last reading batch goes, best effort. */
  flushReading(): void { void this.reading.flush(); }

  /** Unload: every note header and 用资料改这一页 bar watch stops (the headers are taken off). */
  stopNoteWatches(): void {
    for (const [v, stop] of this.headerWatch) { stop(); applyHeader(v.containerEl, null); }
    this.headerWatch.clear();
    for (const stop of this.barWatch.values()) stop();
    this.barWatch.clear();
  }

  /** The active note's selection as the chat's live quote. */
  /**
   * Runs `setup` for the main window's document and for every popout window's (now and as they open): a listener or a
   * body variable put only on `activeDocument` never reaches a popout, whose Document is another realm. `setup` returns
   * its undo, called when that window closes or the plugin unloads.
   */
  eachWindowDocument(setup: (doc: Document) => (() => void) | void): void {
    const undo = new Map<Document, () => void>();
    const open = (win: Window): void => {
      const doc = win.document;
      if (undo.has(doc)) return;
      undo.set(doc, setup(doc) ?? (() => undefined));
    };
    const close = (win: Window): void => { const off = undo.get(win.document); undo.delete(win.document); off?.(); };
    open(window);
    const workspace = this.host.app.workspace;
    workspace.onLayoutReady(() => {
      workspace.iterateAllLeaves((leaf) => { const win = leaf.view.containerEl.ownerDocument.defaultView; if (win !== null && win !== window) open(win); });
    });
    this.host.registerEvent(workspace.on("window-open", (_w, win) => { open(win); }));
    this.host.registerEvent(workspace.on("window-close", (_w, win) => { close(win); }));
    this.host.register(() => { for (const off of undo.values()) off(); undo.clear(); });
  }

  private selectionToChat(): void {
    const view = this.host.app.workspace.getActiveViewOfType(MarkdownView);
    if (view === null || view.file === null || !this.host.data.settings.allowSelectionContext) return;
    // A view being torn down (or not yet set up) has no editor; a late selectionchange then has nothing to quote.
    if (!(view.editor as typeof view.editor | undefined)) return;
    // Reading view (how a page note opens) has its own text; the editor's selection is not on screen there.
    const read = view.getMode() === "preview" ? readingSelection(view.contentEl, view.contentEl.ownerDocument.getSelection()) : null;
    if (view.getMode() === "preview" && read === null) return;            // the selection is outside the note
    const sel = read?.text ?? view.editor.getSelection();
    if (sel.trim() === "") { this.host.assistant.selectionChanged(null); return; }
    const target = resolveActiveNote(view.file, readConceptId(this.frontmatter(view.file)), view.editor.getValue());
    if (target.kind !== "page" && target.kind !== "note") { this.host.assistant.selectionChanged(null); return; }
    const r = quoteFor(sel, read !== null ? read.heading
      : headingAt(this.host.app.metadataCache.getFileCache(view.file)?.headings, view.editor.getCursor("from").line));
    // too long for a quote: the menu's 问陪读助手 sends it as an attachment
    this.host.assistant.selectionChanged(r.ok ? this.quoteWithArtifact(r.quote, target.kind === "page" ? target.pageId : null) : null);
  }

  /** The quote with the artifact id of the section it came from, read from the page as last rendered (nothing when unknown). */
  quoteWithArtifact(q: Quote, pageId: string | null): Quote {
    if (pageId === null) return q;
    const p = this.host.wiki?.state.page;
    const id = quoteArtifactId(p?.kind === "open" ? p.page : null, pageId, q.heading);
    return id === null ? q : { ...q, artifactId: id };
  }

  markSeen(): void {
    if (this.host.fixture !== null) return;
    void this.host.client.seen().catch((e: unknown) => { console.warn("EvoWiki: could not report the window in front", e); });
  }

  private botTick(): void {
    if (this.host.wiki === null || this.host.wikiDemo) return;
    void this.host.wiki.refreshToday(true).catch((e: unknown) => { console.warn("EvoWiki: Bot refresh failed", e); });
  }

  /** The page id of the active note when it is an EvoWiki page note (in the wiki notes folder, with evowiki_page_id), else null. */
  activeWikiPageId(): string | null {
    const f = this.host.app.workspace.getActiveFile();
    if (!f || f.extension !== "md") return null;
    const raw: unknown = (this.frontmatter(f) as Record<string, unknown> | undefined)?.evowiki_page_id;
    const note = { path: f.path, pageId: typeof raw === "string" ? raw : null };
    return isWikiNote(note, wikiNotesFolder(this.host.data.settings)) ? note.pageId : null;
  }

  /**
   * An EvoWiki page note opens in Reading view every time a tab goes to it (讲课, 要点 and the page's controls live there;
   * Obsidian opens it in its own default mode). While the tab stays on the note, the mode he chose (Ctrl+E) is kept.
   */
  private readWikiPage(f: TFile | null): void {
    const view = this.host.app.workspace.getActiveViewOfType(ItemView);
    if (view === null) return;
    const leaf = view.leaf;
    const raw: unknown = f?.extension === "md" ? (this.frontmatter(f) as Record<string, unknown> | undefined)?.evowiki_page_id : undefined;
    if (f === null || typeof raw !== "string" || !(view instanceof MarkdownView) || view.file !== f) { this.readIn.delete(leaf); return; }
    if (this.readIn.get(leaf) === f.path) return;
    this.readIn.set(leaf, f.path);
    if (view.getMode() !== "source") return;
    void this.toReading(view, f).catch((e: unknown) => console.warn("EvoWiki: could not show the note in Reading view", e));
  }

  private readActivePage(): void {
    const f = this.host.app.workspace.getActiveViewOfType(MarkdownView)?.file;
    if (f) this.readWikiPage(f);
  }

  /** Obsidian drops a mode change made while the tab is still opening the note (file-open comes before the opening ends, longer
   *  for a long page): asked again until it holds, a few seconds at most, or until the tab shows something else. */
  private async toReading(view: MarkdownView, f: TFile): Promise<void> {
    const leaf = view.leaf;
    for (let i = 0; i < READING_TRIES; i++) {
      const state = leaf.getViewState();
      await leaf.setViewState({ ...state, state: { ...state.state, mode: "preview" } });
      if (view.getMode() !== "source" || leaf.view !== view || view.file !== f) return;
      await new Promise((r) => window.setTimeout(r, READING_RETRY_MS));
      if (view.getMode() !== "source" || leaf.view !== view || view.file !== f) return;
    }
  }

  /** The wiki note left unfollowed (demo open, or a write running), if it is still the latest one: followed now. */
  followPending(): void {
    const f = this.host.pendingFollow;
    if (f === null) return;
    this.host.pendingFollow = null;
    this.followWikiNote(f);
  }

  /**
   * The wiki follows the active EvoWiki note: only when the active file really changed, a note in the wiki notes folder
   * whose evowiki_page_id is not the page the real controller shows loads that page (followPage: same GET + sync as a
   * click in the catalog, but the tab stays and no note is opened). The real controller is built if needed; never in
   * demo mode; the wiki view is not opened. Decision: follow-note.ts.
   * A wiki note is marked as seen (lastActivePath) only when it was followed or needs no follow: one that became active
   * during the demo or while a write ran is followed later (the write ending, or 打开个人 Wiki / closing the demo).
   */
  followWikiNote(f: TFile | null): void {
    const path = f?.path ?? null;
    this.host.pendingFollow = null; // a newer note event: an older unfollowed note is no longer the one to follow
    if (path === this.host.lastActivePath) return;
    if (f === null || f.extension !== "md") { this.host.lastActivePath = path; return; }
    const raw: unknown = (this.frontmatter(f) as Record<string, unknown> | undefined)?.evowiki_page_id;
    const note = { path: f.path, pageId: typeof raw === "string" ? raw : null };
    const folder = wikiNotesFolder(this.host.data.settings);
    if (!isWikiNote(note, folder)) { this.host.lastActivePath = path; return; }
    if (this.host.wikiDemo) { this.host.pendingFollow = f; return; }
    const c = this.host.wikiHost.wikiController();
    if (exclusiveBusy(c.state)) { this.host.pendingFollow = f; return; }
    this.host.lastActivePath = path;
    const id = pageToFollow(note, folder, c.state);
    if (id !== null) void c.followPage(id);
  }

  /**
   * Hand edit, trigger 2: when the active file moves away from an EvoWiki note (a note in the wiki notes
   * folder with evowiki_page_id), the real controller checks that note for an edit LEAVE_DELAY_MS later (Obsidian saves
   * the editor shortly after typing stops). Coming back to it before then cancels that. Focus moving to the sidebar is
   * no file change, so no leave. Never in demo mode; the report itself is gated and deduped by the controller.
   */
  private watchNoteEdits(f: TFile | null): void {
    const path = f?.path ?? null;
    const prev = this.host.editWatch;
    if (prev !== null && prev.path === path) return;
    if (path !== null) {
      const due = this.host.leaveTimers.get(path);
      if (due !== undefined) { window.clearTimeout(due); this.host.leaveTimers.delete(path); }
    }
    this.host.editWatch = null;
    if (f !== null && f.extension === "md") {
      const raw: unknown = (this.frontmatter(f) as Record<string, unknown> | undefined)?.evowiki_page_id;
      const note = { path: f.path, pageId: typeof raw === "string" ? raw : null };
      if (isWikiNote(note, wikiNotesFolder(this.host.data.settings))) this.host.editWatch = { path: note.path, pageId: note.pageId };
    }
    if (prev === null) return;
    const old = this.host.leaveTimers.get(prev.path);
    if (old !== undefined) window.clearTimeout(old);
    this.host.leaveTimers.set(prev.path, window.setTimeout(() => {
      this.host.leaveTimers.delete(prev.path);
      if (!this.host.wikiDemo) void this.host.wikiHost.wikiController().noteLeft(prev.path, prev.pageId);
    }, LEAVE_DELAY_MS));
  }

  /** every open Markdown view gets (or loses) the note page header; views that closed stop being watched. */
  refreshNoteHeaders(): void {
    const seen = new Set<MarkdownView>();
    const hooks: HeaderHooks = this.host.fixture === null ? { ...this.headerHooks,
      switchModel: () => { void this.host.settingsSide.openSettings("page-model").catch(() => ewNotice(modelText("openFailed"))); },
    } : this.headerHooks;
    for (const leaf of this.host.app.workspace.getLeavesOfType("markdown")) {
      const v = leaf.view;
      if (!(v instanceof MarkdownView)) continue;
      seen.add(v);
      const info = (): HeaderInfo | null => {
        const f = v.file, i = f ? headerInfo(this.frontmatter(f), f.basename) : null;
        if (i === null || this.host.wiki === null || this.host.wikiDemo) return i;
        const run = this.host.wiki.writeRun(i.pageId);
        const progress = this.host.wiki.noteWriteProgress(i.pageId);
        const page = this.host.wiki.state.page;
        const loaded = page.kind === "open" && page.page.page_id === i.pageId;
        return { ...i, run: run ?? (loaded ? undefined : i.run),
          failure: loaded ? page.page.write?.failure : null,
          writing: run === "writing" || progress !== undefined || (!loaded && i.writing), progress };
      };
      if (this.headerWatch.has(v)) applyHeader(v.containerEl, info(), hooks);
      else this.headerWatch.set(v, watchHeader(v.containerEl, info, hooks));
      const shown = v.file?.path ?? null;
      if (this.barWatch.has(v) && this.barPath.get(v) !== shown) { this.barWatch.get(v)!(); this.barWatch.delete(v); }
      if (!this.barWatch.has(v)) {
        this.barPath.set(v, shown);
        this.barWatch.set(v, watchReviseBar(v.containerEl, () => {
          const f = v.file;
          const id = f ? (this.frontmatter(f) as Record<string, unknown> | undefined)?.[FM_KEYS.pageId] : undefined;
          return typeof id === "string" && id !== "" ? id : null;
        }, this.host.checkHub, () => (v.file ? v.getViewData() : null)));
      }
    }
    for (const [v, stop] of this.headerWatch) if (!seen.has(v)) { stop(); this.headerWatch.delete(v); }
    for (const [v, stop] of this.barWatch) if (!seen.has(v)) { stop(); this.barWatch.delete(v); }
  }

  frontmatter(f: TFile): unknown { return this.host.app.metadataCache.getFileCache(f)?.frontmatter; }

  /** Obsidian's `css-change` (the theme switched); returns the unsubscribe. */
  onCssChange(fn: () => void): () => void {
    const ref = this.host.app.workspace.on("css-change", fn);
    return () => { this.host.app.workspace.offref(ref); };
  }

  /** onload: 问陪读助手 in the editor menu and the selection as the chat's live quote. */
  registerSelectionAsk(): void {
    // Reading assistant (F3o): an explicit click only. The selection becomes a quote shown above the composer and is
    // sent only when the user clicks 问. Offered on the active note's own editor, for a concept-linked or personal-wiki note.
    // The wiki sidebar opens on its 助手 tab first, so the quote's focus lands in a visible input.
    this.host.registerEvent(this.host.app.workspace.on("editor-menu", (menu, editor, info) => {
      const file = info.file;
      const { allowSelectionContext, serverUrl, userId } = this.host.data.settings;
      if (!file || !allowSelectionContext || serverUrl === "" || userId === "" || file.path !== this.host.app.workspace.getActiveFile()?.path) return;
      const sel = editor.getSelection();
      if (sel.trim() === "") return;
      const target = resolveActiveNote(file, readConceptId(this.frontmatter(file)), editor.getValue());
      if (target.kind !== "page" && target.kind !== "note") return;
      menu.addItem((i) => i.setTitle(ASSISTANT_COPY.menuAsk).setIcon("messages-square").onClick(() => {
        const r = quoteFor(sel, headingAt(this.host.app.metadataCache.getFileCache(file)?.headings, editor.getCursor("from").line));
        if (!r.ok && r.reason === "blank") return;
        const attach = (): void => {
          if (r.ok) { this.host.assistant.attachQuote(target, this.quoteWithArtifact(r.quote, target.kind === "page" ? target.pageId : null)); return; }
          // too long for a quote: it goes along as a text attachment (never refused, never cut)
          void this.host.assistant.attachTextFile(target, sel).then((ok) => { if (!ok) ewNotice(ASSISTANT_COPY.quoteTooLong); });
        };
        void this.host.viewOpeners.openAssistant().then(attach, (e: unknown) => { console.warn("EvoWiki: could not open the 助手 tab", e); attach(); });
      }));
    }));

    // What is selected in the note is what he means by 这句: the composer shows it as the quote (× takes it off); 问 sends it. Focus in the sidebar keeps it.
    let selectionTimer: number | null = null;
    this.eachWindowDocument((doc) => {
      const win = doc.defaultView ?? window;
      const onSelection = (): void => {
        if (selectionTimer !== null) win.clearTimeout(selectionTimer);
        selectionTimer = win.setTimeout(() => { selectionTimer = null; this.selectionToChat(); }, 120);
      };
      doc.addEventListener("selectionchange", onSelection);
      return () => { doc.removeEventListener("selectionchange", onSelection); };
    });
  }

  /** onload: the workspace events (following notes, hand-edit watch, headers, reading time, Bot pulls). */
  registerEvents(): void {
    this.host.registerEvent(this.host.app.workspace.on("file-open", (f) => {
      this.readWikiPage(f);
      this.followWikiNote(f); this.watchNoteEdits(f); this.host.noteActivation.fileOpened(f?.path ?? null, f?.extension ?? null);
    }));
    // A switch to another note's tab: the wiki follows it too. Focus coming back to the same note (from the sidebar or any
    // other view) is not a change, and followWikiNote ignores it.
    this.host.registerEvent(this.host.app.workspace.on("active-leaf-change", (leaf) => {
      if (leaf?.view instanceof MarkdownView) {
        this.followWikiNote(leaf.view.file); this.watchNoteEdits(leaf.view.file); this.host.noteActivation.markdownLeafActive(leaf, leaf.view.file?.path ?? null);
      } else if (leaf?.getRoot?.() === this.host.app.workspace.rootSplit) {
        this.watchNoteEdits(null);     // another tab in the main area (学点新的): he left the note; a side panel is not leaving
      }
    }));
    // The note being edited moved (a page's note goes to its goal's folder as its write ends): the watch follows it, or leaving
    // it looks for the old path, finds no note there and sends nothing.
    this.host.registerEvent(this.host.app.vault.on("rename", (f, old) => {
      if (this.host.editWatch?.path === old) this.host.editWatch = { ...this.host.editWatch, path: f.path };
    }));
    // A note opened as it is created (the first section of a page) has no frontmatter in the cache yet: it is watched once it has.
    this.host.registerEvent(this.host.app.metadataCache.on("changed", (f) => {
      if (this.host.editWatch === null && f === this.host.app.workspace.getActiveViewOfType(MarkdownView)?.file) this.watchNoteEdits(f);
    }));
    // The note page header (title + 目标 / 更新于) in place of Obsidian's inline title and properties.
    const headers = (): void => this.refreshNoteHeaders();
    this.host.registerEvent(this.host.app.workspace.on("layout-change", headers));
    // The same note in a second tab: the active file did not change, so Obsidian sends no file-open for it.
    this.host.registerEvent(this.host.app.workspace.on("active-leaf-change", () => this.readActivePage()));
    this.host.registerEvent(this.host.app.workspace.on("layout-change", () => this.readActivePage()));
    this.host.registerEvent(this.host.app.workspace.on("file-open", headers));
    this.host.registerEvent(this.host.app.workspace.on("active-leaf-change", headers));
    // A tab that now shows another note ends a lecture still playing over the old one (reading/post-processor.ts).
    this.host.registerEvent(this.host.app.workspace.on("file-open", () => this.host.checkHub.fileChanged()));
    this.host.registerEvent(this.host.app.workspace.on("layout-change", () => this.host.checkHub.fileChanged()));
    this.host.registerEvent(this.host.app.metadataCache.on("changed", headers));
    this.host.app.workspace.onLayoutReady(headers);
    // the note restored on start opens no file-open: its hand edits are watched from here
    this.host.app.workspace.onLayoutReady(() => {
      const f = this.host.app.workspace.getActiveFile();
      this.readWikiPage(f); this.watchNoteEdits(f);
    });
    // A page just written is opened before Obsidian has read its properties.
    this.host.registerEvent(this.host.app.metadataCache.on("changed", (f) => {
      if (f === this.host.app.workspace.getActiveViewOfType(MarkdownView)?.file) this.readWikiPage(f);
    }));
    // The Bot pull: every 5 minutes and when the window regains focus (opening 今天 refreshes in setTab).
    this.host.registerInterval(window.setInterval(() => this.botTick(), BOT_POLL_MS));
    // B5 reading time: active reading of a wiki note is counted every few seconds and sent in batches (ReadingReporter).
    this.host.registerInterval(window.setInterval(() => this.reading.tick(), READING_TICK_MS));
    for (const ev of ["keydown", "mousedown", "mousemove", "wheel", "touchstart"] as const) {
      this.eachWindowDocument((doc) => {
        const onActivity = (): void => { this.reading.activity(); };
        doc.addEventListener(ev, onActivity, { passive: true, capture: true });
        return () => { doc.removeEventListener(ev, onActivity, { capture: true }); };
      });
    }
    this.host.registerDomEvent(window, "blur", () => { void this.reading.flush(); });
    this.host.registerEvent(this.host.app.workspace.on("active-leaf-change", () => { void this.reading.flush(); }));
    // Opening a goal shows its conversation (the last note stays the active file, so the panel alone would show that note's); a note follows again.
    let onLearn = false;
    this.host.registerEvent(this.host.app.workspace.on("active-leaf-change", (leaf) => {
      const v = leaf?.view;
      if (v instanceof LearnView) {
        onLearn = true;
        const id = v.shownRunId;
        if (id !== null) this.host.assistant.showGoalChat(id);
      } else if (v instanceof MarkdownView && onLearn) {
        onLearn = false;
        this.host.assistant.followNotes();
      }
    }));
    this.host.registerDomEvent(window, "focus", () => {
      if (this.host.wiki && !this.host.wikiDemo) void this.host.wiki.refreshAccountLanguage().catch(() => undefined);
      if (this.host.conn.state === "offline") void this.host.settingsSide.reconnect().catch(() => undefined);
      const now = Date.now();
      if (now - this.botFocusAt < BOT_FOCUS_MIN_MS) return;
      this.botFocusAt = now;
      this.markSeen();
      this.botTick();
    });
  }
}
