/** The learn view's goal picture: which goal shows, the knowledge cloud, its regions and hover. */
import { el } from "../../ui/ew";
import { ewNotice } from "../../ui/ew-notice";
import { readColors } from "../colors";
import { tipSpot, type Hover } from "../graph/sigma-cloud";
import { goalScene, goalTints } from "./goal-cloud";
import { GRAPH_COPY } from "../graph/copy";
import { buildScene, type Scene } from "../graph/scene";
import { GraphStore, type GraphSource } from "../graph/store";
import { errorText } from "../format";
import type { GoalMapOut, GraphPlacesOut } from "../schema";
import { LEARN_COPY } from "./copy";
import { pickTopic, TOPICS } from "./goal-fake";
import { draftMap, type DraftBlock, LearnFlow, nodeOf, regionsOf, topRegions } from "./learn-flow";
import { NO_K } from "./learn-view-shared";
import type { LearnRun } from "./learn-view-ports";
import type { LearnContext } from "./learn-context";

export class LearnCloud {
  /** A row request can span several renders, including the reads before a page write gets an id. */
  private readonly pendingRows = new Set<LearnFlow>();
  private askFramed: string | null = null;
  private drawnFrom: { k: Scene | null; map: GoalMapOut | null; tint: string; places: GraphPlacesOut | null } | null = null;
  private places: GraphPlacesOut | null = null;
  private placesKey = "";
  /** The goal map and how many of its points the camera last framed (a new or grown map is framed again). */
  private framed: { id: string; n: number } | null = null;
  private goalOpen = 0;
  private storeSource: GraphSource | null = null;
  private unsubStore: (() => void) | null = null;
  /** The graph kData was built from. */
  private kFrom: object | null = null;
  private draftDrawn: { blocks: readonly DraftBlock[]; map: GoalMapOut } | null = null;

  constructor(private readonly ctx: LearnContext) {}

  /** The view closed: the graph store goes. */
  dispose(): void {
    this.unsubStore?.(); this.unsubStore = null; this.ctx.store?.dispose(); this.ctx.store = null; this.storeSource = null;
  }

  /** A saved goal always opens the existing learning-path view, including after the chat run has left memory. */
  async showGoal(mapId: string): Promise<void> {
    this.ctx.pendingMap = mapId;
    if (this.ctx.els === null) return;
    const version = ++this.goalOpen;
    try {
      const run = await this.ctx.host.assistant?.openGoal?.(mapId);
      if (version !== this.goalOpen || this.ctx.els === null) return;
      if (run === null || run === undefined) { ewNotice(LEARN_COPY.errGoalLost); return; }
      this.ctx.pendingMap = null;
      this.ctx.panel.attachRun(run);
    } catch (err) {
      if (version === this.goalOpen && this.ctx.els !== null) ewNotice(errorText(err));
    }
  }

  /** Reveal an existing node and its ancestors using reads only. Learning starts from its own button. */
  async showGoalNode(mapId: string, nodeId: string): Promise<void> {
    await this.showGoal(mapId);
    const flow = this.ctx.flow;
    if (flow?.state.map?.map_id !== mapId) return;
    const node = nodeOf(flow.state.map, nodeId);
    if (!node) { ewNotice(LEARN_COPY.errEnterGone); return; }
    this.ctx.collapsedAt = null;
    const reveal = node.path_id !== null || node.page_id !== null ? node : node.parent === null ? undefined : nodeOf(flow.state.map, node.parent);
    if (reveal) await flow.showEntered(reveal.id, { draftId: null, pathId: null, pageId: null });
    if (this.ctx.flow !== flow) return;
    this.ctx.panel.render();
    const row = [...(this.ctx.els?.panel.querySelectorAll<HTMLElement>("[data-region], [data-part]") ?? [])]
      .find((e) => e.dataset.region === nodeId || e.dataset.part === nodeId);
    row?.scrollIntoView?.({ block: "nearest" });
  }

  showRun(run: LearnRun): void {
    this.goalOpen++; this.ctx.pendingMap = null;
    if (this.ctx.els === null) { this.ctx.pendingRun = run; return; }
    if (this.ctx.run !== run) this.ctx.panel.attachRun(run);
  }

