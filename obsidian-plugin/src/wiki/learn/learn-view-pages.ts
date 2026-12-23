/** The learn view's page rows: page progress polling, the page lists and their actions. */
import { localizedText, localizedAttribute } from "../../i18n/index";
import { el } from "../../ui/ew";
import { ewNotice } from "../../ui/ew-notice";
import { GRAPH_COPY } from "../graph/copy";
import { examTagTip } from "../exam/exam-model";
import { qTip } from "../q-tip";
import { rowSections } from "../graph/panel-logic";
import type { MapNodeOut } from "../schema";
import { LEARN_COPY } from "./copy";
import { PAGE_PROGRESS_POLL_MS, rowPending, rowProgress, streamProgress, writingText } from "./page-progress";
import { fillLayer, paintFill } from "./writing-fill";
import { LearnFlow, type PageRow, partsOf } from "./learn-flow";
import { blockTag, ENTERED_WATCH_MS } from "./learn-view-shared";
import type { LearnContext } from "./learn-context";

export class PageRows {
  /** Pages streamed that are not this block's (another page written meanwhile): no path read for them. */
  private pgOther = new Set<string>();
  private pgTimer: number | null = null;
  /** The highest fill each page showed while written (a writer pass that starts over must not move the bar back). */
  private pgBest = new Map<string, number>();

  constructor(private readonly ctx: LearnContext) {}

  /** The view closed: no page read is due. */
  dispose(): void {
    if (this.pgTimer !== null) { window.clearTimeout(this.pgTimer); this.pgTimer = null; }
  }

  /**
   * The entered block's page cards fill with their pages' writing: while a row's page is not read yet or is being written
   * (or 生成第一页 runs and the first page is not made yet: the path is read again to learn it), the path is read every
   * PAGE_PROGRESS_POLL_MS (its rows carry each page's state and progress, and the id of a page just made, which
   * /wiki/writes does not) and the titles are painted in place (no redraw: a drag or an open menu stays).
   */
  schedulePages(): void {
    const e = this.ctx.flow?.state.entered;
    if (this.pgTimer !== null || !e || e.splitting || e.path === null) return;
    const ids = e.rows.flatMap((r) => (r.pageId !== null ? [r.pageId] : []));
    // a page the controller streams that is not on a row yet (生成第一页's POST next made it): the path names it
    const unnamed = [...this.ctx.pgStream.keys()].some((id) => !ids.includes(id) && !this.pgOther.has(id));
    const moving = e.rows.some((r) => rowPending(r) && (r.pageId === null || !this.ctx.pgStream.has(r.pageId)));
    // the chat's run starts the first page from its own flow: until this view's rows name it, it would read 开始生成
    const justEntered = Date.now() - this.ctx.enteredAt < ENTERED_WATCH_MS && e.rows.some((r) => r.pageId === null && r.state === "planned");
    if (!unnamed && !moving && !justEntered) return;
    this.pgTimer = window.setTimeout(() => { this.pgTimer = null; void this.readPages(); }, PAGE_PROGRESS_POLL_MS);
  }

  /** The flow's changes redraw the panel; a path read that moved only the writing progress paints the fills in place. */
  follow(flow: LearnFlow): () => void {
    const offState = flow.subscribe(() => { this.ctx.panel.render(); });
    const offProgress = flow.onProgress(() => { this.paintPages(); });
    return () => { offState(); offProgress(); };
  }

  /** The entered path read again: its rows carry the server's state and writing progress (a re-render paints them). */
  private async readPages(): Promise<void> {
    const flow = this.ctx.flow;
    if (!flow) return;
    await flow.readPath();
    if (this.ctx.flow !== flow) return;
    const known = new Set(flow.state.entered?.rows.flatMap((r) => (r.pageId !== null ? [r.pageId] : [])) ?? []);
    for (const id of this.ctx.pgStream.keys()) if (!known.has(id)) this.pgOther.add(id);   // not this block's page
    this.schedulePages();                                    // a failed or unchanged read (no redraw): asked again
  }

