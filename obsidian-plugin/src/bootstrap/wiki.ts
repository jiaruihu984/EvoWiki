/** The plugin's wiki controller: building it, resetting it on a new identity, its notes folder. */
import { TreeMarker } from "../wiki/note/tree-marker";
import { MarkdownView, type View } from "obsidian";
import { nodeStreamTransport } from "../api/transport-node-sse";
import { ASSISTANT_COPY } from "../assistant/copy";
import { sendToAssistant } from "../assistant/send-to";
import { quoteFor } from "../assistant/target";
import { noteCursor } from "../settings";
import { ewNotice } from "../ui/ew-notice";
import { safeLocalStorage } from "../ui/safe-storage";
import { WIKI_COPY } from "../wiki/copy";
import type { WikiController } from "../wiki/controller";
import { inFolder } from "../wiki/follow-note";
import { exclusiveBusy } from "../wiki/state";
import { syncWikiNote } from "../wiki/note";
import { obsidianWikiHttp } from "../wiki/transport";
import { BOT_COPY } from "../wiki/bot/bot-copy";
import { showChangeOnScreen } from "../wiki/bot/reveal-change";
import { WIKI_VIEW_TYPE } from "../wiki/wiki-view";
import { STARMAP_VIEW_TYPE } from "../wiki/graph/starmap-view";
import { LEARN_VIEW_TYPE } from "../wiki/learn/learn-view";
import { PROMPT_VIEW_TYPE } from "../wiki/prompt-view";
import { START_PAGE_VIEW_TYPE } from "../wiki/start-page-view";
import { legacyPageIds } from "../wiki/note/migrate";
import { obsidianWikiNoteVault } from "../wiki/note/sync";
import { userFolder } from "../wiki/note/user-folder";
import { makeWikiController, wikiNotesFolder } from "../wiki/wiring";
import type { PageRoundMemo } from "../wiki/controller/deps";
import type { PluginHost } from "./host";


export class WikiHost {
  /** The file tree's 「正在写」 marks (one for the plugin; removed on unload). */
  readonly treeMarker = new TreeMarker();
  /** The last write state the headers were drawn with (a controller change redraws them only when it moved). */
  private headerRunKey = "";

  constructor(private readonly host: PluginHost) {}

  /** Unload: the file tree's 「正在写」 marks go. */
  dispose(): void { this.treeMarker.dispose(); }

