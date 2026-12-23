/** The learn view's panel: drawing it (the demo's render()), showing the chat's goal run, bringing back the goal after a reload. */
import { LEARN_COPY } from "./copy";
import { type LearnFlow, topRegions } from "./learn-flow";
import { goalTopic } from "./learn-view-shared";
import type { LearnRun } from "./learn-view-ports";
import type { LearnContext } from "./learn-context";

export class LearnPanel {
  constructor(private readonly ctx: LearnContext) {}

  async restoreGoal(fresh: LearnFlow | null): Promise<void> {
    const goal = this.ctx.goalText, background = this.ctx.bgText, material = this.ctx.mat;
    const unchanged = (): boolean => this.ctx.run === null && this.ctx.flow === fresh && fresh !== this.ctx.newAsked
      && fresh !== null && fresh.state.stage === "goal" && fresh.state.goal === "" && !fresh.state.busy
      && this.ctx.goalText === goal && this.ctx.bgText === background && this.ctx.mat === material;
    const pending = await this.ctx.host.assistant?.pending?.();
    if (!unchanged()) return;
    if (pending != null) {
      this.ctx.goalText = pending.goal; this.ctx.bgText = "";
      fresh?.restorePending(pending.row, pending.goal);
      this.ctx.host.assistant?.showGoal?.(pending.row.actionId);
      return;
    }
    const run = await this.ctx.host.assistant?.resume?.();
    if (run != null && unchanged()) this.attachRun(run);
  }

  /** Shows the chat's goal run: its flow (shared, not owned) drives this view from now on. */
  attachRun(run: LearnRun): void {
    this.ctx.unsub?.();
    if (this.ctx.run === null) this.ctx.flow?.dispose();
    this.ctx.run = run; this.ctx.flow = run.flow;
    this.ctx.menuKey = null; this.ctx.editKey = null;
    this.ctx.unsub = this.ctx.pages.follow(run.flow);
    if (run.flow.state.map === null) void run.flow.refreshMap();
    this.render();
    this.ctx.saveLayout();
  }


  /** The panel: the demo's render(). */
  render(): void {
    for (const stop of this.ctx.sorts.splice(0)) stop();
    this.ctx.menuStop?.(); this.ctx.menuStop = null;
    const els = this.ctx.els, flow = this.ctx.flow;
    if (!els || !flow) return;
    const S = flow.state, panel = els.panel;
    // A redraw (a real path change while a page writes) keeps the box being typed in: its focus and caret, and a rename's
    // text (the other boxes draw theirs from goalText / bgText / addText).
    const a = activeDocument.activeElement;
    const typing = (a?.instanceOf(HTMLInputElement) || a?.instanceOf(HTMLTextAreaElement)) && panel.contains(a) && a.dataset.focus
      ? { key: a.dataset.focus, value: a.value, start: a.selectionStart, end: a.selectionEnd } : null;
    panel.replaceChildren();
    panel.append(this.ctx.path.goalCard());
    if (S.stage === "thinking-map") panel.append(this.ctx.path.spinLine(S.chat !== null ? LEARN_COPY.thinkingBlocks(goalTopic(S.goal)) : this.ctx.path.thinkingMapLine(S.goal)));
    // the goal's blocks: one list (the chat's draft is edited here, 确认 starts the diagnosis in the chat), then the
    // block being learned with its pages
    if (S.stage === "blocks" && S.blocks.length > 0) panel.append(this.ctx.path.draftCard());
    if (S.stage !== "goal" && S.stage !== "thinking-map" && S.stage !== "blocks" && S.map) {
      const reading = S.map.reading ?? null;
      // 读懂这一篇: 先补 (the prerequisites, rows as ever; none: no card), then 按原文阅读
      if (reading === null || topRegions(S.map).length > 0) panel.append(this.ctx.path.pathCard());
      if (reading !== null) panel.append(this.ctx.reading.readingCard(reading));
    }
    // the entered node opens under its row; a goal without a map (or a node no row shows) keeps a card of its own
    if (S.entered && !this.ctx.path.inTree()) panel.append(this.ctx.path.enterCard());
    this.ctx.pages.syncRowButtons();
    // What the entered node opened is brought into view when it appears and again when it fills in (its pages arrive after
    // the path is read; the demo's list is complete at once). Keyed on its rows, not its text: a writing page's % changes
    // the text every tick and would scroll the panel by itself.
    const last = panel.querySelector<HTMLElement>("[data-entered]") ?? panel.lastElementChild as HTMLElement | null;
    const entered = S.entered ? `${S.entered.region}:${S.entered.path !== null}:${S.entered.rows.length}` : null;
    if (entered !== null && entered !== this.ctx.lastEntered) {
      const reduce = typeof matchMedia === "function" && matchMedia("(prefers-reduced-motion: reduce)").matches;
      if (last && typeof last.scrollIntoView === "function") last.scrollIntoView({ behavior: reduce ? "auto" : "smooth", block: "nearest" });
    }
    this.ctx.lastEntered = entered;
    const box = typing === null ? null : panel.querySelector<HTMLInputElement | HTMLTextAreaElement>(`[data-focus="${typing.key}"]`);
    if (typing !== null && box) {
      if (typing.key.startsWith("rename:")) box.value = typing.value;
      box.focus(); box.setSelectionRange(typing.start, typing.end);
    }
    this.ctx.pages.schedulePages();
    this.ctx.cloudView.syncCloud();
  }
}
