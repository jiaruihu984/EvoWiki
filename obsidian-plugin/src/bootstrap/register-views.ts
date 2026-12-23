/** The plugin's view registrations: every view type, its ports, the ribbon icon. */
import type { PluginHost } from "./host";
import type { AssistantHost } from "./assistant";
import { renderMarkdown } from "../ui/render-markdown";
import { AssistantPanel } from "../assistant/assistant-panel";
import { localizedAttribute, uiLanguage } from "../i18n";
import { MAX_SEEN_DOTS } from "../settings";
import { SETTINGS_VIEW_TYPE, SettingsView } from "../settings-view";
import type { SeenStore } from "../wiki/dots";
import { ewNotice } from "../ui/ew-notice";
import { WIKI_COPY } from "../wiki/copy";
import { waitBars, waitSig } from "../wiki/page-waits";
import { WIKI_VIEW_TYPE, WikiView } from "../wiki/wiki-view";
import { STAR_COPY } from "../wiki/graph/starmap-copy";
import { MiniCloud } from "../wiki/graph/mini-cloud";
import { STARMAP_VIEW_TYPE, StarMapView } from "../wiki/graph/starmap-view";
import { LEARN_VIEW_TYPE, LearnView } from "../wiki/learn/learn-view";
import { PROMPT_VIEW_TYPE, PromptView } from "../wiki/prompt-view";
import { START_PAGE_VIEW_TYPE, StartPageView } from "../wiki/start-page-view";
import { wikiActions } from "../wiki/wiring";


/**
 * Per-(serverUrl, userId) seen-dot store backed by PluginData.seenDots.
 * Captures the account identity and generation at view creation so A → B → A
 * switches never leak seen keys across accounts or let a stale view overwrite
 * another account's entries.
 */
export function accountSeenStore(host: Pick<PluginHost, "data" | "saveData"> & { settingsSide?: { currentAccountGen(): number } }): SeenStore {
  const { serverUrl, userId } = host.data.settings;
  const startGen = host.settingsSide?.currentAccountGen?.();
  const prefix = `acct:${JSON.stringify([serverUrl, userId])}|`;
  const sameAccount = (): boolean =>
    host.data.settings.serverUrl === serverUrl &&
    host.data.settings.userId === userId &&
    host.settingsSide?.currentAccountGen?.() === startGen;
  return {
    load: () => (host.data.seenDots ?? [])
      .filter((k) => k.startsWith(prefix))
      .map((k) => k.slice(prefix.length)),
    save: (keys) => {
      if (!sameAccount()) return;
      const others = (host.data.seenDots ?? []).filter((k) => k.startsWith("acct:") && !k.startsWith(prefix));
      const mine = keys.map((k) => `${prefix}${k}`);
      host.data.seenDots = [...others, ...mine].slice(-MAX_SEEN_DOTS);
      void host.saveData(host.data);
    },
  };
}

export class ViewRegistry {
  constructor(private readonly host: PluginHost) {}


