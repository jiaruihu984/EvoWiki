/** The learn view's goal card and 学习路径: the draft list, the path's block rows and their nesting. */
import { goalLevelLabel } from "../../ui/goal-level";
import { labelNode, localizedAttribute } from "../../i18n/index";
import { btn, el, inFlight } from "../../ui/ew";
import { ewNotice } from "../../ui/ew-notice";
import { reorderable } from "../../ui/reorder";
import { openMenuAt } from "../../ui/floating";
import { regionState } from "./goal-cloud";
import { coverLine } from "../graph/panel-logic";
import type { BlockOut, MapNodeOut } from "../schema";
import { canStart } from "./attach";
import { LEARN_COPY } from "./copy";
import { nodeOf, type PageRow, partsOf, topRegions } from "./learn-flow";
import type { BlockState } from "./learn-view-ports";
import type { LearnContext } from "./learn-context";

export class PathCards {
  private menuFocus = false;

  constructor(private readonly ctx: LearnContext) {}

  goalCard(): HTMLElement {
    const S = this.ctx.flow!.state;
    const c = el("div", "card" + (S.stage === "goal" ? "" : " done"));
    // once confirmed it is the running goal: 「当前目标」, and starting another is a quiet link at the card's top right
    if (S.stage === "goal") c.append(el("h2", "", () => (LEARN_COPY.goalTitle)));
    else {
      const head = el("div", "goalhead");
      const again = btn(() => (LEARN_COPY.anotherGoal), "link", () => { this.ctx.cloudView.newGoal(); });
      again.dataset.action = "new-goal";
      head.append(el("h2", "", () => (LEARN_COPY.currentGoal)), again);
      c.append(head);
    }
    this.ctx.matSlot = null; this.ctx.startBtn = null; this.ctx.overLine = null;
    if (S.stage === "goal") {
      const g = el("label", "field"); g.append(labelNode(() => (LEARN_COPY.goalLabel)));
      const gi = el("input"); gi.type = "text"; gi.value = this.ctx.goalText; gi.dataset.focus = "goal"; gi.oninput = () => { this.ctx.goalText = gi.value; this.ctx.materials.syncStart(); }; g.append(gi);
      const b = el("label", "field"); b.append(labelNode(() => (LEARN_COPY.backgroundLabel)));
      const bi = el("textarea"); bi.value = this.ctx.bgText; bi.dataset.focus = "bg"; bi.oninput = () => { this.ctx.bgText = bi.value; this.ctx.materials.syncStart(); }; b.append(bi);
      // over the message's limit (goal + 背景, as the 助手 shows it): n/4000, as the chat's composer says it
      const over = el("div", "muted"); over.dataset.role = "over"; over.hidden = true; this.ctx.overLine = over;
      c.append(g, b, over);
      if (this.ctx.host.sources) this.ctx.materials.attachArea(c);
      const go = btn(() => (LEARN_COPY.start), "primary", () => {
        const m = this.ctx.mat;
        if (m !== null && (m.a.id === "" || !canStart([m.a]))) return;
        void this.ctx.flow?.start(this.ctx.goalText, this.ctx.bgText, m !== null ? [m.a] : []);
      });
      this.ctx.startBtn = go; this.ctx.materials.syncStart();
      // The demo's #goal-foot: 开始 in a flex column (gap 8px) under the form.
      const foot = el("div"); foot.id = "ew-goal-foot"; foot.classList.add("ew-u-goal-foot");
      foot.append(go);
      c.append(foot);
    } else {
      c.append(el("div", "goaltext", S.title || S.goal));
      if (this.ctx.mat) c.append(el("div", "faint", () => (LEARN_COPY.attached(this.ctx.mat!.a.title))));
    }
    return c;
  }

