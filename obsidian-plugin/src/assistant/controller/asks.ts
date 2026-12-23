/** The assistant controller's questions to him: asks, the 摸底 grid, quizzes, 这个我早会了. */
import { ApiError } from "../../api/errors";
import { newTurn, waitingAsk, type Turn } from "../turn";
import { ewNotice } from "../../ui/ew-notice";
import { KNOWN_COPY, QUIZ_COPY } from "../copy";
import { cardPhase, newQuiz, quizAnswered, quizNext } from "../card-state";
import { CHECK_KIND, roughReady, roughText } from "../diag-cards";
import type { LearnDiag, RoughMark } from "../../wiki/learn/learn-view";
import { KNOWN_KIND, KNOWN_QUIZ } from "./shared";
import type { Conversation } from "./types";
import type { ControllerContext } from "./context";

export class Asks {
  constructor(private readonly ctx: ControllerContext) {}

  /**
   * One of the options under the question the last turn ended on: sent as his message, through the normal send (the
   * composer's draft, quote and files stay where they are). The server resumes that turn with it.
   */
  async answerAsk(callId: string, text: string): Promise<void> {
    const c = this.ctx.sessions.conv(); if (!c || !this.ctx.sessions.live() || c.restore === "loading") return;
    const asked = c.turns[c.turns.length - 1]?.asks.find((ask) => ask.callId === callId && ask.status === "waiting");
    if (!asked) return;
    // The card can arrive before the asking stream releases the conversation.
    if (c.busy) await c.running;
    if (!this.ctx.sessions.live() || this.ctx.sessions.conv() !== c || c.busy || waitingAsk(c.turns) !== asked) return;
    const turn = newTurn(this.ctx.deps.newId(), text, null);
    c.turns.push(turn);
    await this.ctx.streamer.run(c, turn);
    if (asked.kind === CHECK_KIND) this.diagnosisAnswered();
  }

  /** A tap on the 摸底 grid (ask_rough): shown at once, here and in 学点新的 (diag()); sent with 提交. */
  markRough(callId: string, block: string, v: RoughMark): void {
    const c = this.ctx.sessions.conv(), asked = c ? waitingAsk(c.turns) : null;
    if (!c || asked === null || asked.callId !== callId || asked.rough === null || asked.rough.sent) return;
    asked.rough.marks[block] = v;
    this.ctx.cards.changed(c.turns[c.turns.length - 1]!);
  }

  /** 提交 on the grid: his readable line as his message, the marks as its reply_data (they answer the ask_rough). */
  async submitRough(callId: string): Promise<void> {
    const c = this.ctx.sessions.conv(); if (!c || !this.ctx.sessions.live() || c.restore === "loading") return;
    while (c.busy) await c.running;      // the turn that asked is still ending: his answer waits for it, never dropped
    if (!this.ctx.sessions.live()) return;
    const asked = waitingAsk(c.turns);
    if (asked === null || asked.callId !== callId || asked.rough === null || !roughReady(asked.rough)) return;
    asked.rough.sent = true;
    const turn = newTurn(this.ctx.deps.newId(), roughText(asked.rough), null);
    turn.replyData = { marks: { ...asked.rough.marks } };
    c.turns.push(turn);
    // 已提交 only once the server answered this message; 重试 and the resend after a reconnect run through here again
    const rough = asked.rough;
    rough.outcome = "sending";
    turn.afterRun = (): void => {
      rough.outcome = turn.status === "done" ? undefined : "failed";
      for (const t of c.turns) t.rev++;
      this.ctx.notify();
    };
    await this.ctx.streamer.run(c, turn);
    this.diagnosisAnswered();
  }

