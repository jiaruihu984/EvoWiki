import { localizedAttribute } from "../../i18n/index";
/**
 * The goal rows under 今天's small cloud (app.js `goalsBlock`): `div.gls` > per goal `div.gl` > `button.glb` (name + a
 * share bar, no numbers; opens 知识图谱 on that goal) and `div.gw` (「第 a / n 页」 + `button.gnext`, the next page's title,
 * or 已全部学完), newest goal first. Persistent nodes (like the cloud's), made once per open sidebar and moved when 今天 redraws; the data is
 * GET /wiki/graph (goals with their path rows) read through a GraphStore of its own, when the box is on screen.
 * Offline the block stays empty (the sidebar's one banner says it); a single failed read online shows 未能读取，请重试 here only.
 *
 * a / n: the rows the learner can still see (not trashed, not skipped); a row is read once its page is done or was opened.
 * The next page is the first row not read yet; a row whose page is not written yet opens the goal instead (app.js).
 */
import { btn, el } from "../../ui/ew";
import { WIKI_COPY } from "../copy";
import { shareSegments } from "./panel-logic";
import { graphBus } from "./bus";
import { GraphStore, type GraphSource } from "./store";
import { failedStepLabel, finished, stepLabel } from "../progress";
import type { GoalOut, GoalProgressOut, ProgressOut, StepOut } from "../schema";
import { TODAY_COPY } from "../today-copy";

export interface GoalProgressHost {
  source(): GraphSource;
  /** Opens 知识图谱 focused on this goal (map id). */
  openGoal(mapId: string): void;
  /** The server's progress (GET /wiki/progress, read with the catalog); null before it lands. */
  progress(): ProgressOut | null;
  /** Does what a goal's step says (the wiki controller's followStep). */
  followStep(step: StepOut): void;
  /** Whether the wiki is set up. Absent: yes. */
  configured?(): boolean;
  /** The server cannot be reached right now: the rows are hidden (the sidebar's one banner says it). Absent: online. */
  offline?(): boolean;
  /**
   * What the graph depends on besides the page's own edits (the ledger's applied / undone actions, the pages being
   * written): when it changes the graph is read again at once. With `onChange`, which tells when to look.
   */
  stamp?(): string;
  onChange?(fn: () => void): () => void;
}

/** Where the learner is on a goal's path: the rows that count, how many come before the next one, and the next row (null: all read). */
/** A graph goal's progress (by its map, or its lone path). */
export function progressOf(p: ProgressOut | null, g: GoalOut): GoalProgressOut | undefined {
  // its own row first: goals sharing a point share its path, and the older one would answer for both
  return p?.goals.find((x) => x.goal_id === g.map_id) ?? p?.goals.find((x) => g.path_id !== null && x.path_ids.includes(g.path_id));
}

export class GoalProgress {
  readonly root: HTMLDivElement;
  readonly line: HTMLDivElement;
  private store: GraphStore;
  private source: GraphSource;
  private unsub: () => void;
  private readonly unBus: () => void;
  private unHost: () => void = () => undefined;
  /** The source's K (knowledge) feed: a read that finished in another tab moves the goal rows too. */
  private unK: () => void = () => undefined;
  private stamp: string | null = null;
  private dirty = true;
  private reading: GraphStore | null = null;
  private destroyed = false;
  private hidden = false;

  constructor(private readonly host: GoalProgressHost) {
    this.root = el("div", "gls");
    this.line = el("div", "muted");
    this.line.hidden = true;
    this.source = host.source();
    this.store = new GraphStore(this.source);
    this.unsub = this.store.subscribe(() => { this.draw(); });
    // The graph page changed the graph (an edit, a split, an undo).
    this.unBus = graphBus.subscribe(() => { this.changed(); });
    this.unK = this.source.kChanged?.(() => { this.changed(); }) ?? this.unK;
    this.stamp = host.stamp?.() ?? null;
    this.unHost = host.onChange?.(() => { this.stampChanged(); }) ?? this.unHost;
    this.draw();
  }

  private changed(): void {
    if (this.destroyed) return;
    this.dirty = true;
    this.sync();
  }

  private stampChanged(): void {
    const st = this.host.stamp?.();
    if (st === undefined || st === this.stamp) return;
    const first = this.stamp === null;
    this.stamp = st;
    if (!first) this.changed();
  }

