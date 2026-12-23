/** The plugin's settings side: settings updater, account check, initial setup, 设置 tab, and MEMORY.md / topics/*.md Vault sync. */
import { pickNotesFolder } from "../ui/folder-picker";
import { FileSystemAdapter, type App, type Command } from "obsidian";
import { AccountCheck } from "../account";
import { nodeStreamTransport } from "../api/transport-node-sse";
import { AssistantClient, type ModelPort } from "../assistant/client";
import { prepareInitialSetup, type SetupDeps } from "../initial-setup";
import { LocalSetupClient, parseLocalSetup } from "../local-setup";
import { type ProviderKeyPort, SetupService } from "../setup-service";
import { setupText } from "../setup-copy";
import { MaintenanceClient } from "../maintenance";
import { type EvoWikiSettings, memoryBaselines } from "../settings";
import { SETTINGS_VIEW_TYPE, SettingsView } from "../settings-view";
import { ewNotice } from "../ui/ew-notice";
import { MemoryMergeModal } from "../ui/memory-merge-modal";
import { SettingsUpdater } from "../settings-updater";
import { WIKI_COPY } from "../wiki/copy";
import type { WikiController } from "../wiki/controller";
import { obsidianWikiHttp } from "../wiki/transport";
import { uiLanguage, localeOf, onLanguageChange, setUiLanguage } from "../i18n";
import { HttpWikiClient } from "../wiki/api";
import type { LanguageHost } from "../wiki/language-setting";
import type { PageLimitHost } from "../wiki/page-limit-setting";
import type { EngineSettingsHost } from "../wiki/engine-settings";
import type { ReviewLimitHost } from "../wiki/review-limit-setting";
import type { TeachPort } from "../wiki/teach/model";
import { UsageClient } from "../wiki/usage";
import { accountFolder, userFolder } from "../wiki/note/user-folder";
import { type SettingsFocus, wikiActions } from "../wiki/wiring";
import { obsidianLocale, whenPresent } from "./shared";
import type { PluginHost } from "./host";
import { EvoWikiClient } from "../api/client";
import { ConnectionMonitor } from "../connection";
import { showReloadBanner } from "../ui/reload-banner";
import { ApiError, OfflineError } from "../api/errors";
import { phaseLockLoops } from "../ui/anim";
import { applyCssLabels } from "../i18n/css-labels";
import { createDemoFixture, DEMO_FIXTURE } from "../wiki/fixtures-demo";
import { MemoryFilesClient, type MemoryFileOut, type MemoryFilesOut } from "../wiki/memory-files";
import { MemoryVaultSync } from "../wiki/memory-sync";
import { obsidianMemoryVault } from "../wiki/memory-vault";
import { MEMORY_COPY } from "../wiki/personal-copy";

export class SettingsSide {
  /** Vault sync for canonical Markdown memory files (`<notes>/memory/MEMORY.md` and `topics/<slug>.md`). */
  memorySync: MemoryVaultSync | null = null;
  private memoryMerge: MemoryMergeModal | null = null;

  private resetMemory(): void {
    this.memoryMerge?.close();
    this.memoryMerge = null;
    this.memorySync?.reset();
  }
  /** 设置 surfaces told after a new server / user id (SettingsHost.onIdentityChange). */
  private readonly identityListeners = new Set<() => void>();
  budgetSetup: AbortController | null = null;
  /** A patch-release difference with the service is said once per session. */
  private versionHinted = false;
  /** Bumped before any await on identity switch: stale callbacks for an old identity (even after A→B→A) are rejected. */
  private accountGen = 0;

  constructor(private readonly host: PluginHost) {}

  /** Unload: a budget setup still running is stopped and pending memory debounce timers cleared. */
  dispose(): void {
    this.accountGen++;
    this.resetMemory();
    this.budgetSetup?.abort();
  }

  /** Current account generation counter, bumped on every identity switch and unload. */
  currentAccountGen(): number { return this.accountGen; }

