/** The plugin's blocks in notes: the interactive (evoui, and the old embedded-html fence) / image / exam ports, asset reads, and revealing a note at a place. */
import { EmbedHub } from "../wiki/evoui/hub";
import type { ExamItemUi } from "../wiki/exam/exam-model";
import { MarkdownRenderChild, MarkdownView, normalizePath, TFile, type Component, type MarkdownPostProcessorContext } from "obsidian";
import { ewNotice } from "../ui/ew-notice";
import { WIKI_COPY } from "../wiki/copy";
import { IMAGE_FENCE, type ImagePort, mountImageBlock } from "../wiki/embed/image-block";
import { EMBED_FENCE, EVOUI_FENCE } from "../wiki/evoui/block";
import { type EvouiPort, mountEvouiBlock } from "../wiki/evoui/evoui-block";
import type { NoteLocator } from "../wiki/controller";
import { frameSection } from "../wiki/note-frame";
import type { ExamPort } from "../wiki/exam/exam-block";
import { flashBlock, whenPresent } from "./shared";
import type { PluginHost } from "./host";
import { renderMarkdown } from "../ui/render-markdown";
import { nodeStreamTransport } from "../api/transport-node-sse";
import { localizedText, tr } from "../i18n";
import { mountCheckBlock } from "../wiki/check-block";
import { blockWebRtcUdp } from "../ui/no-webrtc";
import { forgetThemeRules } from "../wiki/evoui/frame-theme";
import { inFolder } from "../wiki/follow-note";
import { obsidianWikiHttp } from "../wiki/transport";
import { endBlockExtension, endBlockPostProcessor } from "../wiki/end-block/end-block-view";
import { reviseEditorExtension, reviseReadingPostProcessor } from "../wiki/revise/overlay";
import { closeSectionMenu, sectionMenuExtension, knownMenuPostProcessor, sectionMenuPostProcessor } from "../wiki/section-menu-view";
import { noteLinksExtension, noteLinksPostProcessor } from "../wiki/note-links";
import { citationImageLoader, citationPreviewPostProcessor } from "../wiki/note/citation-preview";
import { readingPostProcessor } from "../wiki/reading/post-processor";
import { makeAssetFetcher, wikiNotesFolder } from "../wiki/wiring";


function reportRegistrationFailure(fence: string, error: unknown): void {
  const message = error instanceof Error ? error.message : typeof error === "string" ? error : "";
  const duplicate = /^already registered[.!]?$/i.test(message.trim()) ||
    (/\b(?:processor|language)\b/i.test(message) &&
      /\balready (?:been )?registered\b|\balready (?:a )?(?:code block )?processor registered\b/i.test(message));
  if (duplicate) {
    console.debug(`EvoWiki: ${fence} blocks are drawn by another plugin`);
    return;
  }
  console.warn(`EvoWiki: could not register ${fence} blocks`, error);
}

export class NoteBlocks {
  /** The mounted embedded-html blocks (redrawn on a theme change or a fetched asset) and the one asset fetcher. */
  readonly embedHub = new EmbedHub();
  /** 真题练习: each question's state (看答案, the pressed choice) for this session, kept across note redraws. */
  private readonly examUi = new Map<string, ExamItemUi>();

  constructor(private readonly host: PluginHost) {}

  /**
   * The interactive code block processors: `evoui`, and the old `embedded-html` fence the server writes until it moves to
   * evoui (drawn by the same evoui-block.ts path). Each is quiet (one console.debug) when another plugin already has the language.
   */
  private registerEmbedProcessor(): void {
    for (const fence of [EMBED_FENCE, EVOUI_FENCE]) {
      try {
        this.host.registerMarkdownCodeBlockProcessor(fence, (source, el, ctx) => {
          const child = new MarkdownRenderChild(el);
          // the block's asset id on its container, so 查看详情 (a card's result.block_id) can find it in the note
          const port = this.evouiPort();
          const pathFor = port.assetPath.bind(port);
          port.assetPath = (id, kind) => { el.dataset.evouiBlock = id; return pathFor(id, kind); };
          child.register(mountEvouiBlock(el, source, port, this.embedHub, { fence, notePath: ctx.sourcePath }));
          ctx.addChild(child);
        });
      } catch (error) {
        reportRegistrationFailure(fence, error);
      }
    }
    try {
      this.host.registerMarkdownCodeBlockProcessor(IMAGE_FENCE, (source, el, ctx) => {
        const child = new MarkdownRenderChild(el);
        child.register(mountImageBlock(el, source, this.imagePort(), this.embedHub));
        ctx.addChild(child);
      });
    } catch (error) {
      reportRegistrationFailure(IMAGE_FENCE, error);
    }
  }