  /** 新建目标 (the command, 学点新的 with nothing typed, the goal card's button): the empty form, whatever goal is showing. A form he has started stays; the goal it left goes on in the chat. */
  newGoal(): void {
    this.goalOpen++; this.ctx.pendingMap = null;
    if (this.ctx.els === null) { this.ctx.pendingNew = true; return; }
    const S = this.ctx.flow?.state;
    if (!S || this.ctx.run !== null || S.stage !== "goal") this.fresh("");
    this.ctx.newAsked = this.ctx.flow;       // a restore still on its way does not take its place
  }

  openTopic(topic: string): void {
    this.goalOpen++; this.ctx.pendingMap = null;
    const t = topic.trim();
    if (this.ctx.els === null) { this.ctx.pendingTopic = t; return; }
    if (this.ctx.flow === null || (t !== "" && (this.ctx.run !== null || t !== this.ctx.flow.state.topic || this.ctx.flow.state.stage !== "goal"))) this.fresh(t);
  }

  /** Follows the host's graph source (the wiki controller may have been rebuilt) and keeps kData in step with it. */
  bindStore(): void {
    const source = this.ctx.host.graph?.() ?? null;
    if (source !== this.storeSource) {
      this.unsubStore?.(); this.ctx.store?.dispose();
      this.storeSource = source;
      this.ctx.store = source ? new GraphStore(source) : null;
      this.unsubStore = this.ctx.store?.subscribe(() => { this.updateK(); }) ?? null;
      this.ctx.graphDirty = true;
    }
    this.updateK();
    const store = this.ctx.store;
    if (!store || !this.ctx.graphDirty || !(this.ctx.host.configured?.() ?? true)) return;
    this.ctx.graphDirty = false;
    void store.refresh().then(() => {
      if (this.ctx.store === store && (store.state.status === "error" || store.state.stale)) this.ctx.graphDirty = true;
    });
  }

  /** The existing map: the 知识图谱's graph once read; none when there is none / it failed / the wiki is not set up. */
  private updateK(): void {
    const st = this.ctx.store?.state;
    if (!this.ctx.store || !st || !(this.ctx.host.configured?.() ?? true)) this.ctx.kData = NO_K;
    else if (st.graph !== null) { if (st.graph !== this.kFrom) { this.kFrom = st.graph; this.ctx.kData = buildScene(st.graph); } }
    else this.ctx.kData = st.status === "error" ? NO_K : st.status === "ready" ? NO_K : null;
    this.syncCloud();
  }

