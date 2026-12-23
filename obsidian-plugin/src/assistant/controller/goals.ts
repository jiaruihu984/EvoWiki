/** The assistant controller's goal runs: 开始 a goal, its diagnosis, kept runs, the goal card. */
import { sessionKey } from "../session-store";
import { newMessageId, newTurn, resetForRetry, waitingAsk, type LearnGoal, type Turn } from "../turn";
import { ASSISTANT_COPY, errorText } from "../copy";
import { fromOut } from "../attachments";
import { cardPhase, rowOf, type ActionCardState } from "../card-state";
import type { ActionOut } from "../../wiki/bot/bot-schema";
import { GOAL_KIND, goalBlocks, goalResultOf, REPLACED, type GoalChatRow, type GoalResult, type PendingGoal } from "../goal-chat";
import { DiagnosisTurnError, GoalRun } from "../goal-run";
import { MAX_MESSAGE_CHARS } from "../types";
import { ELSEWHERE_RUN, FREE, type GoalMaterial, isGoalSkip } from "./shared";
import type { Conversation } from "./types";
import type { ControllerContext } from "./context";


export class GoalRunner {
  /** 学点新的 follows the goal_new rows (onGoalRow). */
  private readonly goalSubs = new Set<(row: GoalChatRow) => void>();

  constructor(private readonly ctx: ControllerContext) {}

  /** Every goal_new card the chat shows or changes (学点新的 follows the conversation its 开始 started). */
  onGoalRow(fn: (row: GoalChatRow) => void): () => void {
    this.goalSubs.add(fn);
    return () => { this.goalSubs.delete(fn); };
  }

  private sameAccountGuard(): () => boolean {
    const who = this.ctx.sessions.whoKey();
    const gen = this.ctx.sessions.accountGen();
    const depGen = this.ctx.deps.accountGen?.();
    return (): boolean => this.ctx.sessions.live()
      && this.ctx.sessions.sameAccount(who, gen)
      && (depGen === undefined || this.ctx.deps.accountGen?.() === depGen);
  }

  /** The unconfirmed goal kept in the free conversation, before a goal run exists. Reads only. */
  async pendingGoal(): Promise<PendingGoal | null> {
    if (!this.ctx.sessions.live()) return null;
    const same = this.sameAccountGuard();
    const key = sessionKey(this.ctx.deps.identity(), FREE);
    const c = this.ctx.convs.get(key) ?? this.ctx.sessions.create(key, FREE);
    if (this.ctx.unread.has(c)) await this.ctx.sessions.restoreConv(c);
    else if (c.restore === "loading") await new Promise<void>((resolve) => {
      const stop = this.ctx.subscribe(() => { if (c.restore !== "loading" || !same()) { stop(); resolve(); } });
    });
    if (!same() || !this.ctx.sessions.owns(c) || c.restore !== "none") return null;
    for (const turn of [...c.turns].reverse()) for (const card of [...turn.actions].reverse()) {
      if (card.kind !== GOAL_KIND || cardPhase(card.status) !== "wait") continue;
      const opening = c.turns.find((t) => t.learn !== undefined || t.intent === "learn_goal");
      const goal = opening?.learn?.goal ?? opening?.question ?? turn.question;
      return { goal, row: { key: c.key, actionId: card.actionId, phase: "wait", replaced: false, title: card.goalTitle ?? "", blocks: goalBlocks(card), result: null } };
    }
    return null;
  }

  goalRow(c: Conversation, card: ActionCardState, out?: ActionOut): void {
    if (out !== undefined) this.ctx.deps.goals?.changed?.();
    this.runGoal(c, card, out);
    if (card.kind !== GOAL_KIND || this.goalSubs.size === 0) return;
    const phase = cardPhase(card.status);
    const row: GoalChatRow = { key: c.key, actionId: card.actionId, phase, replaced: phase === "rejected" && card.detail === REPLACED,
      title: card.goalTitle ?? "", blocks: goalBlocks(card), result: out !== undefined ? goalResultOf(out) : null };
    for (const fn of [...this.goalSubs]) {
      try { fn(row); } catch (e) { console.warn("EvoWiki assistant: goal row hook failed", e); }
    }
  }

