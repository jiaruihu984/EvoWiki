import { Notice, Plugin, type TFile } from "obsidian";
import { AccountCheck } from "./account";
import { EvoWikiClient } from "./api/client";
import { AssistantController } from "./assistant/controller";
import { COPY } from "./copy";
import { ConnectionMonitor } from "./connection";
import { tr } from "./i18n";
import { type EvoWikiSettings, loadPluginData, parsePluginData, type PluginData } from "./settings";
import { type SettingsHost } from "./settings-view";
import { CheckBlockHub } from "./wiki/check-block";
import type { AssetFetcher } from "./wiki/embed/assets";
import type { WikiController } from "./wiki/controller";
import { NoteActivation } from "./wiki/tab-rules";
import { WritesRelay } from "./wiki/writes-watcher";
import { closeCitationPreview } from "./wiki/note/citation-preview";
import { accountFolder } from "./wiki/note/user-folder";
import { DraftDecisions } from "./wiki/revise/decisions";
import { type DemoFixture } from "./wiki/fixtures-demo";

import type { ModelPort } from "./assistant/client";
import type { ProviderKeyPort } from "./setup-service";
import type { MaintenanceClient } from "./maintenance";
import type { LanguageHost } from "./wiki/language-setting";
import type { PageLimitHost } from "./wiki/page-limit-setting";
import type { EngineSettingsHost } from "./wiki/engine-settings";
import type { ReviewLimitHost } from "./wiki/review-limit-setting";
import type { TeachPort } from "./wiki/teach/model";
import type { UsageClient } from "./wiki/usage";
import { EvoWikiSettingTab } from "./settings-tab";
import { SettingsSide } from "./bootstrap/settings";
import { AssistantWiring } from "./bootstrap/assistant";
import { ViewRegistry } from "./bootstrap/register-views";
import { CommandPalette } from "./bootstrap/commands";
import { ViewOpeners } from "./bootstrap/views";
import { WorkspaceEvents } from "./bootstrap/events";
import { NoteBlocks } from "./bootstrap/blocks";
import { WikiHost } from "./bootstrap/wiki";

export { BOT_FOCUS_MIN_MS, BOT_POLL_MS, flashBlock, LEAVE_DELAY_MS } from "./bootstrap/shared";

/**
 * The plugin: its lifecycle and the state its parts share. Each concern is a part under bootstrap/ (settings, the 助手,
 * view registration, commands, opening views, workspace events, blocks in notes, the wiki controller), given the plugin
 * as its PluginHost.
 */
export default class EvoWikiPlugin extends Plugin implements SettingsHost {
  readonly settingsSide: SettingsSide = new SettingsSide(this);
  readonly assistantWiring: AssistantWiring = new AssistantWiring(this);
  readonly viewRegistry: ViewRegistry = new ViewRegistry(this);
  readonly commandPalette: CommandPalette = new CommandPalette(this);
  readonly viewOpeners: ViewOpeners = new ViewOpeners(this);
  readonly workspaceEvents: WorkspaceEvents = new WorkspaceEvents(this);
  readonly noteBlocks: NoteBlocks = new NoteBlocks(this);
  readonly wikiHost: WikiHost = new WikiHost(this);

  data!: PluginData;
  client!: EvoWikiClient;
  conn!: ConnectionMonitor;
  private readonly settingsUpdater = this.settingsSide.makeSettingsUpdater();
  /** GET /me for the configured user (an unknown one is registered), its state and the user's lang (account.ts). */
  account!: AccountCheck;
  assistant!: AssistantController;
  /** The personal-wiki controller (created on first use); wikiDemo says whether it runs on the fake client. */
  wiki: WikiController | null = null;
  wikiDemo = false;
  /** The chat's page writes follow the wiki controller's writes clock (its watcher) while there is one. */
  readonly writesRelay = new WritesRelay();
  /** Dev-only demo fixture (plugin data `fixture: "demo"`, wiki/fixtures-demo.ts); null = the server, as usual. */
  fixture: DemoFixture | null = null;
  /** The real wiki controller as seen by the evowiki-check blocks in notes (never the demo one). */
  readonly checkHub = new CheckBlockHub<WikiController>();
  /** One decision per in-page draft, shared by the page's bar (wiki) and the chat's card (assistant). */
  readonly draftDecisions = new DraftDecisions();
  assets!: AssetFetcher;
  /** The file the wiki last saw become active (followWikiNote acts only when it changes). */
  lastActivePath: string | null = null;
  /** app.js openTab: a Markdown note becoming active shows the sidebar's 助手 tab (after start-up; start shows 今天). */
  // (not during a review: 跳转至这一节 reads the note, and the card with its grades stays on 今天)
  readonly noteActivation = new NoteActivation(() => { if (this.wiki?.state.review.active !== true) this.wiki?.setTab("assistant"); });
  /** A wiki note that became active while the demo was open or a write ran: followed once that is over. */
  pendingFollow: TFile | null = null;
  /**
   * The hand edit's leave trigger: the EvoWiki note the user is in (null = none), and the reports due for the
   * notes just left (by path; canceled when the note becomes active again before its delay is over).
   */
  editWatch: { path: string; pageId: string } | null = null;
  readonly leaveTimers = new Map<string, number>();
  /** Notes are indexed before profile or page synchronization starts. */
  folderReady: Promise<void> = Promise.resolve();

