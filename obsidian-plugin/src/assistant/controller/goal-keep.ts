/** The assistant controller's kept goal runs: kept per vault, restored, resumed, reopened by map. */
import { AbortedError } from "../../api/errors";
import { ewNotice } from "../../ui/ew-notice";
import { ASSISTANT_COPY } from "../copy";
import { cardPhase } from "../card-state";
import { GOAL_KIND, goalResultOf } from "../goal-chat";
import { GoalRun } from "../goal-run";
import { LEARN_COPY } from "../../wiki/learn/copy";
import { type SessionOut } from "../types";
import type { StepOut } from "../../wiki/schema";
import { ELSEWHERE_RUN, FREE, type KeptRun, RUN_SEARCH_SESSIONS } from "./shared";
import type { Conversation } from "./types";
import type { ControllerContext } from "./context";


export class KeptGoals {
  constructor(private readonly ctx: ControllerContext) {}

  keepMap(id: string): void {
    const mapId = this.ctx.goalRuns.get(id)?.mapId ?? null, kept = this.keptRun(id);
    if (mapId !== null && kept !== null && kept.mapId !== mapId) this.keepRun(id, { ...kept, mapId });
  }

  keepRun(id: string, kept: KeptRun): void {
    void this.ctx.deps.goals?.kept?.set(this.keptKey(id), JSON.stringify(kept))
      .catch((e: unknown) => console.warn("EvoWiki assistant: could not keep the goal run", e));
  }

  keptRun(id: string): KeptRun | null {
    const raw = this.ctx.deps.goals?.kept?.get(this.keptKey(id)) ?? null;
    if (raw === null) return null;
    try { return JSON.parse(raw) as KeptRun; } catch { return null; }
  }

  /**
   * A conversation read back (a plugin reload, a history row): each executed goal_new card gets its run back where the
   * server has it (its result's draft / map, then GET draft / map / path) (GoalRun.restore: the open round, the block entered, the first
   * page writing or its link). It never enters or writes by itself. A run 学点新的 already restored is the same run.
   */
  restoreGoals(c: Conversation, out: SessionOut): void {
    if (!this.ctx.deps.goals) return;
    const stored = new Map((out.actions ?? []).map((a) => [a.action_id, a]));
    for (const turn of c.turns) {
      for (const card of turn.actions) {
        if (card.kind !== GOAL_KIND || cardPhase(card.status) !== "live" || this.ctx.goalRuns.has(card.actionId)) continue;
        const a = stored.get(card.actionId);
        const result = a ? goalResultOf({ result: a.result ?? {} }) : null;
        if (result === null) continue;
        void this.ctx.goals.newGoalRun(card.actionId, result, false).restore();
      }
    }
  }

  /** The goal 学点新的 shows: the run last started or restored here. Null: none yet (after a reload: `resumeGoal`). */
  currentGoal(): GoalRun | null {
    if (this.ctx.lastRun !== null && this.ctx.lastRun !== this.ctx.savedLast) { this.ctx.savedLast = this.ctx.lastRun; this.ctx.deps.goals?.lastGoal?.save(this.ctx.lastRun); }
    return this.ctx.lastRun !== null ? this.ctx.goalRuns.get(this.ctx.lastRun) ?? null : null;
  }

  private sameAccountGuard(): () => boolean {
    const who = this.ctx.sessions.whoKey();
    const gen = this.ctx.sessions.accountGen();
    const depGen = this.ctx.deps.accountGen?.();
    return (): boolean => this.ctx.sessions.live()
      && this.ctx.sessions.sameAccount(who, gen)
      && (depGen === undefined || this.ctx.deps.accountGen?.() === depGen);
  }