  /**
   * The cloud follows the existing map and the goal map: a new scene when either changed; the camera frames the goal's
   * points when the goal map is new or grew, and goes back to the whole map when there is none; the region being learned
   * has its names written; with nothing to draw (K read and empty, no goal), the empty line.
   */
  syncCloud(): void {
    const els = this.ctx.els, cloud = this.ctx.cloud;
    if (els === null || cloud === null) return;
    const k = this.ctx.kData, requested = this.ctx.flow ? this.cloudMap() : null;
    // New blocks enter the picture at their canonical places, never in a temporary row.
    const placed = this.askPlaces(requested);
    const map = placed ? requested : null;
    els.loading.hidden = placed || requested === null;
    // a block drawn as its own point takes its row's colour (a 摸底 tap shows there at once, then fades with the map)
    const tint = goalTints(map, this.ctx.host.assistant?.diag?.() ?? null);
    const tintKey = JSON.stringify([...tint]);
    if (this.drawnFrom?.k !== k || this.drawnFrom.map !== map || this.drawnFrom.tint !== tintKey || this.drawnFrom.places !== this.places) {
      this.drawnFrom = { k, map, tint: tintKey, places: this.places };
      this.ctx.scene = goalScene(k, map, this.places, this.goalTitle(map), this.ctx.host.assistant?.diag?.() ?? null);
      cloud.setScene(this.ctx.scene.scene);
      const goal = [...this.ctx.scene.goalDots], id = map?.map_id ?? "";
      if (goal.length === 0) { if (this.framed !== null) cloud.fit(); this.framed = null; }
      // the goal's new points: the map stays as it is, the camera goes there
      else {
        // another goal: the camera is the view's again
        if (this.framed?.id !== id) { cloud.fit(); this.ctx.picked = null; this.ctx.pickFramed = null; }
        // each new scene: the server's places can land after the first, and move what is framed
        // (a row clicked in 学习路径 keeps the camera on its block: framed again below, on the new scene)
        if (this.ctx.picked !== null) this.ctx.pickFramed = null;
        else if (this.askFramed === null) cloud.frame(goal, this.ctx.flow?.state.entered ? "block" : "top");
        this.framed = { id, n: goal.length };
      }
    }
    els.empty.hidden = requested !== null || !(k !== null && this.ctx.scene!.scene.order.length === 0);
    const learning = new Set(map ? regionsOf(map).filter((r) => r.state === "expanded").map((r) => r.id) : []);
    const entered = this.ctx.flow?.state.entered?.region;
    if (entered) learning.add(entered);
    const lit = new Set([...this.ctx.scene!.goalOf].filter(([, r]) => learning.has(r)).map(([id]) => id));
    // the block being asked in the chat pulses (its own point, or its group's points)
    const asking = this.ctx.path.asking();
    const mine = asking === null ? [] : [...this.ctx.scene!.goalOf].filter(([id, r]) => r === asking && this.ctx.scene!.goalDots.has(id)).map(([id]) => id);
    const pulse = new Set(mine.includes(asking!) ? [asking!] : mine.slice(0, 1));
    // the camera goes to the block being asked, at the level where a block and its points show
    if (asking !== this.askFramed) { this.askFramed = asking; cloud.frame(mine.length > 0 ? mine : [...this.ctx.scene!.goalDots], mine.length > 0 ? "block" : "top", mine.length > 0); }
    // a row clicked in 学习路径: the camera centres its block; a point inside the block is lit
    const picked = this.ctx.picked !== null && this.ctx.scene!.goalOf.has(this.ctx.picked) ? this.ctx.picked : null;
    const block = picked === null ? null : this.ctx.scene!.goalOf.get(picked) ?? picked;
    if (picked !== this.ctx.pickFramed) {
      this.ctx.pickFramed = picked;
      const dots = [...this.ctx.scene!.goalOf].filter(([id, r]) => r === block && this.ctx.scene!.goalDots.has(id)).map(([id]) => id);
      if (dots.length > 0) cloud.frame(dots, "block", true);
    }
    // the goal framed: the rest of the map stands back, its names give way
    cloud.setState({ sel: picked !== null && picked !== block ? picked : null, focus: this.ctx.scene!.goalDots.size > 0 ? this.ctx.scene!.goalDots : null, lit, pulse });
  }

  /** The intake's summarized title, carried on both proposal and saved maps. */
  private goalTitle(map: GoalMapOut | null): string {
    return map?.title.trim() ?? "";
  }

  /** Read canonical places once per goal/block set; keep the existing map while they are pending or failed. */
  private askPlaces(map: GoalMapOut | null): boolean {
    const api = this.ctx.flow ? this.ctx.host.api() : null;
    if (!map) { this.placesKey = ""; this.places = null; return true; }
    if (!api?.graphPlaces) return true;
    const blocks = topRegions(map).map((r) => ({ id: r.id, name: r.name, scope: r.scope }));
    if (blocks.length === 0) return true;
    const key = JSON.stringify([map.map_id, blocks]);
    if (key === this.placesKey) return this.places !== null;
    this.placesKey = key;
    this.places = null;
    void api.graphPlaces(blocks).then((p) => {
      if (this.placesKey !== key) return;
      this.places = p;
      this.syncCloud();
    }, () => {
      if (this.placesKey !== key) return;
      ewNotice(LEARN_COPY.graphPlacesFailed, { label: GRAPH_COPY.rowRetry, run: () => {
        if (this.placesKey !== key) return;
        this.placesKey = "";
        this.syncCloud();
      } });
    });
    return false;
  }

  /** A click on a goal region (its name or one of its points) enters it when it can be entered. */
  fromThisGoal(pageId: string): void {
    const m = this.ctx.flow?.state.map;
    if (m) this.ctx.host.pageFromGoal?.(pageId, m.map_id);
  }