  /** A page card's fill: its stream here when there is one (streamProgress), else the row's server state; never backwards. */
  private pagePct(row: { pageId: string | null; state: PageRow["state"]; progress: PageRow["progress"] }): number {
    const st = row.pageId === null ? undefined : this.ctx.pgStream.get(row.pageId);
    const now = st !== undefined ? streamProgress(st) : rowProgress(row);
    if (row.pageId === null) return now;
    const best = Math.max(now, st === undefined && row.state !== "writing" ? now : this.pgBest.get(row.pageId) ?? 0);
    this.pgBest.set(row.pageId, best);
    return best;
  }

  syncRowButtons(): void {
    const panel = this.ctx.els?.panel;
    if (!panel || !this.ctx.flow) return;
    const busy = this.ctx.cloudView.rowBusy(this.ctx.flow);
    // another page writing does not hold these: its write queues behind it (a page's write blocks only itself). Only a
    // write whose page no row names yet holds 开始生成: it may be this very row's page.
    const known = new Set((this.ctx.flow.state.entered?.rows ?? []).flatMap((r) => (r.pageId !== null ? [r.pageId] : [])));
    const unnamed = [...this.ctx.pgStream.values()].some((p) => !p.ended && !known.has(p.pageId) && !this.pgOther.has(p.pageId));
    for (const button of panel.querySelectorAll<HTMLButtonElement>("[data-action=enter-region], [data-action=write-page]")) {
      button.disabled = busy || (button.dataset.action === "write-page" && unnamed);
    }
  }

  /** The page cards' fills from the rows' state (and a stream here), in place: a drag or an open menu stays. */
  paintPages(): void {
    this.syncRowButtons();
    const rows = new Map((this.ctx.flow?.state.entered?.rows ?? []).flatMap((r) => (r.pageId !== null ? [[r.pageId, r] as const] : [])));
    for (const f of this.ctx.els?.panel.querySelectorAll<HTMLElement>("[data-pg]") ?? []) {
      const r = rows.get(f.dataset.pg ?? "");
      if (r !== undefined) paintFill(f, this.ctx.path.cardState(r), this.pagePct(r));
    }
    let changed = false;
    for (const s of this.ctx.els?.panel.querySelectorAll<HTMLElement>("[data-pct]") ?? []) {
      const r = rows.get(s.dataset.pct ?? "");
      if (r === undefined) continue;
      if (this.ctx.path.cardState(r) !== s.dataset.st) changed = true;          // began, written or stopped: its button changes
      else if (s.dataset.st === "writing") this.paintBadge(s, r);
    }
    if (changed && this.ctx.menuKey === null && this.ctx.editKey === null) this.ctx.panel.render();
  }

  /** The entered node's pages `ol.elist.pg`: ⋮⋮ drag / Alt + ↑↓, the row's button, ⋯ 拆分为多页 · 删除 (正在拆分为多页… while split). */
  pageList(): HTMLElement {
    const flow = this.ctx.flow!, e = flow.state.entered!;
    const ol = el("ol", "elist pg");
    e.rows.forEach((p, k) => {
      const li = el("li");
      this.ctx.path.dragRow(li, "p", k);
      if (this.ctx.editKey === "p:" + p.key) {
        li.append(el("span", "n", String(k + 1)), this.ctx.path.renameBox(p.title, (v) => { void this.renamePage(p, v); }));
        ol.append(li); return;
      }
      localizedAttribute(li, "aria-label", () => (LEARN_COPY.pageLabel(k + 1, p.title)));
      // the whole card is its page's writing progress (writing-fill.ts: the fill, its stripes and wave)
      const fill = fillLayer(this.ctx.path.cardState(p), this.pagePct(p));
      if (p.pageId !== null) fill.dataset.pg = p.pageId;
      const act = el("span", "act"); act.append(this.pageAct(p));
      const text = this.pageText(p, e.splittingRow === p.key);
      const id = p.pageId;
      if (id !== null) { text.classList.add("ew-rowhit"); text.onclick = () => { this.ctx.cloudView.fromThisGoal(id); this.ctx.host.openPage?.(id); }; }
      li.append(fill, el("span", "n", String(k + 1)), text, act);
      const items: [string, () => void][] = [[LEARN_COPY.menuDelete, () => { void this.removePage(k, p); }]];
      if (p.canSplit && e.splittingRow === null) items.unshift([LEARN_COPY.menuSplit, () => { void this.splitPage(p); }]);
      items.unshift([LEARN_COPY.menuRenamePage, () => { this.ctx.editKey = "p:" + p.key; this.ctx.panel.render(); }]);
      li.append(...this.ctx.path.rowOps("p:" + p.key, p.title, items));
      ol.append(li);
    });
    this.ctx.path.reorder(ol, "p", (from, to) => { void flow.movePage(from, to); });
    return ol;
  }