  /**
   * After a reload, the goal the learner is on: GET /wiki/progress's `today` names it, and the run kept here for it (this
   * server and user) is restored where the server has it (its conversation is read when it is shown). Its run is the
   * current one from then on; a goal kept nowhere here (started in another vault) gets a run of its own with no chat
   * card. Null: no goal in progress, or progress unreadable (学点新的 then starts a new goal).
   */
  async resumeGoal(): Promise<GoalRun | null> {
    const now = this.currentGoal();
    if (now !== null) return now;
    const api = this.ctx.deps.goals?.api();
    const kept = this.ctx.deps.goals?.kept;
    if (!api?.progress || !this.ctx.sessions.live()) return null;
    const same = this.sameAccountGuard();
    let today: StepOut;
    try { today = (await api.progress()).today; } catch (e) { console.warn("EvoWiki assistant: could not read the progress", e); return null; }
    if (!same() || this.ctx.goalStarting > 0) return null;        // account switched or he started a new goal meanwhile
    const me = this.ctx.deps.identity();
    const last = this.ctx.deps.goals?.lastGoal?.load() ?? null;
    const mine = (kept?.keys?.() ?? []).flatMap((k) => {
      try { const v = JSON.parse(k) as unknown; return Array.isArray(v) && v[0] === me.server && v[1] === me.user && typeof v[2] === "string" ? [v[2]] : []; }
      catch { return []; }
    }).flatMap((id) => { const r = this.keptRun(id); return r !== null ? [{ id, ...r }] : []; });
    // a kept run counts only while the server still has that goal as today's (an archived or undone one does not come back)
    const onServer = (r: KeptRun): boolean => (r.mapId !== null && r.mapId === today.map_id) || (r.draftId !== null && r.draftId === today.draft_id);
    const hit = mine.find((r) => r.id === last && onServer(r)) ?? mine.find(onServer);
    if (this.currentGoal() !== null) return this.currentGoal();
    if (hit === undefined) {
      // a goal started elsewhere (another vault, an earlier install): its run without a chat card, from the server
      if (today.map_id === null) return null;
      const id = `${ELSEWHERE_RUN}${today.map_id}`;
      const run = this.ctx.goalRuns.get(id) ?? this.ctx.goals.newGoalRun(id, { draftId: today.draft_id, mapId: today.map_id }, false);
      this.ctx.lastRun = id;
      if (run.view().kind === "idle" && run.flow.state.map === null) void run.restore();
      return run;
    }
    const shown = this.ctx.goalRuns.get(hit.id);       // its conversation was read back first: that run, already restored
    if (shown) { this.ctx.lastRun = hit.id; return shown; }
    const run = this.ctx.goals.newGoalRun(hit.id, { draftId: hit.draftId, mapId: hit.mapId }, false);
    this.ctx.lastRun = hit.id;
    void run.restore();
    return run;
  }

  /** Open any saved goal's learning path without starting generation. */
  async openGoal(mapId: string): Promise<GoalRun | null> {
    if (!this.ctx.sessions.live() || !this.ctx.deps.goals) return null;
    const same = this.sameAccountGuard();
    const existing = [...this.ctx.goalRuns.values()].find((run) => run.mapId === mapId);
    const run = existing ?? this.keptRunOf(mapId)
      ?? this.ctx.goals.newGoalRun(`${ELSEWHERE_RUN}${mapId}`, { draftId: null, mapId }, false);
    this.ctx.lastRun = run.actionId;
    if (existing === undefined || run.flow.state.map === null) await run.restore();
    if (!same()) return null;
    const view = run.view();
    if (view.kind === "failed" && run.flow.state.map === null) throw new Error(view.text);
    return run;
  }

  /** A goal of map `mapId` kept here (this server and user), rebuilt (not restored: the caller drives it). Null: none. */
  keptRunOf(mapId: string): GoalRun | null {
    const kept = this.ctx.deps.goals?.kept;
    if (!kept?.keys || !this.ctx.sessions.live()) return null;
    const me = this.ctx.deps.identity();
    for (const k of [...kept.keys()].reverse()) {
      let v: unknown;
      try { v = JSON.parse(k); } catch { continue; }
      if (!Array.isArray(v) || v[0] !== me.server || v[1] !== me.user || typeof v[2] !== "string") continue;
      const r = this.keptRun(v[2]);
      if (r !== null && r.mapId === mapId) return this.ctx.goals.newGoalRun(v[2], { draftId: r.draftId, mapId }, false);
    }
    return null;
  }