  /** A card's state for its fill: the server's row state, else its stream here (a page streamed before the path names it). */
  cardState(r: PageRow): PageRow["state"] {
    const st = r.pageId === null ? undefined : this.ctx.pgStream.get(r.pageId);
    if (st === undefined) return r.state;
    return st.ended ? (st.ok ? "written" : r.state) : "writing";
  }

  dot(background: string): HTMLElement { const d = el("span", "dot"); d.style.background = background; return d; }

  /* ---------- editable rows (big-goal-demo.html rowOps / dragRow / renameBox / addRow) ---------- */

  /** The demo's rowOps: `div.ops` (⋮⋮ grip, ⋯ button) and, while open, the `div.menu`. */
  rowOps(key: string, label: string, items: [string, () => void][]): HTMLElement[] {
    const ops = el("div", "ops");
    const more = el("button", "more", () => (LEARN_COPY.more)); more.type = "button"; more.dataset.k = "more:" + key;
    localizedAttribute(more, "aria-label", () => (LEARN_COPY.moreLabel(label))); more.setAttribute("aria-haspopup", "menu");
    more.setAttribute("aria-expanded", String(this.ctx.menuKey === key));
    more.onclick = (e) => { e.stopPropagation(); this.menuFocus = this.ctx.menuKey !== key; this.ctx.menuKey = this.menuFocus ? key : null; this.ctx.panel.render(); };
    ops.append(el("span", "grip", () => (LEARN_COPY.grip)), more);
    if (this.ctx.menuKey !== key) return [ops];
    const m = el("div", "menu"); m.setAttribute("role", "menu");
    // placed under the button by @floating-ui (flips above at the bottom of the pane); Esc / Tab put the focus back on it
    this.ctx.menuStop = openMenuAt(more, m, (refocus) => {
      this.ctx.menuKey = null; this.ctx.panel.render();
      if (refocus) this.ctx.els?.panel.querySelector<HTMLElement>(`[data-k="more:${key}"]`)?.focus();
    }, this.menuFocus);
    this.menuFocus = false;
    for (const [t, fn] of items) {
      const b = el("button", "", t); b.type = "button"; b.setAttribute("role", "menuitem");
      b.onclick = (e) => { e.stopPropagation(); this.ctx.menuKey = null; this.ctx.panel.render(); fn(); };
      m.append(b);
    }
    return [ops, m];
  }

  /** The demo's dragRow: a row that can be dragged (no dragging while a row is renamed) and focused for Alt + ↑ / ↓. */
  dragRow(li: HTMLLIElement, list: "b" | "p", k: number): void {
    li.draggable = this.ctx.editKey === null; li.tabIndex = 0; li.dataset.k = `${list}:${k}`;
  }

  /**
   * The list's rows reorder by drag (SortableJS, ui/reorder.ts) or Alt + ↑ / ↓ (the focus follows the row): `move` changes
   * the flow's state, which draws the panel again. The instance is destroyed by the next render.
   */
  reorder(ol: HTMLElement, list: "b" | "p", move: (from: number, to: number) => void): void {
    this.ctx.sorts.push(reorderable(ol, {
      disabled: this.ctx.editKey !== null,
      move: (from, to, byKey) => {
        move(from, to);
        if (byKey) this.ctx.els?.panel.querySelector<HTMLElement>(`[data-k="${list}:${to}"]`)?.focus();
      },
    }));
  }

  /** The demo's renameBox: `div.edit` > `div.row` (nowrap): the name, 保存, 取消; Enter saves. */
  renameBox(value: string, save: (v: string) => void): HTMLElement {
    const box = el("div", "edit"), inp = el("input"); inp.type = "text"; inp.value = value; inp.dataset.focus = "rename:" + (this.ctx.editKey ?? ""); localizedAttribute(inp, "aria-label", () => (LEARN_COPY.nameLabel));
    const ok = (): void => { const v = inp.value.trim(); this.ctx.editKey = null; if (v) save(v); this.ctx.panel.render(); };
    inp.onkeydown = (e) => { if (e.key === "Enter" && !e.isComposing) ok(); };
    const r = el("div", "row u-flex-nowrap");
    r.append(inp, btn(() => (LEARN_COPY.save), "primary", ok), btn(() => (LEARN_COPY.cancel), null, () => { this.ctx.editKey = null; this.ctx.panel.render(); }));
    box.append(r);
    window.setTimeout(() => { inp.focus(); }, 0);
    return box;
  }