  /**
   * Where the chat's diagnosis is (学点新的's rows and graph): the 摸底 grid's taps while it waits, or the block its 细问
   * asks; null when the conversation waits on neither.
   */
  diag(): LearnDiag | null {
    const c = this.ctx.sessions.conv();
    if (!c) return null;
    // the conversation's last 摸底 grid: its taps (open) or what he sent (shown until the map has a band for the block)
    const rough = [...c.turns].reverse().flatMap((t) => [...t.asks].reverse()).find((a) => a.rough !== null)?.rough ?? null;
    const asked = waitingAsk(c.turns);
    const asking = asked !== null && asked.rough === null ? asked.block?.id ?? null : null;
    if (rough === null && asking === null) return null;
    return { asking, marks: rough?.marks ?? {}, open: rough !== null && !rough.sent };
  }

  /** An answer of the diagnosis went in: the goal's map is read again, so 学点新的 recolours its blocks. */
  diagnosisAnswered(): void { this.ctx.keptGoals.currentGoal()?.reread(); }

  /** The answer of a 「我早会了」 confirm question; the key shows at once. */
  async answerQuiz(quizId: string, choice: number): Promise<void> {
    const f = this.ctx.cards.quizOf(quizId);
    if (!f || !this.ctx.sessions.live()) return;
    const { quiz, turn } = f;
    if (quiz.busy || quiz.pick !== null || quiz.i >= quiz.items.length) return;
    quiz.busy = true; quiz.error = "";
    this.ctx.cards.changed(turn);
    try {
      const known = quizId.startsWith(KNOWN_QUIZ) ? quizId.slice(KNOWN_QUIZ.length) : null;
      if (known !== null) {
        const out = await this.ctx.deps.api.knownAnswer(known, choice);
        quizAnswered(quiz, choice, { correct: out.correct, answer: out.correct_index, answered: 1, total: 1,
          correct_count: out.correct ? 1 : 0, mastery: [] });
        if (out.message !== "") ewNotice(out.message);
        // a wrong answer took the claim back: the card and 活动记录 follow the ledger row (now undone)
        if (out.undone) { try { this.ctx.deps.ledgerChanged?.(); } catch (err) { console.warn("EvoWiki assistant: ledger hook failed", err); } }
      }
    } catch (e) {
      quiz.busy = false; quiz.error = QUIZ_COPY.error(e);
    } finally { this.ctx.cards.changed(turn); }
  }

  /**
   * 「这个我早会了」 confirmed (or a restored one still open): its ONE confirm question as a one-question quiz under the
   * turn (`known:<action id>`; answered through client.knownAnswer, a wrong answer takes the claim back).
   * 404 = nothing to answer (answered already, undone): nothing shown.
   */
  async askKnown(turn: Turn, actionId: string): Promise<void> {
    const quizId = KNOWN_QUIZ + actionId;
    if (turn.quizzes.some((z) => z.quizId === quizId) || !this.ctx.sessions.live()) return;
    try {
      const item = await this.ctx.deps.api.knownItem(actionId);
      if (turn.quizzes.some((z) => z.quizId === quizId)) return;
      turn.quizzes.push(newQuiz(quizId, [{ stem: item.stem, options: [...item.options], cell: "" }]));
      const card = turn.actions.find((a) => a.actionId === actionId);
      if (card?.error === KNOWN_COPY.itemFailed) card.error = "";
      this.ctx.cards.changed(turn);
    } catch (e) {
      if (e instanceof ApiError && e.status === 404) return;
      console.warn("EvoWiki assistant: could not read the confirm question", e);
      const card = turn.actions.find((a) => a.actionId === actionId);
      if (card) { card.error = KNOWN_COPY.itemFailed; this.ctx.cards.changed(turn); }
    }
  }

  /** Restored 「我早会了」 cards that are done: their confirm question again, while it is unanswered. */
  askKnownAgain(c: Conversation): void {
    for (const t of c.turns) for (const a of t.actions) if (a.kind === KNOWN_KIND && cardPhase(a.status) === "live") void this.askKnown(t, a.actionId);
  }

  nextQuiz(quizId: string): void {
    const f = this.ctx.cards.quizOf(quizId);
    if (!f || f.quiz.pick === null) return;
    quizNext(f.quiz);
    this.ctx.cards.changed(f.turn);
  }
}