  /** What an evowiki-image block reads and calls (embed/image-block.ts): the vault's `assets/<id>.webp` and 取回. */
  private imagePort(): ImagePort {
    return {
      resource: (path) => {
        const p = normalizePath(path);
        const exact = this.host.app.vault.getAbstractFileByPath(p);
        const f = exact instanceof TFile ? exact : this.fileIgnoringCase(p);
        return f instanceof TFile ? this.host.app.vault.getResourcePath(f) : null;
      },
      canFetch: () => this.canFetchAssets(),
      assetPath: (id) => this.host.assets.pathFor(id, "image"),
      retrieve: async (id) => { const r = await this.host.assets.retrieve(id, "image"); return r === "written" || r === "present"; },
    };
  }

  /** The vault file at `path`, found ignoring case like the fetcher's existence check; null when there is none. */
  async readVaultText(path: string): Promise<string | null> {
    const p = normalizePath(path);
    const exact = this.host.app.vault.getAbstractFileByPath(p);
    const f = exact instanceof TFile ? exact : this.fileIgnoringCase(p);
    return f instanceof TFile ? this.host.app.vault.cachedRead(f) : null;
  }

  /** 取回 is offered for the real wiki: online and configured, or on the demo fixture (its fake client), never the demo. */
  /** Whether the server stored this content. The demo fixture's content ships with the plugin; no server to ask = not known. */
  isGenerated(text: string, kind: "evoui" | "html"): Promise<boolean> {
    if (this.host.wikiDemo) return Promise.resolve(true);
    return this.canFetchAssets() ? this.host.assets.isGenerated(text, kind) : Promise.resolve(false);
  }

  canFetchAssets(): boolean {
    if (this.host.wikiDemo) return false;
    if (this.host.fixture !== null) return true;
    const s = this.host.data.settings;
    return s.serverUrl !== "" && s.userId !== "" && this.host.conn.state !== "offline";
  }

  /** Clears per-question exam UI state on account / identity switch. */
  clearExamUi(): void { this.examUi.clear(); }

  /** What the 真题练习 block calls (exam/exam-block.ts): the real wiki controller. */
  examPort(): ExamPort {
    return {
      hub: this.host.checkHub,
      ui: this.examUi,
      accountGen: () => this.host.settingsSide.currentAccountGen(),
    };
  }

  /**
   * 查看详情 on an action that made or changed an interactive component: scroll the component to the middle of the note and
   * flash it (the note's section when the component is not drawn: the note is not open in Reading view, or it is not there yet).
   */
  revealBlock(blockId: string, sectionId: string | null): void {
    const c = this.host.wikiHost.wikiController();
    if (sectionId !== null) c.jumpToSection(sectionId);
    const root = this.host.app.workspace.getActiveViewOfType(MarkdownView)?.containerEl;
    if (!root) return;
    whenPresent(root, `[data-evoui-block="${CSS.escape(blockId)}"]`, (box) => {
      box.scrollIntoView({ block: "center", behavior: "smooth" });
      flashBlock(box);
    }, 4000);
  }