  /**
   * The wiki controller, built on first use. A new server or user id drops it (resetWiki, from the settings reinit), so
   * the next use builds a fresh one: nothing loaded for the old identity is shown or written for the new one.
   */
  wikiController(): WikiController {
    if (this.host.wiki === null) {
      const c = makeWikiController({
        changeCursor: noteCursor(this.host.data, () => this.host.saveData(this.host.data)),
        app: this.host.app, settings: () => this.host.data.settings, accountGen: () => this.host.settingsSide.currentAccountGen(), conn: this.host.conn, http: obsidianWikiHttp, sse: nodeStreamTransport,
        syncWikiNote, folderReady: () => this.host.folderReady, openExisting: (p, at, frame) => this.host.noteBlocks.openIfExists(p, at, frame),
        openWikiNote: () => this.host.editWatch?.path ?? null,
        assets: this.host.assets, treeMarker: this.treeMarker, decisions: this.host.draftDecisions,
        pageRoundMemo: {
          load: () => { const v = safeLocalStorage().getItem(this.pageRoundKey()); if (v === null) return null; try { return JSON.parse(v) as PageRoundMemo; } catch { return null; } },
          save: (m) => { if (m === null) safeLocalStorage().removeItem(this.pageRoundKey()); else safeLocalStorage().setItem(this.pageRoundKey(), JSON.stringify(m)); },
        },
        ...(this.host.fixture ? { fixture: { api: this.host.fixture.wiki, recommendations: this.host.fixture.recommendations } } : {}),
        showSidebar: () => { void this.host.viewOpeners.openWiki(this.host.wikiDemo); },
        sidebarShown: () => { const v: View | undefined = this.host.viewOpeners.wikiLeaf()?.view; return v?.containerEl.isShown() ?? false; },
        showStartPage: (p) => { void this.host.commandPalette.openStartPage(p); },
        ...(this.host.fixture === null ? {
          syncMemoryFiles: () => this.host.settingsSide.syncMemoryFiles(),
          openMemoryFile: (slug: string) => this.host.settingsSide.openMemoryFile(slug),
          editMemory: (edit: (content: string) => string | null) => this.host.settingsSide.editMemory(edit),
          readLegacyProfile: () => this.host.settingsSide.readLegacyProfile(),
        } : {}),
        // 查看 on a 活动记录 row (app.js showChange): the controller has switched the tab; scroll to the row, then the ants frame.
        revealChange: (key) => {
          const ws = this.host.app.workspace;
          void showChangeOnScreen({
            view: () => { const leaf = this.host.viewOpeners.wikiLeaf(); return leaf ? { leaf, root: leaf.view.containerEl } : null; },
            revealLeaf: (leaf) => ws.revealLeaf(leaf),
            reduce: () => typeof window.matchMedia === "function" && window.matchMedia("(prefers-reduced-motion: reduce)").matches,
            frame: (f) => { if (typeof window.requestAnimationFrame === "function") window.requestAnimationFrame(f); else window.setTimeout(f, 16); },
          }, key);
        },
        learnNew: (topic) => { void this.host.viewOpeners.openLearn(topic, true); },
        continueGoal: (mapId, region) => this.host.viewOpeners.continueGoal(mapId, region),
        openPrompt: (key) => { void this.host.commandPalette.openPromptEditor(key); },
        // 「⋯ → 问助手」 on a section: the same explicit-click path as the editor menu's 问陪读助手.
        // The Bot's 问助手 / chips: the 助手 tab, the text sent as a user turn (the draft is left alone).
        // With a page target the question goes into that page's conversation (assistant/send-to.ts).
        assistantSend: (text, page) => {
          const go = (): void => { void sendToAssistant(this.host.assistant, text, page, (t) => { ewNotice(BOT_COPY.askLost(t)); }); };
          void this.host.viewOpeners.openAssistant().then(go, (e: unknown) => { console.warn("EvoWiki: could not open the 助手 tab", e); go(); });
        },
        askAssistant: (pageId, title, quote, reteach) => {
          const r = quoteFor(quote.text, quote.heading, quote.kind === "wrong_answer");
          if (!r.ok && r.reason === "blank") return;
          const page = { kind: "page", pageId, title } as const;
          const attach = (): void => {
            if (r.ok && this.host.wiki?.state.review.active === true && reteach === undefined && this.host.assistant.quoteInReview(this.host.workspaceEvents.quoteWithArtifact(r.quote, pageId))) return;
            if (r.ok) { this.host.assistant.attachQuote(page, this.host.workspaceEvents.quoteWithArtifact(r.quote, pageId), reteach); return; }
            void this.host.assistant.attachTextFile(page, quote.text).then((ok) => { if (!ok) ewNotice(ASSISTANT_COPY.quoteTooLong); });
          };
          void this.host.viewOpeners.openAssistant().then(attach, (e: unknown) => { console.warn("EvoWiki: could not open the 助手 tab", e); attach(); });
        },
        // 读完了's 内容太简单 / 理解有困难: a new conversation on the page, the tap sent as the learner's message.
        assistantSendFresh: (pageId, title, text) => {
          const page = { kind: "page", pageId, title } as const;
          const go = (): void => { void this.host.assistant.sendIn(page, text); };
          void this.host.viewOpeners.openAssistant().then(go, (e: unknown) => { console.warn("EvoWiki: could not open the 助手 tab", e); go(); });
        },
      }, this.host.wikiDemo);
      this.host.wiki = c;
      this.host.writesRelay.use(c.writesFeed());
      // The chat's review card is the same round: it follows when the round moves.
      let round: unknown[] = [];
      c.subscribe(() => {
        const s = c.state, r = s.review;
        const now = [r.today, r.results, r.revealed, r.seen, r.confirmResults, r.note, r.active, r.finished, r.pageRoundDone, s.followups, s.busy, s.conn, s.configured];
        if (this.host.wiki === c && now.some((v, i) => v !== round[i])) { round = now; this.host.assistant.reviewChanged(); }
      });
      // After the vault layout is ready: before that the vault may not be indexed, and no file would be found.
      if (!this.host.wikiDemo && this.host.fixture === null) this.host.app.workspace.onLayoutReady(() => {
        if (this.host.wiki !== c) return;
        c.startWritesWatcher();
        void this.migrateWikiFiles(c);
      });
      // A note that became active while a write ran was not followed then: follow it once the write is over.
      if (!this.host.wikiDemo) c.subscribe(() => { if (this.host.wiki === c && !exclusiveBusy(c.state)) this.host.workspaceEvents.followPending(); });
      // A page read can restore a terminal result even when the live writes list is empty.
      if (!this.host.wikiDemo) {
        this.host.register(c.onWritesChanged(() => { if (this.host.wiki === c) this.host.workspaceEvents.refreshNoteHeaders(); }));
        c.subscribe(() => {
          const pageId = c.writingPage();
          const page = c.state.page;
          const key = JSON.stringify([pageId, c.state.stopped?.pageId, page.kind === "open" && [page.page.page_id, page.page.write]]);
          if (this.host.wiki !== c) return;
          if (key === this.headerRunKey) return;
          this.headerRunKey = key;
          this.host.workspaceEvents.refreshNoteHeaders();
        });
      }
    }
    this.host.checkHub.set(this.host.wikiDemo ? null : this.host.wiki);
    return this.host.wiki;
  }