  /**
   * A goal_new row executed (确认 here or on its page): its diagnosis goes on under the card (goal-run.ts), whichever way the
   * goal was started (学点新的's 开始 sends it here too: one flow). Once per row; never for a row only read back from a
   * stored session (no `out`).
   */
  private runGoal(c: Conversation, card: ActionCardState, out?: ActionOut): void {
    const goals = this.ctx.deps.goals;
    if (!goals || card.kind !== GOAL_KIND || out === undefined || cardPhase(card.status) !== "live" || this.ctx.goalRuns.has(card.actionId)) return;
    const result = goalResultOf(out);
    if (!this.ctx.cards.cardOf(c, card.actionId) || result === null) return;
    if (typeof out.content.said === "string") goals.created?.(out.content.said);
    const run = this.newGoalRun(card.actionId, result, true);
    this.ctx.keptGoals.keepRun(card.actionId, { draftId: result.draftId, mapId: result.mapId, sessionId: c.sessionId, target: c.target });
    void run.start();
  }

  newGoalRun(id: string, result: GoalResult, auto: boolean): GoalRun {
    const goals = this.ctx.deps.goals!;
    const same = this.sameAccountGuard();
    const run = new GoalRun({
      api: goals.api(),
      ...(goals.pageFromGoal ? { pageFromGoal: goals.pageFromGoal } : {}),
      // the page it opens keeps the 助手 on the conversation that shows the run
      writeFirstPage: (t, onPage) => goals.writeFirstPage(t, (pageId) => { if (same() && this.runShown(id)) this.ctx.heldPage = pageId; onPage?.(pageId); }),
      changed: () => { if (!same()) return; this.ctx.keptGoals.keepMap(id); this.runChanged(id); },
      ...(goals.stoppedWrite ? { stoppedWrite: goals.stoppedWrite } : {}), ...(goals.restartWrite ? { restartWrite: goals.restartWrite } : {}),
      ...(goals.stopPage ? { stopPage: goals.stopPage } : {}),
      ...(this.ctx.deps.writes ? { writes: this.ctx.deps.writes } : {}),
      ...(goals.showDiagnosis ? { showDiagnosis: (other: boolean) => { if (same()) goals.showDiagnosis!(other); } } : {}),
      diagnose: (draftId, back) => this.diagnoseIn(id, draftId, back === true),
    }, id, result, auto);
    this.ctx.goalRuns.set(id, run);
    // the current goal: one the learner drives here (a conversation read back only restores its card)
    if (auto) this.ctx.lastRun = id;
    return run;
  }

  /**
   * GoalRun's diagnosis in the chat: one message (intent diagnose, on run `id`'s draft) in the conversation that shows run `id`'s card; its
   * turn asks the questions (ask cards). Resolves when the turn has ended. After a reload no conversation shows the run yet:
   * its own is read back, or a new one takes over (`runChat`); a read that fails rejects (the run's line, 重试 asks again).
   * 确认 clicked while a turn of that conversation still runs (the card shows before its tail ends): it waits for that turn.
   */
  private async diagnoseIn(id: string, draftId: string, back = false): Promise<boolean> {
    const same = this.sameAccountGuard();
    const c = await this.ctx.keptGoals.runChat(id);
    if (!same() || !this.ctx.sessions.owns(c)) return true;
    while (c.busy) {
      await c.running;
      if (!same() || !this.ctx.sessions.owns(c)) return true;
    }
    if (!same() || !this.ctx.sessions.owns(c)) return true;
    const card = this.ctx.cards.cardOf(c, id);
    if (back) {
      // what he left still waits here (the grid with his taps, or the question): asking again would write a second question
      const asked = waitingAsk(c.turns);
      if (asked?.rough || (asked !== null && asked.draftId === draftId)) return true;
    // read back after a reload: the diagnosis already went on under its card, nothing is sent again
    } else if (card !== null && c.turns.slice(c.turns.indexOf(card.turn) + 1)
      .some((t) => t.diagnose === draftId && t.status === "done" && !t.stopped && t.answerId !== null)) return true;
    const last = c.turns[c.turns.length - 1];
    let turn: Turn;
    if (last?.diagnose === draftId && last.status === "error") {
      // Replaying a transport failure uses the original message ID: the server follows the existing turn.
      turn = last;
      if (turn.error?.kind === "event") turn.messageId = newMessageId();
      turn.lost = false;
      resetForRetry(turn);
    } else {
      turn = newTurn(this.ctx.deps.newId(), !back && card !== null ? ASSISTANT_COPY.diagnoseStart : ASSISTANT_COPY.diagnoseResume, null);
      turn.diagnose = draftId;
      c.turns.push(turn);
    }
    await this.ctx.streamer.run(c, turn);
    if (!same() || !this.ctx.sessions.owns(c)) return true;
    if (c.sessionId !== null && this.ctx.cards.cardOf(c, id) === null) {
      // a conversation that took over: a reload finds the goal here from now on
      const kept = this.ctx.keptGoals.keptRun(id) ?? { draftId, mapId: this.ctx.goalRuns.get(id)?.mapId ?? null };
      this.ctx.keptGoals.keepRun(id, { ...kept, sessionId: c.sessionId, target: c.target });
    }
    if (turn.error) throw new DiagnosisTurnError(errorText(turn.error));
    if (turn.stopped) throw new DiagnosisTurnError(ASSISTANT_COPY.stopped);
    return waitingAsk(c.turns) !== null;     // false: the turn ended asking nothing
  }