  /**
   * What an interactive block reads and calls (evoui/evoui-block.ts): the cached `assets/<id>.json` (an EvoUI block) or
   * `assets/<id>.html` (an HTML interactive, found ignoring case like the fetcher's existence check), 取回, and its result events.
   */
  evouiPort(): EvouiPort {
    const { serverUrl, userId } = this.host.data.settings;
    const accountGen = (): number | undefined => this.host.settingsSide?.currentAccountGen?.();
    const startGen = accountGen();
    const current = (): boolean =>
      this.host.data.settings.serverUrl === serverUrl &&
      this.host.data.settings.userId === userId &&
      accountGen() === startGen;
    return {
      read: async (path) => {
        if (!current()) return null;
        const text = await this.readVaultText(path);
        return current() ? text : null;
      },
      canFetch: () => current() && this.canFetchAssets(),
      isGenerated: async (text, kind) => {
        if (!current()) return false;
        const generated = await this.isGenerated(text, kind);
        return current() && generated;
      },
      image: async (id) => {
        if (!current()) return null;
        const bytes = await this.imageBytes(id);
        return current() ? bytes : null;
      },
      assetPath: (id, kind = "evoui") => current() ? this.host.assets.pathFor(id, kind) : null,
      retrieve: async (id, kind = "evoui") => {
        if (!current()) return false;
        const result = await this.host.assets.retrieve(id, kind);
        return current() && (result === "written" || result === "present");
      },
      // Keep the controller lookup dynamic for reconstruction within this identity, but reject a previous account's frame.
      onEvent: (assetId, ev) => { if (current() && !this.host.wikiDemo) this.host.wikiHost.wikiController().blockEvent(assetId, ev); },
      progress: async (assetId) => {
        if (!current() || this.host.wikiDemo) return null;
        const progress = await this.host.wikiHost.wikiController().blockProgress(assetId);
        return current() ? progress : null;
      },
      onProgress: (assetId, progress) => { if (current() && !this.host.wikiDemo) this.host.wikiHost.wikiController().saveBlockProgress(assetId, progress); },
    };
  }

  /** The vault's `assets/<id>.webp`, fetched first when it is not there yet; null when it cannot be had. */
  async imageBytes(id: string): Promise<ArrayBuffer | null> {
    const path = this.host.assets.pathFor(id, "image");
    if (path === null) return null;
    const find = (): TFile | null => {
      const f = this.host.app.vault.getAbstractFileByPath(normalizePath(path));
      return f instanceof TFile ? f : this.fileIgnoringCase(normalizePath(path));
    };
    if (find() === null && this.canFetchAssets()) await this.host.assets.retrieve(id, "image");
    const file = find();
    return file === null ? null : this.host.app.vault.readBinary(file);
  }

  /** The vault file at `path` matched ignoring case, walking only the folders on the path; null when there is none. */
  private fileIgnoringCase(path: string): TFile | null {
    type Node = { name?: string; children?: Node[] };
    let node: Node | undefined = this.host.app.vault.getRoot();
    for (const seg of path.toLowerCase().split("/")) {
      node = node?.children?.find((c) => c.name?.toLowerCase() === seg);
      if (node === undefined) return null;
    }
    return node instanceof TFile ? node : null;
  }

  /**
   * Opens a vault path in the current leaf only if it resolves to an existing file, and says whether one was opened (the
   * wiki shows a notice when none was). Never workspace.openLinkText, which CREATES the target when it does not resolve.
   * `at` (the wiki's 本页 小目录): scroll to the line it finds in the note's text, reusing a tab that already shows the note.
   */
  openIfExists(p: string, at?: NoteLocator, frame?: boolean): boolean {
    const f = this.host.app.vault.getAbstractFileByPath(p);
    if (!(f instanceof TFile)) return false;
    const failed = (e: unknown): void => { console.warn("EvoWiki: could not open the note", f.path, e); ewNotice(WIKI_COPY.noteOpenFailed(f.basename)); };
    if (at !== undefined) { this.revealNoteAt(f, at, frame).catch(failed); return true; }
    // The note's own tab when it has one, brought to the front. Not getActiveFile(): it is the last note shown even while
    // 学点新的 / 知识图谱 is the tab in front, so 继续学习 on a note opened before did nothing.
    const open = this.host.app.workspace.getLeavesOfType("markdown").find((l) => l.view instanceof MarkdownView && l.view.file?.path === f.path);
    if (open !== undefined) {
      if (this.host.app.workspace.getActiveViewOfType(MarkdownView)?.leaf !== open) this.host.app.workspace.setActiveLeaf(open, { focus: true });
      Promise.resolve(this.host.app.workspace.revealLeaf(open)).catch(failed);
      return true;
    }
    this.host.app.workspace.getLeaf(false).openFile(f, { active: true }).catch(failed);
    return true;
  }