  /**
   * Once per vault: notes still named 「X（i-n）」 are moved to their page's title and folder (the reconcile pass of those
   * pages). The flag is set only when every one of those pages was read and moved; otherwise (server unreachable, a move
   * that failed) it stays off and the next load tries again.
   */
  private async migrateWikiFiles(c: WikiController): Promise<void> {
    if (this.host.data.wikiFilesMigrated === true) return;
    const s = this.host.data.settings;
    if (s.serverUrl === "" || s.userId === "") return;
    try {
      await this.host.folderReady;
      if (this.host.wiki !== c) return;
      const ids = await legacyPageIds(obsidianWikiNoteVault(this.host.app), wikiNotesFolder(s));
      if (this.host.wiki !== c) return;
      if (!(await c.reconcileFiles(ids))) { console.warn("EvoWiki: the old wiki files were not all renamed; trying again on the next load"); return; }
      if (this.host.wiki !== c) return;
      this.host.data.wikiFilesMigrated = true;
      await this.host.saveData(this.host.data);
    } catch (e) {
      console.warn("EvoWiki: could not rename the old wiki files", e);
    }
  }

  /** Notes from another identity's independent root close before its content can become context. */
  closeOtherUsersNotes(): void {
    const s = this.host.data.settings;
    const others = Object.values(this.host.data.noteFolders ?? {}).filter((root) => root !== userFolder(s));
    this.host.app.workspace.getLeavesOfType("markdown").forEach((l) => {
      const p = (l.view as MarkdownView).file?.path;
      if (p !== undefined && others.some((root) => inFolder(p, root))) l.detach();
    });
  }

  /**
   * Identity change (settings reinit): closes the wiki leaf, detaches the note blocks, disposes the controller (real or
   * demo) and forgets the followed note. The next use builds a controller for the new server / user.
   */
  resetWiki(): void {
    this.host.app.workspace.getLeavesOfType(WIKI_VIEW_TYPE).forEach((l) => l.detach());
    this.host.app.workspace.getLeavesOfType(STARMAP_VIEW_TYPE).forEach((l) => l.detach());
    this.host.app.workspace.getLeavesOfType(PROMPT_VIEW_TYPE).forEach((l) => l.detach());
    this.host.app.workspace.getLeavesOfType(START_PAGE_VIEW_TYPE).forEach((l) => l.detach());
    this.host.app.workspace.getLeavesOfType(LEARN_VIEW_TYPE).forEach((l) => l.detach());
    this.host.checkHub.set(null);
    this.host.noteBlocks?.clearExamUi?.();
    this.host.wiki?.dispose();
    this.host.wiki = null;
    this.host.writesRelay.use(null);
    this.host.wikiDemo = false;
    this.host.lastActivePath = null;
    this.host.pendingFollow = null;
    // A leave report still due belongs to the old server / user: dropped, never sent to the new one.
    for (const t of this.host.leaveTimers.values()) window.clearTimeout(t);
    this.host.leaveTimers.clear();
    this.host.editWatch = null;
  }

  /**
   * A wiki leaf closed. If it was the demo's, demo mode ends: the demo controller is disposed, and the next use (the
   * settings rows, following a note, 打开个人 Wiki) builds the real one. Closing the real wiki's leaf changes nothing.
   */
  wikiViewClosed(c: WikiController): void {
    if (this.host.wiki !== c || !this.host.wikiDemo) return;
    c.dispose();
    this.host.wiki = null;
    this.host.writesRelay.use(null);
    this.host.wikiDemo = false;
  }

  /** A concept's name for the assistant: the wiki's names; never the id. */
  conceptNameZh(id: string): string {
    return this.host.wiki?.names.concept(id) || WIKI_COPY.unnamedConcept;
  }

  /** 「考考我这页」's unfinished round, per server and user. */
  private pageRoundKey(): string { return `evowiki.pageRound:${this.host.data.settings.serverUrl}:${this.host.data.settings.userId}`; }
}
