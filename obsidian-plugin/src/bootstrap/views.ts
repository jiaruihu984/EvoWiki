/** The plugin's views: start-up, the sidebar, 知识图谱, 学点新的 and the goal flow they share. */
import { type App, MarkdownView, View, type WorkspaceLeaf } from "obsidian";
import { detachRemovedViews } from "../removed-views";
import { ewNotice } from "../ui/ew-notice";
import { WIKI_COPY } from "../wiki/copy";
import { obsidianWikiHttp } from "../wiki/transport";
import { tr } from "../i18n";
import { WIKI_VIEW_TYPE } from "../wiki/wiki-view";
import type { GraphSource } from "../wiki/graph/store";
import type { PathEditIn } from "../wiki/schema";
import type { GoalProgressHost } from "../wiki/graph/goal-progress";
import { STARMAP_VIEW_TYPE, StarMapView } from "../wiki/graph/starmap-view";
import { FakeGoalApi, FixtureGoalApi } from "../wiki/learn/goal-fake";
import { type GoalApi, HttpGoalApi } from "../wiki/learn/goal-api";
import { LEARN_VIEW_TYPE, LearnView } from "../wiki/learn/learn-view";
import type { PluginHost } from "./host";


export class ViewOpeners {
  constructor(private readonly host: PluginHost) {}

  startAfterLayout(trustDialog: Element | null): void {
    const start = (): void => {
      // Trust opens Community plugins (a separate window on desktop) before dismissing its dialog.
      // Modal.open() uses the active window. Return to the vault before presenting first-run setup.
      if (trustDialog) {
        const { setting } = this.host.app as App & { setting: { activeTab: { id: string } | null; close(): void } };
        if (setting.activeTab?.id === "community-plugins") setting.close();
      }
      // Re-enable restores the emptied sidebar leaf after onload returns. Look it up on the next turn.
      const timer = window.setTimeout(() => {
        detachRemovedViews(this.host.app.workspace);
        void this.host.account.init(() => this.openWikiOnStart()).then(() => {
          this.host.workspaceEvents.markSeen();
        });
      }, 0);
      this.host.register(() => window.clearTimeout(timer));
    };
    if (!trustDialog?.isConnected) { start(); return; }
    const observer = new MutationObserver(() => {
      if (trustDialog.isConnected) return;
      observer.disconnect();
      start();
    });
    observer.observe(trustDialog.ownerDocument.body, { childList: true });
    this.host.register(() => observer.disconnect());
  }

  /**
   * app.js boot: on start the right sidebar shows the EvoWiki view on 今天, without taking the focus from the note. The
   * note active now counts as already shown (switching to it later is no note change: 助手 waits for another note).
   */
  async openWikiOnStart(): Promise<void> {
    const ws = this.host.app.workspace;
    try {
      const active = ws.getActiveViewOfType?.(MarkdownView) ?? null;
      this.host.noteActivation.ready(active?.leaf ?? null, active?.file?.path ?? null);
      const existing = ws.getLeavesOfType(WIKI_VIEW_TYPE)[0];
      const leaf = existing ?? ws.getRightLeaf(false);
      if (!leaf) throw new Error("No right sidebar leaf");
      if (!existing) await leaf.setViewState({ type: WIKI_VIEW_TYPE, active: false });
      const wiki = this.host.wikiHost.wikiController();
      wiki.setTab("today");
      void wiki.refreshToday();   // 待办事项 reads the Bot list too; init does not
      await ws.revealLeaf(leaf);
      // revealLeaf may make the sidebar leaf active: the focus goes back to the note the user was in.
      if (active !== null && ws.getActiveViewOfType?.(View)?.leaf !== active.leaf) ws.setActiveLeaf(active.leaf, { focus: true });
      // The note restored with the layout opened before the plugin listened: the wiki follows it now (no file-open comes).
      if (active?.file) this.host.workspaceEvents.followWikiNote(active.file);
    } catch (e) {
      console.warn("EvoWiki: could not open the sidebar", e);
      ewNotice(tr("startup.sidebarOpenFailed"), { label: WIKI_COPY.retry, run: () => { void this.openWikiOnStart(); } });
    }
  }