  /** The demo's addRow: `div.row.add` (nowrap): the box (placeholder = its label) and 加上; Enter adds. */
  private addRow(list: "b" | "p", ph: string, fn: (v: string) => Promise<boolean>): HTMLElement {
    const r = el("div", "row add u-flex-nowrap");
    const inp = el("input"); inp.type = "text"; inp.placeholder = ph; inp.setAttribute("aria-label", ph); inp.value = this.ctx.addText[list]; inp.dataset.focus = "add-" + list;
    inp.oninput = () => { this.ctx.addText[list] = inp.value; };
    let adding = false;
    const go = (): Promise<void> => {
      const v = inp.value.trim();
      if (!v || adding) return Promise.resolve();
      adding = true;       // Enter and the button are one add: a second one while it is out would make a second block
      return fn(v).then((ok) => { if (ok) { this.ctx.addText[list] = ""; this.ctx.panel.render(); } }).finally(() => { adding = false; });
    };
    inp.onkeydown = (e) => { if (e.key === "Enter" && !e.isComposing) void go(); };
    r.append(inp, btn(() => (LEARN_COPY.addGo), null, inFlight(go)));
    return r;
  }

  /**
   * 学习路径 = the demo's pathCard: `ol.elist`, one row per block (dot, name + scope, 进入 or 已掌握 · 跳过, ⋮⋮ / ⋯ 改名 · 删除),
   * then 加一块 … 加上. Every change goes to POST /wiki/maps/{id}/edits; 删除 shows a notice with 撤销 (restore).
   */
  /**
   * One block row (big-goal-demo.html pathCard): the state is the dot, no word; the right column only ever holds 进入, and
   * takes no room without it; ⋮⋮ / ⋯ show on hover at the first line's right end.
   */
  private blockRow(k: number, name: string, level: string, scope: string, st: BlockState, right: HTMLElement): HTMLLIElement {
    const li = el("li");
    this.dragRow(li, "b", k);
    localizedAttribute(li, "aria-label", () => (LEARN_COPY.blockLabel(k + 1, name, LEARN_COPY.stateWord[st])));
    const nm = el("div", "rname", name);
    if (level) nm.append(el("span", "tg", () => goalLevelLabel(level)));
    const t = el("div"); t.append(nm, el("div", "scope", scope));
    li.append(this.stateDot(st), t, right);
    return li;
  }

  stateDot(st: BlockState): HTMLElement {
    const d = this.dot(`var(--${st === "asking" ? "shaky" : st})`);
    if (st === "asking") d.classList.add("ew-asking");
    return d;
  }

  /** The block the chat's diagnosis is asking now (its question open), else null. */
  asking(): string | null { return this.ctx.host.assistant?.diag?.()?.asking ?? null; }

  /** A block's state: 正在问 while its question is open, the 摸底 grid's tap, else its band on the map (还没问 without one). */
  blockState(r: MapNodeOut, withAsking = true): BlockState {
    return regionState(r, this.ctx.host.assistant?.diag?.() ?? null, withAsking);
  }

