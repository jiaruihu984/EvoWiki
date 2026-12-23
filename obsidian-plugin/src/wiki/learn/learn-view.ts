import { ItemView, type ViewStateResult, type WorkspaceLeaf } from "obsidian";
import { labelNode } from "../../i18n";
import { el } from "../../ui/ew";
import { readColors } from "../colors";
import { type GraphCloudHandle } from "../graph/sigma-cloud";
import { goalCloud } from "./goal-cloud";
import { type Scene } from "../graph/scene";
import { graphBus } from "../graph/bus";
import { LEARN_COPY } from "./copy";
import { type LearnScene } from "./learn-scene";
import { type LearnFlow, nodeOf } from "./learn-flow";
import type { LearnHost, LearnRun } from "./learn-view-ports";
import { LearnContext } from "./learn-context";

export const LEARN_VIEW_TYPE = "evowiki-learn";

export type { LearnAssistant, LearnDiag, LearnDraftOps, LearnHost, LearnRun, LearnSources, RoughMark } from "./learn-view-ports";

export { goalTopic } from "./learn-view-shared";

/** 学点新的: the goal form, its blocks and path beside the knowledge cloud; drawn by its parts (learn-view-*.ts) over one LearnContext. */
export class LearnView extends ItemView {
  private pgUnsub: (() => void) | null = null;
  private readonly cleanups: (() => void)[] = [];
  private readonly ctx = new LearnContext(this.host, () => { this.app?.workspace.requestSaveLayout?.(); });

  constructor(leaf: WorkspaceLeaf, readonly host: LearnHost) { super(leaf); }

  getViewType(): string { return LEARN_VIEW_TYPE; }
  getDisplayText(): string { return LEARN_COPY.title; }
  override getIcon(): string { return "sparkles"; }

  get state(): LearnFlow | null { return this.ctx.flow; }
  /** The cloud (tests). */
  get cloudHandle(): GraphCloudHandle | null { return this.ctx.cloud; }
  /** What the cloud draws now (tests). */
  get cloudScene(): LearnScene | null { return this.ctx.scene; }

  override onOpen(): Promise<void> {
    this.pgUnsub?.();
    this.pgUnsub = this.host.writeProgress?.((p) => { this.ctx.pgStream.set(p.pageId, p); this.ctx.pages.paintPages(); this.ctx.pages.schedulePages(); }) ?? null;
    // a new progress read: the path card's block marks (not while a menu or a rename box is open)
    let seen = this.host.progress?.() ?? null;
    const offProgress = this.host.onProgress?.(() => {
      const now = this.host.progress?.() ?? null;
      if (now === seen) return;
      seen = now;
      if (this.ctx.menuKey === null && this.ctx.editKey === null) this.ctx.panel.render();
    });
    if (offProgress) this.cleanups.push(offProgress);
    const root = el("div", "learn"); root.className = "ew ew-learn";
    const app = el("div", "app");
    const panel = el("div", "panel");
    const wrap = el("div", "cloudwrap");
    const box = el("div", "sigma");
    const tip = el("div", "tip"); tip.hidden = true;
    const empty = el("div", "cloud-empty", () => (LEARN_COPY.empty)); empty.hidden = true;
    const legend = el("div", "legend");
    const item = (band: "known" | "shaky" | "gap", label: () => string): HTMLElement => {
      const sp = el("span"); const i = el("i"); i.style.background = `var(--${band})`; sp.append(i, labelNode(label)); return sp;
    };
    legend.append(item("known", () => LEARN_COPY.legendKnown), item("shaky", () => LEARN_COPY.legendShaky), item("gap", () => LEARN_COPY.legendGap));
    // while the server places a new goal on the map (graphPlaces), the map is not blank and silent: it says what it waits for
    const loading = el("div", "cloud-empty cloud-loading", () => (LEARN_COPY.placesLoading)); loading.hidden = true;
    wrap.append(box, empty, tip, legend, loading);
    app.append(panel, wrap);
    root.append(app);
    this.contentEl.replaceChildren(root);
    this.ctx.els = { root, panel, tip, empty, loading };
    this.ctx.C = readColors(root);
    this.ctx.cloud = goalCloud(box, {
      root, scene: () => this.ctx.scene, background: "mastery",
      enter: (region) => this.ctx.cloudView.enterRegion(region),
      canEnter: (region) => nodeOf(this.ctx.flow?.state.map ?? null, region) !== undefined && this.ctx.cloudView.enterable(),
      hover: (h) => { this.ctx.cloudView.hover(h); },
    });
    this.cleanups.push(this.host.onCssChange(() => { this.ctx.cloudView.recolor(); }));
    const offDiag = this.host.assistant?.onDiag?.(() => { if (this.ctx.menuKey === null && this.ctx.editKey === null) this.ctx.panel.render(); else this.ctx.cloudView.syncCloud(); });
    if (offDiag) this.cleanups.push(offDiag);
    if (this.host.assistant) {
      const a = this.host.assistant;
      this.cleanups.push(a.onGoalRow((row) => {
        const f = this.ctx.flow;
        // 确认: the goal goes on in the chat (one flow); this view shows that run
        if (this.ctx.run === null && f !== null && row.phase === "live" && row.actionId === f.state.actionId && row.key === f.state.chat) {
          const run = a.run(row.actionId);
          if (run !== null) { this.ctx.panel.attachRun(run); return; }
        }
        // a goal confirmed on its card in the chat (asked for there, or a draft read back): this view goes to it
        if (row.phase === "live" && row.result !== null && this.ctx.run?.actionId !== row.actionId) {
          const run = a.run(row.actionId);
          if (run !== null) { this.ctx.panel.attachRun(run); return; }
        }
        f?.goalRow(row);
      }));
    }
    // the demo: a click outside the menu closes it; Escape closes the menu or the rename box
    const doc = root.ownerDocument;
    const onClick = (e: MouseEvent): void => {
      if (this.ctx.menuKey === null) return;
      // instanceOf, not instanceof: the click may come from a pop-out window (another realm)
      if (e.targetNode?.instanceOf(Element) && e.targetNode.closest(".ew-menu, .ew-more") !== null) return;
      this.ctx.menuKey = null; this.ctx.panel.render();
    };
    const onKey = (e: KeyboardEvent): void => {
      if (e.key !== "Escape" || (this.ctx.menuKey === null && this.ctx.editKey === null)) return;
      this.ctx.menuKey = null; this.ctx.editKey = null; this.ctx.panel.render();
    };
    doc.addEventListener("click", onClick); doc.addEventListener("keydown", onKey);
    this.cleanups.push(() => { doc.removeEventListener("click", onClick); doc.removeEventListener("keydown", onKey); });
    // another tab changed the graph: read it now (a view on screen should not wait for its next redraw)
    this.cleanups.push(graphBus.subscribe((from) => { this.ctx.graphDirty = true; if (this.ctx.els !== null && from !== this.ctx.store) this.ctx.cloudView.bindStore(); }));
    this.ctx.cloudView.bindStore();
    const topic = this.ctx.pendingTopic ?? "";
    this.ctx.pendingTopic = null;
    const asked = this.ctx.pendingRun, wantsNew = this.ctx.pendingNew, mapId = this.ctx.pendingMap;
    this.ctx.pendingRun = null; this.ctx.pendingNew = false;
    if (mapId !== null) return this.ctx.cloudView.showGoal(mapId);
    // reopened (or after a reload): the goal the chat drives, as the server has it; a new topic starts a new goal
    const run = asked ?? (topic === "" && !wantsNew ? this.host.assistant?.run() ?? null : null);
    if (run !== null) this.ctx.panel.attachRun(run);
    else {
      this.ctx.cloudView.fresh(topic);
      // after a reload: the goal the server has the learner on, unless something was typed or started meanwhile
      const fresh = this.ctx.flow;
      if (topic === "" && !wantsNew) void this.ctx.panel.restoreGoal(fresh);
    }
    return Promise.resolve();
  }

