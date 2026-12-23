/** The plugin's 助手: the one assistant controller and its Obsidian host. */
import type { PluginHost } from "./host";
import { onModelsRefreshed } from "./shared";
import { renderMarkdown } from "../ui/render-markdown";
import { nodeStreamTransport } from "../api/transport-node-sse";
import { sourcesPort } from "../assistant/attachments";
import { AssistantClient } from "../assistant/client";
import { AssistantController } from "../assistant/controller";
import { createObsidianHost } from "../assistant/host";
import { mountEvouiBlock } from "../wiki/evoui/evoui-block";
import { ASSISTANT_VIEW_TYPE, AssistantView } from "../assistant/assistant-view";
import { recordStore } from "../assistant/session-store";
import { MAX_GOAL_RUNS } from "../settings";
import { ewNotice } from "../ui/ew-notice";
import { safeLocalStorage } from "../ui/safe-storage";
import { WIKI_COPY } from "../wiki/copy";
import { obsidianWikiHttp } from "../wiki/transport";
import { HttpWikiClient } from "../wiki/api";
import { LEARN_COPY } from "../wiki/learn/copy";
import { LEARN_VIEW_TYPE, LearnView } from "../wiki/learn/learn-view";
import { renderChatReview } from "../wiki/render-chat-review";
import { wikiActions } from "../wiki/wiring";


/** What the 助手 panels draw with (createObsidianHost plus the review hooks set here). */
export type AssistantHost = ReturnType<typeof createObsidianHost>;

export class AssistantWiring {
  constructor(private readonly host: PluginHost) {}