  makeSettingsUpdater(): SettingsUpdater {
    let stagedFolders: Record<string, string> | undefined;
    return new SettingsUpdater({
      get: () => this.host.data.settings,
      prepare: (next) => {
        const prevFolders = this.host.data.noteFolders ? { ...this.host.data.noteFolders } : undefined;
        const scratch = { settings: this.host.data.settings, ...(prevFolders !== undefined ? { noteFolders: prevFolders } : {}) };
        const resolved = accountFolder(scratch, next, (path) => this.host.app.vault.getAbstractFileByPath(path) !== null);
        stagedFolders = scratch.noteFolders;
        return Promise.resolve(resolved);
      },
      save: async (next) => {
        const nextFolders = stagedFolders;
        stagedFolders = undefined;
        const snapshot = { ...this.host.data, settings: next, ...(nextFolders !== undefined ? { noteFolders: nextFolders } : {}) };
        await this.host.saveData(snapshot);
        this.host.data.settings = next;
        if (nextFolders !== undefined) this.host.data.noteFolders = nextFolders;
      },
      reinit: async () => {
        this.accountGen++;
        this.budgetSetup?.abort();
        // First, before any await: nothing loaded or in flight for the old identity may be shown or sent again.
        this.host.wikiHost.resetWiki();
        this.resetMemory();
        if (this.host.fixture === null && this.memorySync !== null) this.memorySync = this.makeMemorySync();
        this.host.wikiHost.closeOtherUsersNotes();
        await this.host.account.init(); // GET /me again (registering an unknown user), for the new identity
        // 设置 (the view and the settings tab) draws its server-backed sections again, on the new identity's wiki.
        for (const fn of [...this.identityListeners]) fn();
        void this.host.viewOpeners.openWikiOnStart();  // resetWiki closed it
        this.host.assistant.identityChanged(); // the same note, re-shown under the new server/user (F1)
      },
    });
  }

  /**
   * 重新连接 / 重试 (the wiki sidebar and the 知识图谱 page): probe the server now; an account check that failed (a failed
   * registration included) runs once more. A plain offline → online change re-runs it by itself (AccountCheck).
   */
  async reconnect(): Promise<void> {
    const wasSetupPending = this.host.account.state.kind === "ready" && this.host.account.state.setupPending;
    await this.host.conn.retryNow();
    await this.host.account.waitForInit();
    const state = this.host.account.state;
    if (state.kind === "error") await this.host.account.init();
    else if (wasSetupPending && state.kind === "ready" && state.setupPending) await this.openInitialSetup().catch((error: unknown) => { ewNotice(error instanceof Error ? error.message : setupText("failed")); });
  }

  private makeAccount(): AccountCheck {
    return new AccountCheck({
      me: async () => {
        if (this.host.fixture === null) {
          const hint = await this.host.client.checkServer();
          if (hint && !this.versionHinted) { this.versionHinted = true; ewNotice(hint); }
        }
        return this.host.client.me();
      },
      createUser: (body) => this.host.client.createUser(body), conn: this.host.conn, settings: () => this.host.data.settings,
      uiLocale: () => obsidianLocale(),
      registerFailed: (text) => { ewNotice(text); },
      registered: () => { void this.host.wiki?.retryConnection(); },
      prepareUser: async () => {
        if (this.host.fixture !== null) return;
        this.budgetSetup?.abort();
        this.budgetSetup = new AbortController();
        const config = { baseUrl: this.host.data.settings.serverUrl, userId: this.host.data.settings.userId };
        if (!await prepareInitialSetup(this.host.app, this.setupDeps(config), this.budgetSetup.signal)) return "setup-pending";
      },
    });
  }