  /**
   * 开始 → the chat's draft as 学点新的's list (big-goal-demo.html pathCard while S.stage is "blocks"): drag / Alt + ↑↓, ⋯
   * 改名 · 删除, 添加学习主题 … 添加, then 确认 / 取消. Each edit is kept on the goal_new row (the chat card's calls).
   */
  draftCard(): HTMLElement {
    const S = this.ctx.flow!.state, ops = this.ctx.host.assistant?.draft, id = S.actionId;
    const c = el("div", "card");
    c.append(el("h2", "", () => (LEARN_COPY.pathTitle)));
    const ol = el("ol", "elist blocks");
    S.blocks.forEach((b, k) => {
      if (this.ctx.editKey === "d:" + b.key) {
        const li = el("li"); this.dragRow(li, "b", k);
        li.append(this.stateDot("none"), this.renameBox(b.name, (v) => { if (ops && id) ops.rename(id, k, v); }));
        ol.append(li); return;
      }
      const li = this.blockRow(k, b.name, b.level ?? "", b.scope, "none", el("span", "act"));
      if (ops && id) li.append(...this.rowOps("d:" + b.key, b.name, [
        [LEARN_COPY.menuRename, () => { this.ctx.editKey = "d:" + b.key; this.ctx.panel.render(); }],
        [LEARN_COPY.menuDelete, () => { ops.remove(id, k); ewNotice(LEARN_COPY.blockRemoved(b.name)); }],
      ]));
      else li.append(el("span"));
      ol.append(li);
    });
    if (ops && id) this.reorder(ol, "b", (from, to) => { ops.move(id, from, to); });
    c.append(ol);
    if (ops && id) {
      c.append(this.addRow("b", LEARN_COPY.addBlock, (v) => { ops.add(id, v); return Promise.resolve(true); }));
      const r = el("div", "row");
      r.append(btn(() => (LEARN_COPY.confirm), "primary", () => { void ops.confirm(id); }), btn(() => (LEARN_COPY.cancel), null, () => { void ops.cancel(id); }));
      c.append(r);
    }
    return c;
  }

  pathCard(): HTMLElement {
    const flow = this.ctx.flow!, S = flow.state;
    const c = el("div", "card");
    const reading = S.map?.reading ?? null;
    c.append(el("h2", "", () => (reading !== null ? LEARN_COPY.prereqTitle : LEARN_COPY.pathTitle)));
    const ol = el("ol", "elist blocks");
    const rows = topRegions(S.map);
    // the buttons only once the asking is done (the demo's path / entered stages)
    const asked = (S.stage === "path" || S.stage === "entered") && S.draftId === null;
    const chain = this.openChain();
    rows.forEach((r, k) => {
      if (this.ctx.editKey === "b:" + r.id) {
        const li = el("li"); this.dragRow(li, "b", k);
        li.append(this.stateDot(this.blockState(r)), this.renameBox(r.name, (v) => { void flow.renameBlock(r.id, v); }));
        ol.append(li); return;
      }
      const right = el("span", "act");
      if (asked) right.append(this.nodeAct(r, chain));
      const st = this.blockState(r), li = this.blockRow(k, r.name, r.level, r.scope, st, right);
      li.dataset.region = r.id;
      if (chain.includes(r.id) || st === "asking") li.classList.add("ew-cur");
      if (asked) this.rowClick(li, r, chain);
      const sole = this.soleRow(r);
      const items: [string, () => void][] = [
        [LEARN_COPY.menuRename, () => { this.ctx.editKey = "b:" + r.id; this.ctx.panel.render(); }],
        [LEARN_COPY.menuDelete, () => {
          void flow.dropBlock(r.id).then((undo) => {
            if (undo !== null) ewNotice(LEARN_COPY.blockRemoved(r.name), { label: LEARN_COPY.undo, run: () => { void flow.undoEdit(undo); } });
          });
        }],
      ];
      if (sole !== null && sole.canSplit && S.entered?.splittingRow === null) items.splice(1, 0, [LEARN_COPY.menuSplit, () => { void this.ctx.pages.splitPage(sole); }]);
      li.append(...this.rowOps("b:" + r.id, r.name, items));
      ol.append(li);
      if (this.isOpen(r.id, chain)) ol.append(this.nest(r, chain));
    });
    this.reorder(ol, "b", (from, to) => { void flow.moveBlock(from, to); });
    c.append(ol, this.addRow("b", LEARN_COPY.addBlock, (v) => flow.addBlock(v)));
    return c;
  }