  /**
   * Shows `f` at the line `at` finds (the note's open tab if any, else the current leaf); no line → just shows it. `frame`:
   * once it has scrolled, the section starting at that line gets the dashed frame (note-frame.ts).
   */
  private async revealNoteAt(f: TFile, at: NoteLocator, frame: boolean = false): Promise<void> {
    let line: number | null = null, text = "";
    try { text = await this.host.app.vault.cachedRead(f); line = at(text); } catch { line = null; }
    const eState = line === null ? undefined : { line };
    const open = this.host.app.workspace.getLeavesOfType("markdown")
      .find((l) => l.view instanceof MarkdownView && l.view.file?.path === f.path);
    let view: MarkdownView | null = null;
    if (open !== undefined && open.view instanceof MarkdownView) {
      this.host.app.workspace.setActiveLeaf(open, { focus: true });
      if (eState !== undefined) open.view.setEphemeralState(eState);
      view = open.view;
    } else {
      const leaf = this.host.app.workspace.getLeaf(false);
      await leaf.openFile(f, { active: true, eState });
      view = leaf.view instanceof MarkdownView ? leaf.view : null;
    }
    if (!frame || line === null || view === null) return;
    const v = view, from = line;
    // after the scroll has landed (and the reading view has drawn the blocks there)
    window.setTimeout(() => { try { frameSection(v, text, from); } catch (e) { console.warn("EvoWiki: could not frame the section", e); } }, 150);
  }