  private setupDeps(given?: { baseUrl: string; userId: string }): SetupDeps {
    const config = given ?? { baseUrl: this.host.data.settings.serverUrl, userId: this.host.data.settings.userId };
    const gen = this.accountGen;
    const identity = JSON.stringify([config.baseUrl, config.userId]);
    const native = parseLocalSetup(this.host.data.localSetup);
    return {
      api: new HttpWikiClient(() => config, obsidianWikiHttp, nodeStreamTransport),
      setup: new SetupService(() => config, obsidianWikiHttp),
      usage: new UsageClient(() => config, obsidianWikiHttp),
      assistant: new AssistantClient(() => config, obsidianWikiHttp, nodeStreamTransport),
      memory: new MemoryFilesClient(() => config, obsidianWikiHttp),
      native: native ? new LocalSetupClient(native) : null,
      localSetupInvalid: native === null && this.host.data.localSetup !== undefined,
      vaultPath: () => (this.host.app.vault.adapter instanceof FileSystemAdapter ? this.host.app.vault.adapter.getBasePath() : null),
      settings: () => this.host.data.settings,
      updateSettings: (patch) => this.host.updateSettings(patch),
      bookmark: () => Number(this.host.data.setupSteps?.[identity] ?? 0),
      saveBookmark: async (step) => { (this.host.data.setupSteps ??= {})[identity] = String(step); await this.host.saveData(this.host.data); },
      finished: async () => {
        if (gen !== this.accountGen) return;
        this.host.account.setupDone();
        if (gen === this.accountGen) await this.host.viewOpeners.openWiki(false);
      },
    };
  }

  async openInitialSetup(): Promise<void> {
    if (this.host.fixture !== null) return;
    this.budgetSetup?.abort(); this.budgetSetup = new AbortController();
    await prepareInitialSetup(this.host.app, this.setupDeps(), this.budgetSetup.signal, true);
  }

  /** 打开设置: the main-area 设置 tab (app.js openTab("set")); an open one is focused instead of opening a second. */
  async openSettings(focus?: SettingsFocus): Promise<void> {
    const existing = this.host.app.workspace.getLeavesOfType(SETTINGS_VIEW_TYPE)[0];
    const leaf = existing ?? this.host.app.workspace.getLeaf("tab");
    if (!existing) await leaf.setViewState({ type: SETTINGS_VIEW_TYPE, active: true });
    await this.host.app.workspace.revealLeaf(leaf);
    if (focus === "page-model" || focus === "assistant-model" || focus === "vision-model") {
      const area = focus === "page-model" ? "page" : focus === "vision-model" ? "vision" : "assistant";
      whenPresent(leaf.view.containerEl, `[data-model-settings] [data-area="${area}"]`, (control) => {
        control.scrollIntoView?.({ block: "center" });
        control.focus();
      });
    }
    if (focus === "api-keys") whenPresent(leaf.view.containerEl, "[data-api-keys]", (b) => { b.scrollIntoView?.({ block: "center" }); b.focus(); });
    if (focus === "usage-limit") whenPresent(leaf.view.containerEl, 'input[data-limit="daily_limit_usd"]', (i) => { i.scrollIntoView?.({ block: "center" }); i.focus(); });
  }

  /** 个性化 / 活动记录 (app.js COMMANDS): opens the sidebar on its 个性化 tab. */
  async openEngine(what: "tab" | "log"): Promise<void> {
    await this.host.viewOpeners.openWiki(this.host.wiki !== null && this.host.wikiDemo);
    const c = this.host.wikiHost.wikiController();
    if (what === "log") c.personalView({ log: true });
    c.setTab("engine");
    if (what === "tab") return;
    const scroll = (): void => { this.host.viewOpeners.wikiLeaf()?.view.containerEl.querySelector<HTMLElement>("#pz-log")?.scrollIntoView({ block: "start" }); };
    if (typeof window !== "undefined" && typeof window.requestAnimationFrame === "function") window.requestAnimationFrame(scroll);
    else scroll();
  }

  reviewLimitHost(): ReviewLimitHost {
    const c = (): WikiController => this.host.wikiHost.wikiController();
    return {
      state: () => c().state, subscribe: (fn) => c().subscribe(fn),
      setReviewPerDay: (n) => void c().setReviewPerDay(n),
      load: () => { void c().loadSettingsCatalog(); },
    };
  }