  /** Every conversation's turn that shows run `id` redraws (a run restored for 学点新的 may have none yet). */
  private runChanged(id: string): void {
    this.ctx.deps.goals?.changed?.();
    for (const c of [...this.ctx.convs.values(), ...this.ctx.background]) {
      const f = this.ctx.cards.cardOf(c, id);
      if (f) f.turn.rev++;
    }
    this.ctx.notify();
  }

  private runShown(id: string): boolean { const c = this.ctx.sessions.conv(); return c !== null && this.ctx.cards.cardOf(c, id) !== null; }

  /** A run that learned its map (its opening diagnosis closed): kept with it, so a reload finds it in GET /wiki/progress. */
  /** A goal_new card that is no longer live (undone, rejected): its run, its kept record and its place as the current goal go. */
  settleGoalCard(card: ActionCardState): void {
    if (card.kind !== GOAL_KIND || cardPhase(card.status) === "live" || cardPhase(card.status) === "wait") return;
    const id = card.actionId;
    const run = this.ctx.goalRuns.get(id);
    if (run) { run.dispose(); this.ctx.goalRuns.delete(id); }
    if (this.ctx.lastRun === id) this.ctx.lastRun = null;
    if (this.ctx.savedLast === id) this.ctx.savedLast = null;
    if (this.ctx.deps.goals?.kept?.get(this.ctx.keptGoals.keptKey(id)) != null) {
      void this.ctx.deps.goals.kept.set(this.ctx.keptGoals.keptKey(id), null).catch((e: unknown) => console.warn("EvoWiki assistant: could not drop the goal run", e));
    }
  }

  /** The 助手 shows run `id`'s conversation (`runChat`). A read that fails says so in the history panel's line. */
  showRun(id: string): void {
    void this.ctx.keptGoals.runChat(id, false).catch((e: unknown) => { console.warn("EvoWiki assistant: could not read the goal's conversation", e); });
  }

  /** 学点新的 came to the front on goal run `id`: the 助手 shows that goal's conversation. A goal started elsewhere has none to show. */
  showGoalChat(id: string): void {
    if (this.ctx.sessions.live() && !id.startsWith(ELSEWHERE_RUN)) this.showRun(id);
  }

  /**
   * A diagnosis card arrived in a conversation that does not show its goal's run (he said 接着学这个目标 there): that goal
   * is the current one, so its end moves it on (the block entered, the first page written) as under its own card.
   */
  async followDiagnosis(draftId: string): Promise<void> {
    const goals = this.ctx.deps.goals;
    if (!goals || !this.ctx.sessions.live() || this.ctx.keptGoals.currentGoal()?.flow.state.draftId === draftId) return;
    const same = this.sameAccountGuard();
    const mapId = (await goals.api().getDraft(draftId)).map_id;
    if (mapId === null || !same()) return;
    const mine = (r: GoalRun): boolean => r.mapId === mapId;
    const id = `${ELSEWHERE_RUN}${mapId}`;
    const run = [...this.ctx.goalRuns.values()].reverse().find(mine) ?? this.ctx.keptGoals.keptRunOf(mapId) ?? this.newGoalRun(id, { draftId, mapId }, false);
    this.ctx.lastRun = run.actionId;
    await run.follow(draftId);
  }

  /** Typed 跳过 (GOAL_SKIP_WORDS) while a chat diagnosis of this conversation waits: that run skips; true = taken. */
  skipTyped(c: Conversation, text: string): boolean {
    if (!isGoalSkip(text)) return false;
    for (let i = c.turns.length - 1; i >= 0; i--) {
      for (const card of [...c.turns[i]!.actions].reverse()) {
        const run = this.ctx.goalRuns.get(card.actionId);
        if (run?.waiting) { run.skip(); return true; }
      }
    }
    return false;
  }