  /** onload: the blocks and post-processors drawn in notes. */
  registerBlocks(): void {
    // 确认题 in a wiki note: the block names page + section; the question and the answer come from the wiki controller.
    // Blocks only in the current user's notes: in another user's they would act on that user's page ids.
    if (this.host.fixture === null) this.host.checkHub.owns = (p) => p !== null && inFolder(p, wikiNotesFolder(this.host.data.settings));
    this.host.checkHub.fileOf = (el) => {
      let shown: string | null | undefined;
      this.host.app.workspace.iterateAllLeaves((leaf) => {
        if (shown === undefined && leaf.view instanceof MarkdownView && leaf.view.containerEl.contains(el)) shown = leaf.view.file?.path ?? null;
      });
      return shown;
    };
    const owned = (f: (el: HTMLElement, ctx: MarkdownPostProcessorContext) => void) =>
      (el: HTMLElement, ctx: MarkdownPostProcessorContext): void => { if (this.host.checkHub.owns(ctx.sourcePath)) f(el, ctx); };
    this.host.registerMarkdownCodeBlockProcessor("evowiki-check", (source, el, ctx) => {
      if (!this.host.checkHub.owns(ctx.sourcePath)) return;
      const child = new MarkdownRenderChild(el);
      child.register(mountCheckBlock(el, source, this.host.checkHub, (pageId) => this.host.wikiHost.wikiController().followPage(pageId)));
      ctx.addChild(child);
    });
    // An interactive (evoui / embedded-html block, appendix A·6) in any note: the vault file in a sandboxed frame, or 取回.
    // A written asset redraws only the blocks waiting for it; a theme change only frames whose theme values changed.
    this.host.assets = makeAssetFetcher({ app: this.host.app, settings: () => this.host.data.settings, accountGen: () => this.host.settingsSide.currentAccountGen(), http: obsidianWikiHttp, sse: nodeStreamTransport,
      ...(this.host.fixture ? { fixtureApi: this.host.fixture.wiki } : {}) }, (id) => this.embedHub.assetWritten(id));
    this.host.registerEvent(this.host.app.workspace.on("css-change", () => { forgetThemeRules(); this.embedHub.themeChanged(); }));
    blockWebRtcUdp(window);
    this.host.registerEvent(this.host.app.workspace.on("window-open", (_w, win) => { blockWebRtcUdp(win); }));
    // The user's own wiki uses the same block through another plugin. Registered only once the layout is ready,
    // i.e. after every plugin enabled at startup has loaded, so that plugin always registers first and keeps drawing
    // them; then ours fails and EvoWiki stays out of the way. Residual case: that plugin enabled later in the session
    // finds the language taken by EvoWiki and fails to register until Obsidian restarts (then it loads first).
    // A queued layout callback may outlive this plugin instance.
    let pending = true;
    this.host.register(() => { pending = false; });
    this.host.app.workspace.onLayoutReady(() => {
      if (!pending) return;
      pending = false;
      this.registerEmbedProcessor();
    });
    // 这部分我懂 / 再讲深一点 / 换个讲法 / 钉住: a 「⋯」 menu by each section heading of a wiki note (Reading view + Live Preview).
    this.host.register(closeSectionMenu);   // an open section ⋯ menu goes with the plugin
    this.host.registerMarkdownPostProcessor(owned(sectionMenuPostProcessor(this.host.checkHub)));
    this.host.registerMarkdownPostProcessor(owned(knownMenuPostProcessor(this.host.checkHub)));
    this.host.registerEditorExtension(sectionMenuExtension(this.host.checkHub));
    this.host.registerMarkdownPostProcessor(citationPreviewPostProcessor(this.host.checkHub, {
      image: citationImageLoader(obsidianWikiHttp, () => ({
        baseUrl: this.host.data.settings.serverUrl, userId: this.host.data.settings.userId,
      })),
      open: (id, page) => this.host.wikiHost.wikiController().openSourceAt(id, page),
    }));
    // 读完了 block before 我的笔记, the top line and the 「按你的反馈改过」 tags: drawn by the plugin, never written to the note.
    // 真题练习 above it (the page's past exam questions; the quiz is the exam asset in an evoui block).
    this.host.registerMarkdownPostProcessor(owned(endBlockPostProcessor(this.host.checkHub, this.examPort())));
    this.host.registerEditorExtension(endBlockExtension(this.host.checkHub, this.examPort()));
    // A materials draft shown in the page as track changes (display only: the note is written after 确认替换).
    // review mode renders a changed paragraph as the note renders it (marks on the rendered text)
    const renderMd = (md: string, into: HTMLElement, owner: Component): Promise<void> => renderMarkdown(this.host.app, md, into, owner);
    this.host.registerMarkdownPostProcessor(owned(reviseReadingPostProcessor(this.host.checkHub, renderMd)));
    const reading = readingPostProcessor(this.host.checkHub, renderMd);
    this.host.registerMarkdownPostProcessor(reading);
    this.host.register(() => reading.dispose());
    this.host.registerEditorExtension(reviseEditorExtension(this.host.checkHub, renderMd));
    // Page links in a wiki note (`[text](#p:<id>)`, app.js a.inl): a click opens that page (or a notice says why not).
    // Only in the current user's notes: a link in another user's note names that user's page.
    const openPageLink = (pageId: string, notePath: string | null): void => {
      if (notePath === null || !inFolder(notePath, wikiNotesFolder(this.host.data.settings))) { ewNotice(WIKI_COPY.otherUsersNote); return; }
      void this.host.wikiHost.wikiController().openPageLink(pageId);
    };
    this.host.registerMarkdownPostProcessor(noteLinksPostProcessor(openPageLink));
    this.host.registerEditorExtension(noteLinksExtension(openPageLink));
    this.host.registerMarkdownPostProcessor((element) => {
      for (const hint of element.querySelectorAll<HTMLElement>(".evowiki-mine-hint")) localizedText(hint, () => tr("note.mineHint"));
    });
  }
}