  engineSettingsHost(): EngineSettingsHost {
    const c = this.host.wikiHost.wikiController();
    const actions = wikiActions(() => c);
    actions.openPrompt = (key) => {
      (this.host.app as typeof this.host.app & { setting: { close(): void } }).setting.close();
      void this.host.commandPalette.openPromptEditor(key);
    };
    return { state: () => c.state, subscribe: (fn: () => void) => c.subscribe(fn),
      actions, load: (section) => { void c.loadSetting(section); } };
  }

  pageLimitHost(): PageLimitHost {
    const c = (): WikiController => this.host.wikiHost.wikiController();
    return {
      state: () => c().state, subscribe: (fn) => c().subscribe(fn),
      setPageLimit: (limit) => c().setPageLimit(limit),
      load: () => { void c().loadSettingsCatalog(); },
    };
  }

  languageHost(): LanguageHost {
    const c = (): WikiController => this.host.wikiHost.wikiController();
    return {
      state: () => c().state, subscribe: (fn) => c().subscribe(fn),
      setLanguage: (lang) => c().setLanguage(lang),
      load: () => { void c().loadSettingsCatalog(); },
    };
  }

  teachHost(): TeachPort {
    return this.host.wikiHost.wikiController().teachPort();
  }

  currentSettings(): EvoWikiSettings { return this.host.data.settings; }

  pickNotesFolder(): Promise<string | null> { return pickNotesFolder(this.host.app); }

  usageClient(): UsageClient {
    const config = { baseUrl: this.host.data.settings.serverUrl, userId: this.host.data.settings.userId };
    return this.fixtureUsageClient() ?? new UsageClient(() => config, obsidianWikiHttp);
  }

  maintenanceClient(): MaintenanceClient | null {
    if (this.host.fixture !== null) return null;
    const config = { baseUrl: this.host.data.settings.serverUrl, userId: this.host.data.settings.userId };
    return new MaintenanceClient(() => config, obsidianWikiHttp);
  }

  modelClient(): ModelPort | null {
    return this.host.fixture === null ? this.host.assistant.modelClient() : null;
  }

  providerClient(): ProviderKeyPort | null {
    if (this.host.fixture !== null) return null;
    const config = { baseUrl: this.host.data.settings.serverUrl, userId: this.host.data.settings.userId };
    const setup = new SetupService(() => config, obsidianWikiHttp);
    const models = new AssistantClient(() => config, obsidianWikiHttp, nodeStreamTransport);
    return {
      listProviders: () => setup.listProviders(),
      saveProvider: (body) => setup.saveProvider(body),
      refreshModels: () => models.refreshModels(),
    };
  }

  usageConfigured(): boolean {
    const st = this.host.data.settings;
    return this.fixtureUsageClient() !== null || (st.serverUrl !== "" && st.userId !== "");
  }

  onIdentityChange(fn: () => void): () => void {
    this.identityListeners.add(fn);
    return () => { this.identityListeners.delete(fn); };
  }

  private fixtureUsageClient(): UsageClient | null {
    return this.host.fixture?.usage ?? null;
  }

  /** Syncs `MEMORY.md` and `topics/*.md` from server into Vault; called when opening 个性化 or after AutoDream/migration. */
  async syncMemoryFiles(): Promise<MemoryFilesOut> {
    await this.host.folderReady;
    const sync = this.memorySync;
    if (!sync) throw new Error(WIKI_COPY.failed);
    return sync.pullAll();
  }

  /** Pulls `MEMORY.md` or `topics/<slug>.md` to Vault (initializing new user MEMORY.md if 404) and opens it in Obsidian. */
  async openMemoryFile(slug: string): Promise<void> {
    const gen = this.accountGen;
    const sync = this.memorySync;
    if (!sync) { ewNotice(WIKI_COPY.noteNotYet); return; }
    try {
      await this.host.folderReady;
      if (gen !== this.accountGen) return;
      await this.pullMemory(sync, slug);
      if (gen !== this.accountGen) return;
      const path = sync.pathFor(slug);
      if (!this.host.noteBlocks.openIfExists(path)) ewNotice(WIKI_COPY.noteNotYet);
    } catch (error: unknown) {
      if (gen !== this.accountGen) return;
      ewNotice(error instanceof Error ? error.message : WIKI_COPY.failed);
    }
  }