  enterRegion(id: string): boolean {
    const r = nodeOf(this.ctx.flow?.state.map ?? null, id);
    if (r === undefined || !this.enterable()) return false;
    this.enter(r.id);                       // as its row's 开始学习 (the chat's run writes its first page)
    return true;
  }

  fresh(topic: string): void {
    this.ctx.unsub?.();
    if (this.ctx.run === null) this.ctx.flow?.dispose();
    this.ctx.run = null;
    if (this.ctx.els) this.bindStore();
    const api = this.ctx.host.api();
    const host = this.ctx.host;
    this.ctx.flow = new LearnFlow(api, {
      fail: (text) => { ewNotice(text); },
      ...(host.writeFirstPage ? { writeFirstPage: (t) => host.writeFirstPage!(t) } : {}),
      ...(host.assistant ? { startChat: (text, learn, materials) => host.assistant!.start(text, learn, materials) } : {}),
      ...(host.blocked ? { blocked: () => host.blocked!() } : {}),
    }, topic);
    this.ctx.goalText = topic !== "" ? topic : api.live ? "" : LEARN_COPY.demoGoal;
    // the screenshot fixture: a demo topic's own background (big-goal-demo.html TOPICS[…].bg), as the demo prefills it
    this.ctx.bgText = __EVOWIKI_DEV__ && !api.live && this.ctx.goalText !== "" ? TOPICS[pickTopic(this.ctx.goalText)]?.bg ?? "" : "";
    this.ctx.menuKey = null; this.ctx.editKey = null; this.ctx.addText = { b: "", p: "" };
    this.ctx.materials.dropMat();
    this.ctx.lastEntered = null;
    this.ctx.unsub = this.ctx.pages.follow(this.ctx.flow);
    if (this.ctx.els) this.ctx.els.tip.hidden = true;
    this.ctx.panel.render();
  }

  recolor(): void {
    if (!this.ctx.els) return;
    this.ctx.C = readColors(this.ctx.els.root);
    this.ctx.cloud?.recolor();
    this.ctx.panel.render();
  }

  /** What the cloud draws: the chat's draft while it is talked over, else the goal map. */
  private cloudMap(): GoalMapOut | null {
    const S = this.ctx.flow!.state;
    if (S.stage !== "blocks") return S.map;
    if (S.blocks.length === 0) return null;
    if (this.draftDrawn?.blocks !== S.blocks || this.draftDrawn.map.title !== S.title) this.draftDrawn = { blocks: S.blocks, map: draftMap(S.blocks, S.title) };
    return this.draftDrawn.map;
  }

  /**
   * 开始学习 a block, a sub-block or a point: the chat's run enters it (a point's diagnosis in the chat, its first page
   * written; a block only shows its parts); no run: this flow.
   */
  enter(region: string): void {
    void this.requestRow(async (flow) => {
      this.ctx.collapsedAt = null;
      this.ctx.enteredAt = Date.now();
      const run = this.ctx.run;
      if (run === null) await flow.enter(region);
      else {
        await run.enterBlock(region);
        const result = run.view();
        if (result.kind === "failed") { ewNotice(result.text); return; }
      }
      // A page another goal wrote fits here: it opens by itself.
      const e = flow.state.entered;
      if (this.ctx.flow === flow && e?.region === region && e.path === null && e.pageId !== null) {
        this.fromThisGoal(e.pageId); this.ctx.host.openPage?.(e.pageId);
      }
    });
  }

  async requestRow(action: (flow: LearnFlow) => Promise<void>): Promise<void> {
    const flow = this.ctx.flow;
    if (!flow || this.rowBusy(flow)) return;
    this.pendingRows.add(flow);
    this.ctx.pages.syncRowButtons();
    try { await action(flow); }
    catch (err) { ewNotice(errorText(err)); }
    finally {
      this.pendingRows.delete(flow);
      if (this.ctx.flow === flow) this.ctx.pages.syncRowButtons();
    }
  }

  rowBusy(flow: LearnFlow): boolean { return flow.state.busy || this.pendingRows.has(flow); }