  goalRun(actionId: string): GoalRun | undefined { return this.ctx.goalRuns.get(actionId); }

  pickGoal(actionId: string, option: number): void { this.ctx.goalRuns.get(actionId)?.pick(option); }

  skipGoal(actionId: string): void { this.ctx.goalRuns.get(actionId)?.skip(); }

  retryGoal(actionId: string): void { this.ctx.goalRuns.get(actionId)?.retry(); }

  restartGoal(actionId: string): void { this.ctx.goalRuns.get(actionId)?.restart(); }

  /** 停止 on a goal run's writing card (its page's run cancelled, also after a reload). */
  stopGoal(actionId: string): void { this.ctx.goalRuns.get(actionId)?.stop(); }

  /**
   * 学点新的 → 开始 (app.js startBlocks): the conversation without a page is shown, started afresh when it has questions
   * (the demo's newConv), and `text` goes out as its first message. Returns its key at once (the rows of the turn come
   * before `done` resolves) and the turn (false: it failed; the chat shows why), or null when it cannot send now. `learn`:
   * the form's goal and background, sent with the message as intent learn_goal (the chat shows `text`).
   */
  startGoalChat(text: string, learn: LearnGoal, materials: readonly GoalMaterial[] = []): { key: string; done: Promise<boolean> } | null {
    if (!this.ctx.sessions.live()) return null;
    // the conversation without a page, kept while the panel re-reports the note that was open (the 学点新的 tab is no note)
    const prev = this.ctx.active;
    this.ctx.sessions.show({ kind: "none" });
    if (prev.kind !== "none") this.ctx.heldFrom = prev;
    else this.ctx.holdFirst = true;
    let c = this.ctx.sessions.conv();
    if (!c) return null;
    if (c.busy || c.ending) c = this.ctx.sessions.detach(c);        // the running turn goes on in the background
    const question = text.trim();
    const goal = learn.goal.trim();
    if (question === "" || (goal === "" && materials.length === 0) || [...question].length > MAX_MESSAGE_CHARS) return null;
    this.ctx.history = { ...this.ctx.history, open: false, notice: "" };
    // a conversation still being read back (the stored one the free target restores on show) starts anew too: clear()
    // drops its session id, so the late read is discarded (restoreConv checks it)
    const forgot = c.turns.length > 0 || c.sessionId !== null || c.restore === "loading";
    if (forgot) this.ctx.sessions.clear(c);
    // with a material read in 学点新的: an ordinary message with it attached (learn_goal takes none; the model runs
    // new_goal on it, as when the material is attached here); else learn_goal with the form's goal
    const turn = newTurn(this.ctx.deps.newId(), question, null, materials.map((m) => fromOut({ source_id: m.sourceId, title: m.title,
      kind: m.kind, status: "ready", deleted: false, uses: [], bytes: 0, pages: m.pages, expires_at: null, unreadable_pages: [],
      chars: null, read: null, importing: false })));
    if (materials.length === 0) turn.learn = { goal, background: learn.background.trim() };
    c.turns.push(turn);
    this.ctx.goalStarting++;
    const same = this.sameAccountGuard();
    const done = (async (): Promise<boolean> => {
      try {
        if (forgot && this.ctx.deps.store.get(c.key) !== null) await this.ctx.sessions.save(c.key, null);
        if (!same() || !this.ctx.sessions.owns(c)) return false;
        await this.ctx.streamer.run(c, turn);
        return turn.status !== "error";
      } finally { this.ctx.goalStarting--; }
    })();
    return { key: c.key, done };
  }

  /**
   * A goal_new card arrived or changed in a stream. A new draft that names the row it replaced (`replaces`: edit_goal_blocks
   * rejected that row with detail `replaced` on the server; the stream only brings the new card) marks only that card
   * 已更换为新的划分方式 at once — a second new_goal names none and leaves the other waiting cards alone. Then 学点新的 hears of each.
   */
  goalCard(c: Conversation, card: ActionCardState, isNew: boolean): void {
    if (isNew && cardPhase(card.status) === "wait" && card.replaces !== "") {
      for (const t of c.turns) for (const old of t.actions) {
        if (old === card || old.actionId !== card.replaces || old.kind !== GOAL_KIND || cardPhase(old.status) !== "wait" || old.busy !== null) continue;
        old.status = "rejected"; old.detail = REPLACED; old.draft = old.items.map(rowOf);
        old.edited = false; t.rev++;
        this.goalRow(c, old);
      }
    }
    this.goalRow(c, card);
  }
}