  /** 「正在生成」 with a spinner and the stream's stage in words, the percent once sections land: never a frozen 0%. */
  private writingBadge(p: PageRow): HTMLElement {
    const b = el("span", "pct");
    b.append(el("i", "spin"), el("span", "pct-t"));
    this.paintBadge(b, p);
    return b;
  }

  private paintBadge(b: HTMLElement, p: PageRow): void {
    const t = b.querySelector<HTMLElement>(".ew-pct-t");
    if (t) localizedText(t, () => writingText(this.pagePct(p), p.pageId === null ? undefined : this.ctx.pgStream.get(p.pageId)));
  }

  /** A page's one button, the same column as a block's: 开始生成, its progress while written, 打开; 重新生成 after a failure. */
  pageAct(p: PageRow): HTMLElement {
    const state = this.ctx.path.cardState(p), id = p.pageId;
    const shown = state === "writing" && id !== null ? this.writingBadge(p)
      : id !== null && (state === "written" || state === "read" || state === "mastered") ? this.ctx.path.goBtn(LEARN_COPY.pageOpen, () => { this.ctx.cloudView.fromThisGoal(id); this.ctx.host.openPage?.(id); })
      : this.ctx.path.goBtn(state === "failed" ? LEARN_COPY.pageRewrite : LEARN_COPY.pageWrite, () => { void this.writeRow(p); });
    if (shown.instanceOf(HTMLButtonElement) && (id === null || (state !== "written" && state !== "read" && state !== "mastered"))) {
      shown.dataset.action = "write-page";
    }
    if (id !== null) { shown.dataset.pct = id; shown.dataset.st = state; }      // paintPages keeps it current
    return shown;
  }

  /** 开始生成 on a row: its page made when it has none, then written here (the row fills; this tab stays in front). */
  private writeRow(p: PageRow): Promise<void> {
    return this.ctx.cloudView.requestRow(async (flow) => {
      const e = flow.state.entered;
      if (!e) return;
      try {
        await this.ctx.host.writeFirstPage?.(p.pageId !== null
          ? { pathId: null, pageId: p.pageId, title: p.title, goal: flow.state.goal }
          : { pathId: e.path?.path_id ?? null, pageId: null, key: p.key, title: p.title, goal: flow.state.goal },
        () => { void flow.readPath(); });
      } catch (err) {
        ewNotice(err instanceof Error && err.message !== "" ? err.message : LEARN_COPY.pageWriteFailed);
      }
      if (this.ctx.flow === flow) await flow.readPath();
    });
  }