  /** A chat turn ended: it may have edited this path (edit_path_blocks), so the map is read again. */
  refreshShownMap(): void { void this.ctx.flow?.refreshMap(); }

  override onClose(): Promise<void> {
    this.ctx.pages.dispose();
    this.pgUnsub?.(); this.pgUnsub = null;
    this.ctx.pgStream.clear(); // A closed view cannot observe the stream ending.
    for (const stop of this.ctx.sorts.splice(0)) stop();
    this.ctx.menuStop?.(); this.ctx.menuStop = null;
    this.ctx.cloud?.destroy(); this.ctx.cloud = null;
    for (const c of this.cleanups.splice(0)) c();
    this.ctx.cloudView.dispose();
    this.ctx.unsub?.(); this.ctx.unsub = null;
    if (this.ctx.run === null) this.ctx.flow?.dispose();
    this.ctx.flow = null; this.ctx.run = null;
    this.ctx.materials.dropMat();
    this.ctx.els = null;
    return Promise.resolve();
  }

  /** Opened by 想学点新的 · 开始 / a recommendation / the command: a different topic starts a fresh flow; none keeps the flow. */
  /** Not `open`: Obsidian's View.open(containerEl) is its own lifecycle method. */
  /** 查看详情 of a goal card: this view shows that goal's run (its blocks, its path). */
  get shownRunId(): string | null { return this.ctx.run?.actionId ?? null; }

  override getState(): Record<string, unknown> { return { mapId: this.ctx.pendingMap ?? this.ctx.flow?.state.map?.map_id ?? null }; }

  override async setState(state: unknown, result: ViewStateResult): Promise<void> {
    const mapId = (state as { mapId?: unknown } | null)?.mapId;
    if (typeof mapId === "string" && mapId !== "") this.ctx.pendingMap = mapId;
    await super.setState(state, result);
    if (this.ctx.els !== null && this.ctx.pendingMap !== null) await this.ctx.cloudView.showGoal(this.ctx.pendingMap);
  }

  /** The existing map the cloud draws now (tests). */
  get existing(): Scene | null { return this.ctx.kData; }

  // What the plugin (commands, the chat, the goal flow) asks of the view: handed to its parts.
  render(): void { this.ctx.panel.render(); }
  showGoal(mapId: string): Promise<void> { return this.ctx.cloudView.showGoal(mapId); }
  showGoalNode(mapId: string, nodeId: string): Promise<void> { return this.ctx.cloudView.showGoalNode(mapId, nodeId); }
  showRun(run: LearnRun): void { this.ctx.cloudView.showRun(run); }
  newGoal(): void { this.ctx.cloudView.newGoal(); }
  openTopic(topic: string): void { this.ctx.cloudView.openTopic(topic); }
  enterRegion(id: string): boolean { return this.ctx.cloudView.enterRegion(id); }

}