  /** Where each block is, as the server says it (GET /wiki/progress): the goal of this map's blocks by node id. */
  blockStates(): Map<string, BlockOut> {
    const mapId = this.ctx.flow?.state.map?.map_id ?? null;
    const goal = mapId === null ? undefined : this.ctx.host.progress?.()?.goals.find((g) => g.goal_id === mapId);
    return new Map((goal?.blocks ?? []).map((x) => [x.region_id, x]));
  }

  /** 「正在完善…」: the goal text, else the attached material's name (its file name without the extension). */
  thinkingMapLine(goal: string): string {
    const g = goal.trim();
    if (g) return LEARN_COPY.thinkingMap(g);
    const name = (this.ctx.mat?.a.title ?? "").replace(/\.[^./\\]{1,8}$/, "").trim();
    return name ? LEARN_COPY.thinkingMapMaterial(name) : LEARN_COPY.thinkingMapPlain;
  }

  /** graph.html spinLine: a wait is a spinner and one sentence. */
  spinLine(text: string): HTMLElement {
    const d = el("div", "thinking"); d.append(el("i", "spin"), text); return d;
  }

  /** The entered node and the nodes above it, top first; empty when nothing is entered or it is not on the map. */
  private openChain(): string[] {
    const S = this.ctx.flow!.state, out: string[] = [];
    for (let n = S.entered ? nodeOf(S.map, S.entered.region) : undefined; n !== undefined; n = n.parent === null ? undefined : nodeOf(S.map, n.parent)) out.unshift(n.id);
    return out;
  }

  /** The entered node opens under a row of 学习路径 (its top block is one). */
  inTree(): boolean {
    const S = this.ctx.flow!.state, top = this.openChain()[0];
    if (top === undefined || !topRegions(S.map).some((r) => r.id === top)) return false;
    return S.stage !== "goal" && S.stage !== "thinking-map" && S.stage !== "blocks";
  }

  /** This node of the open branch shows what is under it (a row folded with 收起, and all below it, does not). */
  isOpen(id: string, chain: readonly string[]): boolean {
    const at = chain.indexOf(id);
    if (at < 0) return false;
    const fold = this.ctx.collapsedAt === null ? -1 : chain.indexOf(this.ctx.collapsedAt);
    return fold < 0 || at < fold;
  }

  /** The entered node's one page when it has the node's own name: that page is the node's row, no level of its own. */
  soleRow(node: MapNodeOut): PageRow | null {
    const e = this.ctx.flow!.state.entered;
    if (e === null || e.region !== node.id || e.splitting || e.rows.length !== 1) return null;
    return e.rows[0]!.title === node.name ? e.rows[0]! : null;
  }

  /** A row's one button: 收起 on an open row, its page's button on a row that is its one page, else 开始学习 / 继续学习. */
  nodeAct(node: MapNodeOut, chain: readonly string[]): HTMLElement {
    const sole = this.soleRow(node);
    if (sole !== null) return this.ctx.pages.pageAct(sole);
    if (this.isOpen(node.id, chain)) return this.goBtn(LEARN_COPY.collapse, () => { this.toggle(node.id, chain); });
    const begun = chain.includes(node.id) || node.path_id !== null || node.page_id !== null || (node.state === "expanded" && node.enter !== "learn");
    const label = this.blockStates().get(node.id)?.state === "done" ? LEARN_COPY.pageOpen : begun ? LEARN_COPY.continueBlock : LEARN_COPY.startLearn;
    const button = this.goBtn(label, () => { this.pick(node.id, chain); });
    if (!chain.includes(node.id)) button.dataset.action = "enter-region";
    return button;
  }