  /** A new account's MEMORY.md is made at its first use. */
  private async pullMemory(sync: MemoryVaultSync, slug: string): Promise<void> {
    const gen = this.accountGen;
    try {
      await sync.pullFile(slug);
    } catch (err: unknown) {
      if (gen !== this.accountGen || slug !== "MEMORY" || !(err instanceof ApiError) || err.status !== 404) throw err;
      const config = { baseUrl: this.host.data.settings.serverUrl, userId: this.host.data.settings.userId };
      await new MemoryFilesClient(() => config, obsidianWikiHttp).executeMigration({ mode: "auto" });
      if (gen === this.accountGen) await sync.pullFile("MEMORY");
    }
  }

  /** 个性化's list: one edit of `MEMORY.md`, on the server and in the Vault (MemoryVaultSync.update). */
  async editMemory(edit: (content: string) => string | null): Promise<MemoryFileOut | null> {
    await this.host.folderReady;
    const sync = this.memorySync;
    if (!sync) throw new Error(WIKI_COPY.failed);
    await this.pullMemory(sync, "MEMORY");
    return sync.update("MEMORY", edit);
  }

  /** Reads legacy `我的背景.md` / `My background.md` from Vault for one-click migration (strictly read-only). */
  async readLegacyProfile(): Promise<string | null> {
    await this.host.folderReady;
    return this.memorySync?.readLegacyProfileMarkdown() ?? null;
  }

  private makeMemorySync(): MemoryVaultSync {
    const config = { baseUrl: this.host.data.settings.serverUrl, userId: this.host.data.settings.userId };
    const gen = this.accountGen;
    const folder = userFolder(this.host.data.settings);
    return new MemoryVaultSync(
      new MemoryFilesClient(() => config, obsidianWikiHttp),
      obsidianMemoryVault(this.host.app),
      () => folder,
      {
        onSaved: (file) => {
          if (gen !== this.accountGen) return;
          ewNotice(MEMORY_COPY.saved(file.slug === "MEMORY" ? "MEMORY.md" : `topics/${file.slug}.md`));
        },
        onConflict: (info) => {
          if (gen !== this.accountGen) return;
          const name = info.slug === "MEMORY" ? "MEMORY.md" : `topics/${info.slug}.md`;
          ewNotice(MEMORY_COPY.conflict(name), [
            {
              label: MEMORY_COPY.reloadServer,
              run: () => { if (gen === this.accountGen) void info.reloadServer().catch((e: unknown) => ewNotice(e instanceof Error ? e.message : WIKI_COPY.failed)); },
            },
            {
              label: MEMORY_COPY.overwriteMine,
              run: () => { if (gen === this.accountGen) void info.forceSave().catch((e: unknown) => ewNotice(e instanceof Error ? e.message : WIKI_COPY.failed)); },
            },
          ]);
        },
        onLimitExceeded: (info) => {
          if (gen !== this.accountGen) return;
          const name = info.slug === "MEMORY" ? "MEMORY.md" : `topics/${info.slug}.md`;
          ewNotice(
            MEMORY_COPY.limitExceeded(
              name,
              info.mergeDiff.current_lines,
              info.mergeDiff.max_lines,
              info.mergeDiff.pinned_entries,
              info.mergeDiff.max_pinned_entries,
            ),
            [
              {
                label: MEMORY_COPY.viewDiff,
                run: () => {
                  if (gen !== this.accountGen) return;
                  this.memoryMerge?.close();
                  this.memoryMerge = new MemoryMergeModal(this.host.app, info);
                  this.memoryMerge.open();
                },
              },
              {
                label: MEMORY_COPY.applyMerge,
                run: () => { if (gen === this.accountGen) void info.applyMerge().catch((e: unknown) => ewNotice(e instanceof Error ? e.message : WIKI_COPY.failed)); },
              },
            ],
          );
        },
        onError: (_slug, e) => {
          if (gen !== this.accountGen) return;
          console.warn("EvoWiki: memory file sync failed", e);
          ewNotice(e instanceof Error ? e.message : WIKI_COPY.failed);
        },
      },
      memoryBaselines(this.host.data, () => this.host.saveData(this.host.data)),
    );
  }