  enterable(): boolean {
    const flow = this.ctx.flow;
    return flow !== null && !this.rowBusy(flow) && (flow.state.stage === "path" || flow.state.stage === "entered");
  }

  /** The hover tip: a goal region its name, word and scope; a point its name and band word; an existing region its word. */
  hover(h: Hover | null): void {
    const tip = this.ctx.els?.tip, sc = this.ctx.scene?.scene;
    if (!tip || !sc) return;
    // titles a tip stood over come back
    for (const e of this.ctx.els?.root.querySelectorAll<HTMLElement>(".ew-gtitle") ?? []) e.style.removeProperty("visibility");
    if (h === null) { tip.hidden = true; return; }
    const map = this.ctx.flow ? this.cloudMap() : null;
    const region = (h.kind === "group" ? this.ctx.scene!.goalOf.get(h.id) ?? h.id : this.ctx.scene!.goalOf.get(h.id) === h.id ? h.id : null);
    const goalRegion = region === null || !map ? undefined : regionsOf(map).find((r) => r.id === region);
    tip.replaceChildren();
    // a point whose name stands beside it: the tip does not say it again
    const named = h.named === true;
    // the dot's colour says how well it is known: the tip names it only
    if (goalRegion) tip.append(...(named ? [] : [el("b", "", goalRegion.name)]), el("div", "", goalRegion.scope));
    else if (h.kind === "group") {
      const g = sc.l1.find((x) => x.id === h.id) ?? sc.l2.find((x) => x.id === h.id);
      if (!g) { tip.hidden = true; return; }
      tip.append(el("b", "", g.name));
    } else {
      const n = sc.nodes.get(h.id);
      if (!n) { tip.hidden = true; return; }
      if (!named) tip.append(el("b", "", n.name));
      if (h.near.length) tip.append(el("div", "", () => (GRAPH_COPY.tipRelated(h.near.map((id) => sc.names.get(id) ?? id)))));
      if (tip.childNodes.length === 0) { tip.hidden = true; return; }
    }
    const wrap = this.ctx.els!.root.querySelector<HTMLElement>(".ew-cloudwrap"), w = wrap?.clientWidth ?? 0, H = wrap?.clientHeight ?? 0;
    tip.hidden = false;
    let { left, top } = tipSpot(h, tip.offsetWidth, tip.offsetHeight, w, H);
    // a block's tip goes beside its title and its names, where it covers no other title
    if (h.around && wrap) {
      const a = h.around, tw = tip.offsetWidth, th = tip.offsetHeight, c = wrap.getBoundingClientRect();
      const titles = [...wrap.querySelectorAll<HTMLElement>(".ew-gtitle")].filter((e) => e.style.display === "block").map((e) => e.getBoundingClientRect());
      const clear = ([x, y]: [number, number]): boolean => x >= 0 && y >= 0 && x + tw <= w && y + th <= H
        && !titles.some((r) => x < r.right - c.left && r.left - c.left < x + tw && y < r.bottom - c.top && r.top - c.top < y + th);
      const places: [number, number][] = [[a.x1 + 8, a.y0], [a.x0 - tw - 8, a.y0], [a.x0, a.y1 + 6], [a.x0, a.y0 - th - 6],
        [a.x1 + 8, Math.max(0, a.y1 - th)], [a.x0 - tw - 8, Math.max(0, a.y1 - th)]];
      const at = places.find(clear) ?? places.find(([x, y]) => x >= 0 && y >= 0 && x + tw <= w && y + th <= H) ?? [left, top];
      [left, top] = at;
      // a small box has no clear place: the titles under the card are hidden while it shows, no text shows through or beside it
      for (const e of wrap.querySelectorAll<HTMLElement>(".ew-gtitle")) {
        if (e.style.display !== "block") continue;
        const r = e.getBoundingClientRect();
        if (left < r.right - c.left && r.left - c.left < left + tw && top < r.bottom - c.top && r.top - c.top < top + th) Object.assign(e.style, { visibility: "hidden" });   // the title placement writes it back
      }
    }
    tip.style.left = left + "px"; tip.style.top = top + "px";
  }
}