  private notStarted = false;

  /**
   * Obsidian's own loadData answers null for a data.json it cannot parse: the plugin would run on the default server and
   * user, then save those over his file. Here that throws, and onload stops.
   */
  override async loadData(): Promise<unknown> {
    const { adapter } = this.app.vault;
    const path = `${this.manifest.dir}/data.json`;
    return await adapter.exists(path) ? parsePluginData(await adapter.read(path)) : null;
  }

  override async onload(): Promise<void> {
    const trustDialog = activeDocument.querySelector(".mod-trust-folder");
    const dataPath = `${this.manifest.dir}/data.json`;
    try {
      this.data = loadPluginData(await this.loadData());
    } catch (e) {
      console.error("EvoWiki: data.json is unreadable; not starting", e);
      this.notStarted = true;
      new Notice(COPY.dataUnreadable(dataPath), 0);
      return;
    }
    try {
      this.data.settings = accountFolder(this.data, this.data.settings, (path) => this.app.vault.getAbstractFileByPath(path) !== null);
    } catch (e) {
      console.error("EvoWiki: the account's notes folder is invalid; not starting", e);
      this.notStarted = true;
      new Notice(tr("main.folderInvalid", { folder: this.data.settings.notesFolder, path: dataPath }), 0);
      return;
    }
    await this.saveData(this.data);
    this.settingsSide.startServices();
    const assistantHost = this.assistantWiring.createAssistant();
    this.workspaceEvents.registerSelectionAsk();
    this.viewRegistry.registerViews(assistantHost);
    this.noteBlocks.registerBlocks();
    this.addSettingTab(new EvoWikiSettingTab(this.app, this));
    this.commandPalette.registerCommands();
    this.workspaceEvents.registerEvents();
    this.app.workspace.onLayoutReady(() => this.viewOpeners.startAfterLayout(trustDialog));
  }

  override onunload(): void {
    closeCitationPreview();
    this.writesRelay.dispose();
    // The session is NOT ended here (R4): it stays persisted and the next load resumes it.
    if (this.notStarted) return;
    this.workspaceEvents.flushReading();          // the last batch, best effort (unsent seconds are lost on unload)
    this.settingsSide.dispose();
    this.account?.dispose(); this.conn.stop();
    this.checkHub.set(null);
    this.workspaceEvents.stopNoteWatches();
    for (const t of this.leaveTimers.values()) window.clearTimeout(t);
    this.leaveTimers.clear();
    this.wiki?.dispose();
    this.wikiHost.dispose();
    this.assistant?.dispose();
  }

  /** Serialized (see SettingsUpdater): overlapping commits never lose a change. */
  updateSettings(patch: Partial<EvoWikiSettings>): Promise<void> { return this.settingsUpdater.update(patch); }

  // SettingsHost (the 设置 tab and view): the settings part answers.
  currentSettings(): EvoWikiSettings { return this.settingsSide.currentSettings(); }
  pickNotesFolder(): Promise<string | null> { return this.settingsSide.pickNotesFolder(); }
  openInitialSetup(): Promise<void> { return this.settingsSide.openInitialSetup(); }
  languageHost(): LanguageHost { return this.settingsSide.languageHost(); }
  pageLimitHost(): PageLimitHost { return this.settingsSide.pageLimitHost(); }
  reviewLimitHost(): ReviewLimitHost { return this.settingsSide.reviewLimitHost(); }
  teachHost(): TeachPort { return this.settingsSide.teachHost(); }
  usageClient(): UsageClient { return this.settingsSide.usageClient(); }
  modelClient(): ModelPort | null { return this.settingsSide.modelClient(); }
  providerClient(): ProviderKeyPort | null { return this.settingsSide.providerClient(); }
  maintenanceClient(): MaintenanceClient | null { return this.settingsSide.maintenanceClient(); }
  engineSettingsHost(): EngineSettingsHost { return this.settingsSide.engineSettingsHost(); }
  usageConfigured(): boolean { return this.settingsSide.usageConfigured(); }
  onIdentityChange(fn: () => void): () => void { return this.settingsSide.onIdentityChange(fn); }
}