  /** Opens the wiki in the right sidebar. Switching between real and demo closes the open wiki leaf first (only one). */
  async openWiki(demo: boolean): Promise<void> {
    if (this.host.wiki === null || demo !== this.host.wikiDemo) {
      this.host.app.workspace.getLeavesOfType(WIKI_VIEW_TYPE).forEach((l) => l.detach());
      this.host.checkHub.set(null);
      this.host.wiki?.dispose();
      this.host.wiki = null;
      this.host.writesRelay.use(null);
      this.host.wikiDemo = demo;
    }
    const existing = this.host.app.workspace.getLeavesOfType(WIKI_VIEW_TYPE)[0];
    const leaf = existing ?? this.host.app.workspace.getRightLeaf(false);
    if (!leaf) return;
    if (!existing) await leaf.setViewState({ type: WIKI_VIEW_TYPE, active: true });
    await this.host.app.workspace.revealLeaf(leaf);
    // Coming back to a long-lived controller: 今天 re-reads its review list and paths (init skips what is loaded).
    if (existing) void this.host.wikiHost.wikiController().refreshToday();
    // Back on the real wiki: the note in the editor (not followed while the demo was open) is followed now.
    if (!this.host.wikiDemo) this.host.workspaceEvents.followPending();
  }

  /**
   * 打开陪读助手 / 问陪读助手: opens (or reveals) the wiki sidebar, keeping whichever wiki (real or demo) is open, and
   * switches it to the 助手 tab. The old standalone assistant view is never opened.
   */
  async openAssistant(): Promise<void> {
    await this.openWiki(this.host.wiki !== null && this.host.wikiDemo);
    this.host.wikiHost.wikiController().setTab("assistant");
  }

  /**
   * Opens the 知识星图 in a main-area tab; an open one is focused instead of opening a second. `goal`: a goal's map id
   * focuses it, null clears the focus (the 今天 thumbnail); absent leaves the map as it is.
   */
  async openStarMap(goal?: string | null): Promise<void> {
    const existing = this.host.app.workspace.getLeavesOfType(STARMAP_VIEW_TYPE)[0];
    const leaf = existing ?? this.host.app.workspace.getLeaf("tab");
    if (!existing) await leaf.setViewState({ type: STARMAP_VIEW_TYPE, active: true });
    await this.host.app.workspace.revealLeaf(leaf);
    if (goal === undefined) return;
    await leaf.loadIfDeferred?.();
    if (leaf.view instanceof StarMapView) leaf.view.focusOn(goal);
  }

  /** `fresh`: nothing typed means a new goal (新建目标), not the goal showing. */
  async openLearn(topic: string, fresh = false): Promise<void> {
    const ws = this.host.app.workspace;
    let leaf = ws.getLeavesOfType(LEARN_VIEW_TYPE)[0];
    if (!leaf) {
      leaf = ws.getLeaf("tab");
      await leaf.setViewState({ type: LEARN_VIEW_TYPE, active: true });
    }
    await ws.revealLeaf(leaf);
    // A deferred tab (restored from the layout, never shown) has no LearnView yet: load it, or the topic would be lost and
    // the view would open on its own default.
    await leaf.loadIfDeferred?.();
    ws.setActiveLeaf(leaf, { focus: true });      // revealLeaf only brings it forward: leaving it for a note must be a leaf change
    const view = leaf.view;
    if (!(view instanceof LearnView)) return;
    if (fresh && topic.trim() === "") view.newGoal();
    else view.openTopic(topic);
  }

  /** An existing goal's persistent path, from Today or a saved goal card. */
  async openGoal(mapId: string, nodeId?: string): Promise<void> {
    await this.openLearn("");
    const view = this.host.app.workspace.getLeavesOfType(LEARN_VIEW_TYPE)[0]?.view;
    if (view instanceof LearnView) {
      if (nodeId !== undefined) await view.showGoalNode(mapId, nodeId);
      else await view.showGoal(mapId);
    }
  }

  /**
   * 学点新的 (开始 / a recommendation / the command): opens the tab, or reveals the open one, with `topic` prefilled.
   * A different topic starts a fresh flow; an empty or the same topic keeps the running one.
   */
  /** Goal-card details reopen the persistent learning path, including after the in-memory run is gone. */
  async openGoalResult(actionId: string, mapId: string | null): Promise<void> {
    const run = this.host.assistant.goalRun(actionId);
    if (run === undefined) { if (mapId !== null) await this.openGoal(mapId); return; }
    await this.openLearn("");
    const view = this.host.app.workspace.getLeavesOfType(LEARN_VIEW_TYPE)[0]?.view;
    if (view instanceof LearnView) view.showRun(run);
  }

  /** A goal's next block: the chat's run of that map goes on (the 助手 tab shows it). */
  async continueGoal(mapId: string, region: string | null = null): Promise<void> {
    const run = await this.host.assistant.openGoal(mapId);
    if (run === null) throw new Error(WIKI_COPY.failed);
    await this.openAssistant();
    await this.openLearn("");
    const view = this.host.app.workspace.getLeavesOfType(LEARN_VIEW_TYPE)[0]?.view;
    if (view instanceof LearnView) view.showRun(run);
    await this.host.assistant.continueGoal(mapId, region);
  }