  /** onload: registers every view type with the ports it reads. */
  registerViews(assistantHost: AssistantHost): void {
    this.host.registerView(WIKI_VIEW_TYPE, (leaf) => new WikiView(leaf, this.host.wikiHost.wikiController(), Object.assign(
      wikiActions(() => this.host.wikiHost.wikiController(), () => (this.host.wikiDemo ? Promise.resolve() : this.host.settingsSide.reconnect())),
      { openVisionSettings: () => { void this.host.settingsSide.openSettings("vision-model"); } },
    ),
      (v) => ({ renderMarkdown: (el, md) => { void renderMarkdown(this.host.app, md, el, v); }, names: this.host.wikiHost.wikiController().names,
        ...(this.host.data.localSetup || this.host.fixture !== null ? {} : { installUrl: () => (uiLanguage() === "zh"
          ? "https://github.com/jiaruihu984/EvoWiki/blob/master/README.md#安装"
          : "https://github.com/jiaruihu984/EvoWiki/blob/master/README.en.md#installation") }) }),
      // 助手 tab: the one assistant controller, the same panel the old view mounts.
      // The Bot's page chips ride in through a narrow source (reads this.wiki; never builds a controller).
      (v) => new AssistantPanel(this.host.assistant, assistantHost, v, {
        list: (pageId) => this.host.wiki?.state.bot.chips[pageId] ?? [],
        settings: () => { const st = this.host.wiki?.state.bot.settings; return st && st.kind === "ready" ? st.value : null; },
        onChip: (s) => { void this.host.wiki?.botChip(s.suggestion_id); },
        subscribe: (fn) => this.host.wiki?.subscribe(fn) ?? (() => undefined),
        ledger: {
          rows: () => { const a = this.host.wiki?.state.bot.actions; return a && a.kind === "ready" ? a.value : null; },
          show: (id) => { this.host.wiki?.botShowAction(id); },
        },
      }),
      // Closing the demo wiki's leaf ends the demo; following and the settings rows go back to the real wiki.
      (c) => this.host.wikiHost.wikiViewClosed(c),
      // 今天's small knowledge cloud: a live miniature of the 知识图谱 page, on the graph the goal rows read.
      () => new MiniCloud({ openStarMap: (goal) => { void this.host.viewOpeners.openStarMap(goal); },
        goals: this.host.viewOpeners.goalProgressHost(), onCssChange: (fn) => this.host.workspaceEvents.onCssChange(fn) }),
      // The red dots' seen keys (plugin data, isolated per (serverUrl, userId), bounded).
      accountSeenStore(this.host),
      this.host.fixture !== null || this.host.wikiDemo ? null : this.host.account));
    // 知识图谱 (main-area tab, graph.html on GET /wiki/graph). The command comes with the other entry points; the ribbon icon opens it now.
    this.host.registerView(STARMAP_VIEW_TYPE, (leaf) => new StarMapView(leaf, {
      source: this.host.viewOpeners.graphSource(),
      goalApi: () => this.host.viewOpeners.goalApi(),
      diag: () => this.host.assistant.diag(),
      onDiag: (fn) => {
        let seen = JSON.stringify(this.host.assistant.diag());
        return this.host.assistant.subscribe(() => {
          const now = JSON.stringify(this.host.assistant.diag());
          if (now !== seen) { seen = now; fn(); }
        });
      },
      openLearn: (topic = "") => { void this.host.viewOpeners.openLearn(topic, true); },
      openGoal: (mapId, nodeId) => { void this.host.viewOpeners.openGoal(mapId, nodeId); },
      enterRegion: (mapId, region) => {
        void this.host.viewOpeners.openGoal(mapId).then(() => {
          const view = this.host.app.workspace.getLeavesOfType(LEARN_VIEW_TYPE)[0]?.view;
          if (view instanceof LearnView && view.state?.state.map?.map_id === mapId) view.enterRegion(region);
        }).catch(() => { ewNotice(WIKI_COPY.failed); });
      },
      // A written page opens (at the section that teaches the node); a page in the trash is written again, not opened.
      showPage: (pageId, sectionId) => {
        const c = this.host.wikiHost.wikiController();
        c.openWikiPage(pageId).then(() => { if (sectionId !== null) c.jumpToSection(sectionId); }, () => { ewNotice(WIKI_COPY.failed); });
      },
      writePage: (pageId, title, goal) => { void this.host.wikiHost.wikiController().learnWritePage(pageId, title, goal); },
      pageRenamed: (pageId) => { void this.host.wikiHost.wikiController().pageRenamed(pageId); },
      openRow: (r) => {
        if (r.pageId !== null) this.host.wikiHost.wikiController().openPageRow(r.pageId).catch(() => { ewNotice(WIKI_COPY.failed); });
        else void this.host.commandPalette.openStartPage({ pageId: "", title: r.title, goal: r.goal, pathId: r.pathId, key: r.key });
      },
      onCssChange: (fn) => this.host.workspaceEvents.onCssChange(fn),
      // The page's one offline banner follows the connection; its 重试 is the sidebar's: reconnect, reload everything.
      connection: {
        offline: () => !this.host.wikiDemo && this.host.conn.state === "offline",
        onChange: (fn) => this.host.conn.onChange(() => fn()),
        retry: async () => {
          if (!this.host.wikiDemo) await this.host.settingsSide.reconnect().catch(() => undefined);
          await this.host.wikiHost.wikiController().retryConnection();
        },
      },
      // a ledger action waiting with no page: its bar at the top of the panel (page-waits.ts)
      waits: {
        bars: () => { const c = this.host.wikiHost.wikiController(); return waitBars(c.state, null, { botDecide: (id, op, hash) => { void c.botDecide(id, op, hash); } }); },
        sig: () => waitSig(this.host.wikiHost.wikiController().state, null),
        subscribe: (fn) => this.host.wikiHost.wikiController().subscribe(fn),
      },
    }));
    const ribbon = this.host.addRibbonIcon("network", STAR_COPY.ribbon, () => { void this.host.viewOpeners.openStarMap(); });
    if (ribbon) localizedAttribute(ribbon, "aria-label", () => STAR_COPY.ribbon);
    // 学点新的 (main-area tab, big-goal-demo.html) on the big-goal routes (the scripted fake only for the demo fixture).
    this.host.registerView(LEARN_VIEW_TYPE, (leaf) => new LearnView(leaf, {
      api: () => this.host.viewOpeners.goalApi(),
      onCssChange: (fn) => this.host.workspaceEvents.onCssChange(fn),
      // The existing map the goal grows out of (the star map: K, the catalog and the goal membership).
      graph: () => this.host.wikiHost.wikiController().graphSource(),
      configured: () => this.host.wikiHost.wikiController().state.configured,
      // 上传附件: 个性化 · 资料's own upload (the original saved under <notes>/资料/) and its source routes.
      sources: {
        upload: (file) => this.host.wikiHost.wikiController().sourceAttach(file),
        follow: (id, on) => this.host.wikiHost.wikiController().sourceWatch(id, on),
        detail: (id) => this.host.wikiHost.wikiController().sourceDetail(id),
        editSections: (id, edits) => this.host.wikiHost.wikiController().sourceEditSections(id, edits),
      },
      writeFirstPage: (t, onPage) => this.host.viewOpeners.writeFirstPage(t, onPage),
      pageFromGoal: (pageId, mapId) => { this.host.wikiHost.wikiController().pageFromGoal(pageId, mapId); },
      pageRenamed: (pageId) => { void this.host.wikiHost.wikiController().pageRenamed(pageId); },
      // a page card's title, once its page has a section; 读懂这一篇: a unit read already, a 先补 chip's page
      openPage: (pageId) => { this.host.wikiHost.wikiController().openPageRow(pageId).catch(() => { ewNotice(WIKI_COPY.failed); }); },
      // the page cards fill as the wiki controller streams a page (its outline, each section done)
      writeProgress: (fn) => this.host.wikiHost.wikiController().onWriteProgress(fn),
      // 学习路径's block marks: GET /wiki/progress as the wiki read it last (the demo wiki has none)
      progress: () => { const w = this.host.wiki; return w !== null && !this.host.wikiDemo && w.state.progress.kind === "ready" ? w.state.progress.value : null; },
      onProgress: (fn) => this.host.wikiHost.wikiController().subscribe(fn),
      // 开始 (chat-first blocks): the goal goes to the 助手 (its tab opens) in a new conversation; the view follows its
      // goal_new rows.
      blocked: () => this.host.wikiHost.wikiController().blocked(),
      assistant: {
        start: (text, learn, materials) => {
          const chat = this.host.assistant.startGoalChat(text, learn, materials);
          if (chat !== null) void this.host.viewOpeners.openAssistant().catch((e: unknown) => { console.warn("EvoWiki: could not open the 助手 tab", e); });
          return chat;
        },
        onGoalRow: (fn) => this.host.assistant.onGoalRow(fn),
        pending: () => this.host.assistant.pendingGoal(),
        showGoal: (actionId) => {
          const shown = this.host.app.workspace.getLeavesOfType(LEARN_VIEW_TYPE)[0]?.view.containerEl.isShown() ?? false;
          if (shown) this.host.assistant.showGoalChat(actionId);
        },
        run: (actionId) => (actionId !== undefined ? this.host.assistant.goalRun(actionId) : this.host.assistant.currentGoal()) ?? null,
        resume: async () => {
          const run = await this.host.assistant.resumeGoal();
          // only the tab in front: a tab rebuilt behind the note he reads leaves his chat alone
          const shown = this.host.app.workspace.getLeavesOfType(LEARN_VIEW_TYPE)[0]?.view.containerEl.isShown() ?? false;
          if (run !== null && shown) { this.host.assistant.showGoalChat(run.actionId); void run.resumeDiagnosis(); }
          return run;
        },
        openGoal: (mapId) => this.host.assistant.openGoal(mapId),
        // the chat's diagnosis as 学点新的 shows it (told only when it changes: a stream's every delta is not)
        diag: () => this.host.assistant.diag(),
        onDiag: (fn) => {
          let seen = JSON.stringify(this.host.assistant.diag());
          return this.host.assistant.subscribe(() => { const now = JSON.stringify(this.host.assistant.diag()); if (now !== seen) { seen = now; fn(); } });
        },
        // 学点新的's list edits the waiting draft as the chat card did; 确认 / 取消 decide it
        draft: {
          move: (id, from, to) => { this.host.assistant.moveDraft(id, from, to); },
          remove: (id, k) => { this.host.assistant.removeDraft(id, k); },
          add: (id, title) => { this.host.assistant.addDraft(id, title); },
          rename: (id, k, title) => { this.host.assistant.renameDraft(id, k, title); },
          confirm: (id) => this.host.assistant.confirmAction(id),
          cancel: (id) => this.host.assistant.cancelAction(id),
        },
      },
    }));
    // Prompt 设置: one main-area tab per step, and one for 讲解方式 (app.js renderPrompt / renderRules).
    this.host.registerView(PROMPT_VIEW_TYPE, (leaf) => new PromptView(leaf, { controller: () => this.host.wikiHost.wikiController() }));
    // A page not written yet: its title, 目标 and 开始生成 (the write's note then opens in that tab).
    this.host.registerView(START_PAGE_VIEW_TYPE, (leaf) => new StartPageView(leaf, {
      start: (p) => {
        // The promise is returned: 开始生成 stays disabled until the start settles.
        if (p.pageId !== "") return this.host.wikiHost.wikiController().startPage(p.pageId, p.title, p.goal);
        return this.host.viewOpeners.writeFirstPage({ pathId: p.pathId ?? null, pageId: null, title: p.title, goal: p.goal, ...(p.key !== undefined ? { key: p.key } : {}) })
          .catch((e: unknown) => { ewNotice(e instanceof Error && e.message !== "" ? e.message : WIKI_COPY.failed); });
      } }));
    // 设置 (main-area tab, app.js renderSettings): the same content as the settings tab.
    this.host.registerView(SETTINGS_VIEW_TYPE, (leaf) => new SettingsView(leaf, this.host));
  }
}