  goBtn(text: string, fn: () => void): HTMLElement {
    const b = el("button", "go", text); b.type = "button";
    // A second click can land on the next action rendered in this column. Keyboard activations have detail 0.
    b.onclick = (e) => { e.stopPropagation(); if (e.detail <= 1) fn(); };
    return b;
  }

  /** 开始学习 / 继续学习: a row of the open branch only opens again; any other is entered. */
  private pick(id: string, chain: readonly string[]): void {
    if (chain.includes(id)) { this.ctx.collapsedAt = null; this.ctx.panel.render(); } else this.ctx.cloudView.enter(id);
  }

  private toggle(id: string, chain: readonly string[]): void {
    if (this.isOpen(id, chain)) { this.ctx.collapsedAt = id; this.ctx.panel.render(); } else this.pick(id, chain);
  }

  /** A click on a row's text does what its folder would: open it, or fold it when open. */
  rowClick(li: HTMLElement, node: MapNodeOut, chain: readonly string[]): void {
    const text = li.children[1] as HTMLElement | undefined;
    if (text === undefined) return;
    text.classList.add("ew-rowhit");
    text.onclick = (e) => { if (e.detail > 1) return; this.ctx.picked = node.id; this.ctx.pickFramed = null; this.toggle(node.id, chain); this.ctx.cloudView.syncCloud(); };
  }

  /**
   * What opens under a row of the branch:'s parts (each a row of the same kind, the next one down open under
   * its own row) or the entered node's pages; a node that is its one page shows only 添加页面.
   */
  nest(node: MapNodeOut, chain: readonly string[]): HTMLElement {
    const S = this.ctx.flow!.state, e = S.entered!;
    const box = el("li", "nest");
    const body = el("div");
    box.append(body);
    if (e.region !== node.id) { body.append(this.ctx.pages.partList(node, chain)); return box; }
    body.dataset.entered = node.id;
    if (e.splitting) { body.append(this.spinLine((e.checkingPage ? LEARN_COPY.checkingPage : e.intoParts ? LEARN_COPY.splittingParts : LEARN_COPY.splittingBlock)(e.name))); return box; }
    if (e.path === null && e.pageId === null && node.path_id === null && node.page_id === null) { body.append(this.ctx.pages.partList(node, chain)); return box; }
    if (this.soleRow(node) === null) body.append(this.ctx.pages.pageList());
    if (e.path !== null) body.append(this.addRow("p", LEARN_COPY.addPage, (v) => this.ctx.flow!.addPage(v)));
    // a point split further after its page was written: its parts under that page
    if (node.kind === "concept" && partsOf(S.map, node.id).length > 0) body.append(this.ctx.pages.partList(node, chain));
    return box;
  }

  /** The entered node with no row in 学习路径 (a goal without a map, a reading goal's point): its own card. */
  enterCard(): HTMLElement {
    const flow = this.ctx.flow!, S = flow.state, e = S.entered!;
    const c = el("div", "card");
    c.append(el("h2", "", e.name));
    if (e.splitting) { c.append(this.spinLine((e.checkingPage ? LEARN_COPY.checkingPage : e.intoParts ? LEARN_COPY.splittingParts : LEARN_COPY.splittingBlock)(e.name))); return c; }
    const node = nodeOf(S.map, e.region);
    if (node !== undefined && e.path === null && e.pageId === null && node.path_id === null && node.page_id === null) {
      c.append(this.ctx.pages.partList(node, this.openChain()));
      return c;
    }
    c.append(this.ctx.pages.pageList());
    if (e.path !== null) c.append(this.addRow("p", LEARN_COPY.addPage, (v) => flow.addPage(v)));
    // A goal without a map: the coverage line the 知识图谱 shows under a goal's path, here under this path.
    const cover = S.map === null && e.path ? coverLine(e.path) : "";
    if (cover) { const f = el("div", "faint", cover); f.dataset.cover = e.path!.path_id; c.append(f); }
    return c;
  }
}