  /** onload: the one assistant controller, the host its panels draw with, and the old standalone view. */
  createAssistant(): AssistantHost {
    this.host.assistant = new AssistantController({
      // Tracked like the wiki's calls: a chat call that cannot reach the server shows 未连接到服务器, and the message it
      // could not send goes out once the server answers again (resendOffline).
      api: this.host.fixture?.assistant ?? new AssistantClient(() => ({ baseUrl: this.host.data.settings.serverUrl, userId: this.host.data.settings.userId }),
        { request: (req) => this.host.conn.track(obsidianWikiHttp.request(req)) },
        { stream: (req, onChunk) => this.host.conn.track(nodeStreamTransport.stream(req, onChunk)) }),
      store: recordStore(() => this.host.data.assistantSessions, () => this.host.saveData(this.host.data)),
      // 查看详情 on an action card: its result (a page at its section, a goal in 学点新的, 个性化 · 管理偏好)
      results: {
        openPage: (pageId, sectionId, blockId = null) => {
          const gen = this.host.settingsSide.currentAccountGen();
          const c = this.host.wikiHost.wikiController();
          void c.openWikiPage(pageId).then(() => {
            if (this.host.settingsSide.currentAccountGen() !== gen) return;
            if (blockId !== null) this.host.noteBlocks.revealBlock(blockId, sectionId);       // the component itself (C8), else its section
            else if (sectionId !== null) c.jumpToSection(sectionId);
          }, () => { if (this.host.settingsSide.currentAccountGen() === gen) ewNotice(WIKI_COPY.failed); });
        },
        openGoal: (actionId, mapId) => { void this.host.viewOpeners.openGoalResult(actionId, mapId); },
        openRules: () => { void this.host.settingsSide.openEngine("tab"); },
        openMemory: (slug) => { void this.host.settingsSide.openMemoryFile(slug); },
        openReview: (pageId) => { void this.host.wikiHost.wikiController().startChatReview(pageId); },
      },
      identity: () => ({ server: this.host.data.settings.serverUrl, user: this.host.data.settings.userId }),
      accountGen: () => this.host.settingsSide.currentAccountGen(),
      newId: () => crypto.randomUUID(),
      // An accepted 加入页面: the personal wiki re-reads that page and updates its wiki note (E3b). The demo wiki never
      // writes the vault, so nothing then; otherwise the real controller (built here if no wiki view was opened yet).
      pageEdited: (pageId) => { if (!this.host.wikiDemo) void this.host.wikiHost.wikiController().pageEditedElsewhere(pageId); },
      handEditFirst: (pageId) => (this.host.wikiDemo ? Promise.resolve(true) : this.host.wikiHost.wikiController().handEditFirst(pageId)),
      pageVersions: (pageId, sectionId) => (this.host.wikiDemo ? Promise.resolve(null) : this.host.wikiHost.wikiController().pageVersions(pageId, sectionId)),
      openCitation: (id, page) => this.host.wikiHost.wikiController().openSourceAt(id, page),
      // Chat attachments: uploaded as materials with use "ask" and the conversation's session (/wiki/sources).
      attachments: sourcesPort(this.host.fixture?.wiki ?? new HttpWikiClient(
        () => ({ baseUrl: this.host.data.settings.serverUrl, userId: this.host.data.settings.userId }), obsidianWikiHttp, nodeStreamTransport)),
      // An action card decided a ledger row: 个性化 re-reads it.
      ledgerChanged: () => {
        void this.host.wiki?.botLedgerChanged();
        if (!this.host.wikiDemo) void this.host.wikiHost.wikiController().reconcileBlockVisibility();
      },
      memoryForgotten: () => { if (!this.host.wikiDemo) void this.host.wikiHost.wikiController().reconcileBlockVisibility(); },
      // an in-page draft's 确认替换 / 取消: one decision with the page's bar
      decisions: this.host.draftDecisions,
      turnDone: () => {
        const learn = this.host.app.workspace.getLeavesOfType(LEARN_VIEW_TYPE)[0]?.view;
        if (learn instanceof LearnView) learn.refreshShownMap();
      },
      // The cards' pages are read on the wiki's writes clock, from its read of the live writes while it holds them.
      writes: this.host.writesRelay,
      // A goal confirmed in the chat goes on in the chat: its diagnosis, the first block, the first page (as 学点新的's).
      goals: {
        api: () => this.host.viewOpeners.goalApi(), writeFirstPage: (t, onPage) => this.host.viewOpeners.writeFirstPage(t, onPage),
        pageFromGoal: (pageId, mapId) => { this.host.wikiHost.wikiController().pageFromGoal(pageId, mapId); },
        changed: () => { this.host.wiki?.wikiChanged(); },
        created: (topic) => { this.host.wiki?.goalCreated(topic); },
        lastGoal: {
          load: () => safeLocalStorage().getItem(`evowikiLastGoal:${JSON.stringify([this.host.data.settings.serverUrl, this.host.data.settings.userId])}`),
          save: (id) => { safeLocalStorage().setItem(`evowikiLastGoal:${JSON.stringify([this.host.data.settings.serverUrl, this.host.data.settings.userId])}`, id); },
        },
        kept: recordStore(() => this.host.data.goalRuns, () => this.host.saveData(this.host.data), MAX_GOAL_RUNS),
        // 重新写 on the card after the chat's first page was stopped
        stoppedWrite: () => (this.host.wiki !== null && !this.host.wikiDemo ? this.host.wiki.state.stopped?.pageId ?? null : null),
        restartWrite: (pageId) => this.host.wikiHost.wikiController().restart(pageId),
        stopPage: (pageId) => (this.host.wikiDemo ? Promise.resolve(false) : this.host.wikiHost.wikiController().stopPage(pageId)),
        showDiagnosis: (other) => {
          void this.host.viewOpeners.openAssistant().catch((e: unknown) => { console.warn("EvoWiki: could not open the 助手 tab", e); });
          if (other) ewNotice(LEARN_COPY.errDiagnosing);
        },
      },
    });
    const assistantHost = createObsidianHost(this.host.app, (id) => this.host.wikiHost.conceptNameZh(id),
      (pageId) => { void this.host.wikiHost.wikiController().openWikiPage(pageId); },
      (pageId, actionId) => { if (!this.host.wikiDemo) void this.host.wikiHost.wikiController().openRevise(pageId, actionId); });
    assistantHost.reviewLive = () => this.host.wiki?.state.review.active === true;
    assistantHost.mountVisual = (el, blockJson) =>
      mountEvouiBlock(el, blockJson, this.host.noteBlocks.evouiPort(), this.host.noteBlocks.embedHub, { fence: "evoui", notePath: "" });
    assistantHost.reviewCard = (owner) => {
      const c = this.host.wikiHost.wikiController();
      // a reloaded chat: the round is read when its card is first drawn
      if (c.state.review.today.kind === "idle") queueMicrotask(() => { void c.init().then(() => c.refreshToday()); });
      return renderChatReview(c.state, { ...wikiActions(() => c), startReview: () => void c.startChatReview() },
        { renderMarkdown: (el, md) => { void renderMarkdown(this.host.app, md, el, owner); }, names: c.names });
    };
    // The old standalone view stays registered (a saved layout may restore it); nothing opens it any more.
    this.host.registerView(ASSISTANT_VIEW_TYPE, (leaf) => new AssistantView(leaf, this.host.assistant, assistantHost));
    // refresh the open assistant model picker whenever provider keys change or models are probed in settings.
    this.host.register(onModelsRefreshed(() => {
      if (this.host.assistant) void this.host.assistant.loadModels();
    }));
    return assistantHost;
  }
}