  /**
   * The next block of a goal (a block's last page read, 学点新的's 进入, 今天's 下一块): the run of that map goes on in its
   * conversation — restoring the goal first, then entering its requested block and awaiting the result.
   */
  async continueGoal(mapId: string, region: string | null = null): Promise<void> {
    const same = this.sameAccountGuard();
    const run = await this.openGoal(mapId);
    if (!same()) return;
    if (run === null) throw new Error(LEARN_COPY.errGoalLost);
    this.ctx.lastRun = run.actionId;
    this.ctx.goals.showRun(run.actionId);
    await run.enterBlock(region);
    if (!same()) return;
    const view = run.view();
    if (view.kind === "failed") throw new Error(view.text);
  }

  /**
   * The conversation of run `id`, shown in the 助手 (the one without a page, or the page's it was confirmed in), so what the
   * goal says next lands where its card is. In memory; else the session kept with the run, read back; else, a run kept
   * before sessions were, found in the history once. No session left (deleted): a new conversation, and it says so: a goal
   * never goes on silently nowhere. A read that fails rejects, and nothing is replaced. `takeOver` false (only showing the
   * goal's chat, when 学点新的 comes to the front): with no session left, the conversation without a page is shown as it is
   * (cleared only when the goal has something to say: diagnoseIn).
   */
  async runChat(id: string, takeOver = true): Promise<Conversation> {
    const same = this.sameAccountGuard();
    const has = (x: Conversation | null): x is Conversation => x !== null && this.ctx.cards.cardOf(x, id) !== null;
    const here = [...this.ctx.convs.values()].find(has);
    if (here) { if (this.ctx.sessions.conv() !== here) this.ctx.sessions.showHeld(here.target); return here; }
    const kept = this.keptRun(id);
    const target = kept?.target ?? FREE;
    const sid = kept?.sessionId ?? await this.sessionOfRun(id);
    if (!same()) throw new AbortedError();
    if (sid !== null) {
      this.ctx.sessions.showHeld(target);
      const read = await this.ctx.sessions.resume(sid);
      if (!same()) throw new AbortedError();
      if (read === "failed") throw new Error(`goal conversation ${sid} could not be read`);
      // he may have shown another note while it was read: the run's own conversation, not whichever is shown now
      const c = [...this.ctx.convs.values()].find((x) => x.sessionId === sid && has(x)) ?? this.ctx.sessions.conv();
      if (read === "ok" && c) {
        if (kept && kept.sessionId !== sid) this.keepRun(id, { ...kept, sessionId: sid, target });
        return c;
      }
    }
    this.ctx.sessions.showHeld(FREE);
    let c = this.ctx.sessions.conv();
    if (!c) throw new Error("no conversation to go on in");
    if (!takeOver) return c;
    if (c.busy || c.ending) c = this.ctx.sessions.detach(c);
    const forgot = c.turns.length > 0 || c.sessionId !== null || c.restore === "loading";
    if (forgot) {
      this.ctx.sessions.clear(c);
      await this.ctx.sessions.save(c.key, null);
      if (!same()) throw new AbortedError();
    }
    this.ctx.history = { ...this.ctx.history, open: false, notice: "" };
    ewNotice(ASSISTANT_COPY.goalChatGone);
    this.ctx.notify();
    return c;
  }

  /** The session whose stored cards carry goal row `id` (his latest sessions, newest first); null: none. */
  private async sessionOfRun(id: string): Promise<string | null> {
    const same = this.sameAccountGuard();
    // its conversation was found gone earlier, or the goal was started elsewhere (resumeGoal): no card to look for
    if (this.keptRun(id)?.sessionId === null || id.startsWith(ELSEWHERE_RUN)) return null;
    for (const s of await this.ctx.deps.api.listSessions("", RUN_SEARCH_SESSIONS)) {
      if (!same()) return null;
      const out = await this.ctx.deps.api.getSession(s.session_id);
      if (!same()) return null;
      if ((out.actions ?? []).some((a) => a.action_id === id)) return s.session_id;
    }
    return null;
  }

  /** A kept chat diagnosis is the server's and the user's (as a session id is): JSON [server, user, goal_new row id]. */
  keptKey(actionId: string): string {
    const id = this.ctx.deps.identity();
    return JSON.stringify([id.server, id.user, actionId]);
  }
}