  /**
   * A node's parts, one row each, the same row as a block's: dot, name, scope, one button (开始学习,
   * 继续学习 once begun, 收起 while open); ⋯ 继续细分 on a point. The one open part has what it opened under it.
   */
  partList(node: MapNodeOut, chain: readonly string[]): HTMLElement {
    const S = this.ctx.flow!.state, e = S.entered!, blocks = this.ctx.path.blockStates();
    const ol = el("ol", "elist blocks parts");
    for (const p of partsOf(S.map, node.id)) {
      const li = el("li"); li.dataset.part = p.id;
      const nm = el("div", "rname", p.name);
      const tag = blockTag(blocks.get(p.id));
      if (tag !== "") nm.append(el("span", "tg", tag));
      const t = el("div"); t.append(nm);
      if (p.scope) t.append(el("div", "scope", p.scope));
      if (e.splittingPart === p.id) t.append(this.ctx.path.spinLine(LEARN_COPY.partSplitting));
      const act = el("span", "act"); act.append(this.ctx.path.nodeAct(p, chain));
      li.append(this.ctx.path.stateDot(this.ctx.path.blockState(p)), t, act);
      if (chain.includes(p.id)) li.classList.add("ew-cur");
      this.ctx.path.rowClick(li, p, chain);
      if ((p.enter === "learn" || p.enter === "page") && e.splittingPart === null) {
        const sole = this.ctx.path.soleRow(p);
        li.append(...this.ctx.path.rowOps("part:" + p.id, p.name, [
          [LEARN_COPY.splitFurther, () => { void this.splitPart(p); }],
          ...(sole !== null && sole.canSplit && e.splittingRow === null ? [[LEARN_COPY.menuSplit, () => { void this.splitPage(sole); }] as [string, () => void]] : []),
        ]));
      }
      ol.append(li);
      if (this.ctx.path.isOpen(p.id, chain)) ol.append(this.ctx.path.nest(p, chain));
    }
    return ol;
  }

  private async splitPart(p: MapNodeOut): Promise<void> {
    const out = await this.ctx.flow?.splitPart(p.id);
    if (out) ewNotice(out.kept !== "" ? out.kept : LEARN_COPY.partSplit(p.name, out.children.length));
  }

  /** A page row's text: `.t` the title (+ the materials' § labels, 常考 with its ?), `.scope` 学完后能够：…, the split status. */
  private pageText(p: PageRow, splitting: boolean): HTMLElement {
    const t = el("div"), tt = el("div", "t");
    // the row's text opens the page once some of it is written (pageList); 正在写… under it while written
    tt.append(p.title);
    const writing = this.ctx.path.cardState(p) === "writing" && this.pagePct(p) < 100;
    const secs = rowSections(p.title, p.sections);
    if (secs.length) tt.append(el("span", "sec", secs.join(" ")));
    const examTip = examTagTip(p.exam);
    if (examTip !== null) tt.append(el("span", "exam", () => (GRAPH_COPY.examTag)), qTip(examTip, () => (GRAPH_COPY.examTag)));
    t.append(tt);
    if (writing) t.append(el("div", "scope", () => (LEARN_COPY.writing))); else if (p.aim) t.append(el("div", "scope", () => (LEARN_COPY.aim(p.aim))));
    if (splitting) t.append(this.ctx.path.spinLine(LEARN_COPY.rowSplitting));
    return t;
  }

  /** 重命名: the server's page and row, then its note's file (撤销 sends the old title the same way). */
  private async renamePage(p: PageRow, title: string): Promise<void> {
    const flow = this.ctx.flow, old = p.title;
    if (!flow || title === old) return;
    if (!await flow.renamePage(p.key, title)) return;
    const id = p.pageId;
    if (id !== null) this.ctx.host.pageRenamed?.(id);
    ewNotice(LEARN_COPY.pageRenamed(title), { label: LEARN_COPY.undo, run: () => {
      void flow.renamePage(p.key, old).then((ok) => { if (ok && id !== null) this.ctx.host.pageRenamed?.(id); });
    } });
  }

  private async removePage(k: number, p: PageRow): Promise<void> {
    const flow = this.ctx.flow;
    const key = await flow?.removePage(k);
    if (flow && key) ewNotice(LEARN_COPY.pageRemoved(p.title), { label: LEARN_COPY.undo, run: () => { void flow.unremovePage(key); } });
  }

  async splitPage(p: PageRow): Promise<void> {
    const flow = this.ctx.flow;
    const out = await flow?.splitPage(p.key);
    if (!flow || !out) return;
    const undo = out.undo;
    if (out.kept !== "") ewNotice(out.kept);
    else if (undo !== null) ewNotice(LEARN_COPY.pageSplit(p.title, out.n), { label: LEARN_COPY.undo, run: () => { void flow.undoSplit(p.key, undo); } });
    else ewNotice(LEARN_COPY.pageSplit(p.title, out.n));
  }
}