  /** Redraws use the loaded graph. Read on show, reconnect or a change signal. */
  sync(): void {
    if (this.destroyed) return;
    if (!this.root.isConnected) { this.dirty = true; return; }
    const src = this.host.source();
    if (src !== this.source) {
      this.unsub(); this.store.dispose();
      this.unK(); this.unK = src.kChanged?.(() => { this.changed(); }) ?? (() => undefined);
      this.source = src; this.store = new GraphStore(src);
      this.unsub = this.store.subscribe(() => { this.draw(); });
      this.dirty = true;
    }
    this.draw();  // the server's progress can change independently of the graph
    if (this.hidden || !(this.host.configured?.() ?? true)) { this.dirty = true; return; }
    if (!this.dirty || this.reading === this.store) return;
    this.dirty = false;
    const store = this.store;
    this.reading = store;
    void store.refresh().then(() => {
      if (this.reading !== store) return;
      this.reading = null;
      if (this.dirty) this.sync();
    });
  }

  /** The graph this block reads (replaced when the source is; 今天's thumbnail draws the same one). */
  get graphStore(): GraphStore { return this.store; }

  private drawnKey = "";
  private draw(): void {
    const s = this.store.state;
    const key = JSON.stringify([s.status, s.offline, s.stale, s.graph?.goals, this.host.progress(), this.host.offline?.() ?? false]);
    if (key === this.drawnKey) return;
    this.drawnKey = key;
    this.line.replaceChildren();
    this.line.hidden = true;
    this.root.replaceChildren();
    this.hidden = this.host.offline?.() ?? false;
    if (this.hidden) return;
    if ((s.status === "error" || s.stale) && !s.offline) {
      const retry = btn(() => (WIKI_COPY.retry), "link", () => { this.changed(); });
      retry.dataset.action = "retry";
      this.line.append(el("span", "", () => (WIKI_COPY.readFailedShort)), retry);
      this.line.hidden = false;
    }
    if (s.graph === null) return;
    // newest goal first (app.js goalsBlock); the server lists them in the order they were made (知识图谱 keeps that)
    for (const g of [...s.graph.goals].reverse()) this.root.append(this.row(g));
  }

  private row(g: GoalOut): HTMLDivElement {
    const r = el("div", "gl");
    const p = progressOf(this.host.progress(), g);
    // the goal as the learner set it (progress: the map's title / goal), not the graph goal's own node name
    const name = p?.goal || g.name;
    const top = el("button", "glb"); top.type = "button";
    localizedAttribute(top, "aria-label", () => (TODAY_COPY.goalOpenAria(name)));
    top.onclick = () => { this.host.openGoal(g.map_id); };
    const bar = el("span", "gbar");
    for (const sg of shareSegments(g.shares)) { const i = el("i"); i.style.flex = String(sg.flex); i.style.background = `var(--${sg.band})`; bar.append(i); }
    const gt = el("span", "gt", name);
    top.append(gt, bar);
    r.append(top);
    // where the goal goes on, as the server says it (GET /wiki/progress): the page row names the page being read until
    // its end's 学完; the next block by its name; 已全部学完 only when every block is done
    const w = el("div", "gw");
    const step = p?.step;
    if (p === undefined || step === undefined) {
      // not read yet: nothing guessed
    } else if (finished(step)) {
      w.append(el("span", "", () => (p.state === "done" ? TODAY_COPY.goalDone : TODAY_COPY.goalNotStarted)));
    } else if (step.kind === "enter_block" || step.kind === "diagnosis") {
      const nb = el("button", "gnext", () => stepLabel(step)); nb.type = "button";
      nb.onclick = () => { this.host.followStep(step); };
      w.append(nb);
    } else {
      if (step.kind === "failed") w.append(el("span", "muted", () => failedStepLabel(step)));
      const nb = el("button", "gnext", step.title); nb.type = "button";
      nb.onclick = () => { this.host.followStep(step); };
      w.append(nb);
    }
    r.append(w);
    return r;
  }

  destroy(): void {
    if (this.destroyed) return;
    this.destroyed = true;
    this.unsub();
    this.unBus();
    this.unK();
    this.unHost();
    this.store.dispose();
  }
}