  /** onload: UI language sync, dev fixture, server client, connection probe, account check, and MemoryVaultSync. */
  startServices(): void {
    this.host.workspaceEvents.eachWindowDocument((doc) => phaseLockLoops(doc.body));
    setUiLanguage(this.host.data.bootstrapLanguage ?? localeOf(obsidianLocale()));
    this.host.workspaceEvents.eachWindowDocument((doc) => applyCssLabels(doc));
    this.host.register(onLanguageChange(() => {
      this.host.data.bootstrapLanguage = uiLanguage();
      void this.host.saveData(this.host.data);
      // a tab's name is only read when its header is drawn
      this.host.app.workspace.iterateAllLeaves((leaf) => {
        if (leaf.view.getViewType().startsWith("evowiki-")) (leaf as typeof leaf & { updateHeader?: () => void }).updateHeader?.();
      });
      for (const leaf of this.host.app.workspace.getLeavesOfType(SETTINGS_VIEW_TYPE)) if (leaf.view instanceof SettingsView) void leaf.view.onOpen();
      if (this.host.wiki && !this.host.wikiDemo) {
        void this.host.wiki.refreshLocale();
        const catalog = this.host.wiki.state?.catalog;
        if (catalog?.kind === "ready" && catalog.value.settings.language !== uiLanguage())
          void this.host.wiki.refreshAccountLanguage().catch(() => undefined);
      }
      if (this.host.assistant?.state.models) void this.host.assistant.loadModels();
      const commands = (this.host.app as App & { commands?: { commands: Record<string, Command> } }).commands?.commands;
      if (commands) for (const command of this.host.commandPalette.wikiCommands()) {
        const registered = commands[`${this.host.manifest.id}:${command.id}`];
        if (registered) registered.name = command.name;
      }
    }));
    this.host.fixture = __EVOWIKI_DEV__ && this.host.data.fixture === DEMO_FIXTURE ? createDemoFixture({ delayMs: 120 }) : null;
    this.host.fixture?.seedSessions(this.host.data.assistantSessions, { server: this.host.data.settings.serverUrl, user: this.host.data.settings.userId });
    this.host.fixture?.seedSeen(this.host.data.seenDots);
    this.host.client = new EvoWikiClient(() => ({ baseUrl: this.host.data.settings.serverUrl, userId: this.host.data.settings.userId }),
      obsidianWikiHttp, this.host.manifest.version);
    this.host.conn = new ConnectionMonitor(async () => {
      if (this.host.fixture !== null) return;
      await this.host.client.me();
      return await this.host.client.build().catch((e: unknown) => { if (e instanceof OfflineError) throw e; return undefined; });
    });
    this.host.conn.onStale(() => { showReloadBanner(); });
    this.host.client.onBuild = (b) => { this.host.conn.sawBuild(b); };
    this.host.conn.onChange((s) => {
      if (s === "online" && this.host.account?.state.kind === "ready") void this.host.assistant?.resendOffline();
    });
    if (this.host.fixture !== null) this.host.conn.track = <T,>(p: Promise<T>): Promise<T> => p;
    this.host.account = this.makeAccount();
    this.host.account.subscribe(() => {
      if (this.host.account.state.kind === "ready" && this.host.conn.state === "online") void this.host.assistant?.resendOffline();
    });
    if (this.host.fixture === null) {
      this.host.folderReady = new Promise((resolve) => { this.host.app.workspace.onLayoutReady(resolve); });
      this.memorySync = this.makeMemorySync();
      this.host.registerEvent(this.host.app.vault.on("modify", (f) => this.memorySync?.edited(f.path)));
    }
  }
}