  /** What 今天's goal rows need: the graph, opening 知识图谱 on a goal, opening a page (a plain GET, never a write), the connection. */
  goalProgressHost(): GoalProgressHost {
    return {
      progress: () => { const p = this.host.wiki?.state.progress; return p?.kind === "ready" ? p.value : null; },
      followStep: (step) => { void this.host.wikiHost.wikiController().followStep(step); },
      source: () => this.host.wikiHost.wikiController().graphSource(),
      openGoal: (id) => { void this.openGoal(id); },
      configured: () => this.host.wikiHost.wikiController().state.configured,
      offline: () => !this.host.wikiDemo && this.host.conn.state === "offline",
      // The graph also changes with the ledger (an action applied / undone) and when a page write ends: read it again then.
      stamp: () => {
        const a = this.host.wiki?.state.bot.actions;
        const rows = a && a.kind === "ready" ? a.value.map((r) => `${r.action_id}:${r.status}`).join(",") : "";
        const live = (this.host.wiki?.graphSource().writes?.snapshot() ?? []).map((w) => `${w.page_id}:${w.state}`).join(",");
        return `${rows}|${live}`;
      },
      onChange: (fn) => {
        const offs = [this.host.wiki?.subscribe(fn), this.host.wiki?.graphSource().writes?.subscribe(fn)];
        return () => { for (const off of offs) off?.(); };
      },
    };
  }

  /**
   * The wiki sidebar leaf on screen: a reloaded plugin can leave more than one wiki leaf in the saved layout, and only the
   * shown one has the rows to scroll to or focus (the first one otherwise).
   */
  wikiLeaf(): WorkspaceLeaf | undefined {
    const leaves = this.host.app.workspace.getLeavesOfType(WIKI_VIEW_TYPE);
    // a leaf being set up has no view yet
    const el = (l: WorkspaceLeaf): HTMLElement | undefined => (l.view as typeof l.view | undefined)?.containerEl;
    return leaves.find((l) => el(l)?.isConnected && el(l)?.offsetParent !== null) ?? leaves[0];
  }

  /**
   * 学点新的's goal API: the big-goal routes on the server in the settings (read per request). With plugin data
   * `fixture: "demo"` the scripted fake (goal-fake.ts) answers only the screenshot goal 「我要学机器学习」; any other goal
   * still goes to the server (FixtureGoalApi).
   */
  /**
   * 生成第一页 (学点新的, and a goal confirmed in the chat): the wiki controller writes the first page and opens it. `onPage`:
   * the page's id once known, before its note opens.
   */
  async writeFirstPage(t: { pathId: string | null; pageId: string | null; title: string; goal: string; key?: string },
    onPage?: (pageId: string) => void): Promise<void> {
    const c = this.host.wikiHost.wikiController();
    // the note opens with its first section written, and the rest fills in front of him: the text is there long before the visuals
    if (t.pathId !== null) await c.learnFirstPage(t.pathId, onPage, true, t.key);
    else if (t.pageId !== null) await c.learnWritePage(t.pageId, t.title, t.goal, onPage, true);
  }

  goalApi(): GoalApi {
    const http = new HttpGoalApi(() => ({ baseUrl: this.host.data.settings.serverUrl, userId: this.host.data.settings.userId }), obsidianWikiHttp);
    return __EVOWIKI_DEV__ && this.host.fixture !== null ? new FixtureGoalApi(new FakeGoalApi(), http) : http;
  }

  /** The 知识图谱 page's graph, resolved per call: a reset or the demo switch builds a new controller. */
  graphSource(): GraphSource {
    const c = (): GraphSource => this.host.wikiHost.wikiController().graphSource();
    const src = {
      isOffline: () => c().isOffline(),
      load: () => c().load(),
      split: (id: string) => c().split(id),
      want: (id: string, mapId: string) => c().want(id, mapId),
      editPath: (pathId: string, edit: PathEditIn) => c().editPath(pathId, edit),
      splitRow: (pathId: string, key: string) => c().splitRow(pathId, key),
      undoSplitRow: (pathId: string, key: string, changeId: string) => c().undoSplitRow(pathId, key, changeId),
      kChanged: (fn: () => void) => c().kChanged?.(fn) ?? (() => undefined),
      // The shared background writes watcher (real wiki only): the rows' live status.
      writes: {
        snapshot: () => c().writes?.snapshot() ?? null,
        subscribe: (fn: () => void) => c().writes?.subscribe(fn) ?? (() => undefined),
        lookup: (ids: string[]) => c().writes?.lookup(ids) ?? Promise.resolve([]),
      },
    };
    return Object.defineProperty(src, "demo", { get: () => this.host.wikiDemo, enumerable: true }) as GraphSource;
  }
}
