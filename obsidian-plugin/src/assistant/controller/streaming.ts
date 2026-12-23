/** The assistant controller's send path: send / retry / resend, the turn's stream, stop, reattaching a broken stream. */
import { AbortedError, ApiError, OfflineError } from "../../api/errors";
import { type Target } from "../session-store";
import { applyEvent, OPEN_REVIEW, attachmentRefusal, closeAsks, canRetry, classifyError, failTurn, newMessageId, newTurn, resetForRetry, waitingAsk, type Phase, type Turn } from "../turn";
import { ewNotice } from "../../ui/ew-notice";
import { ASSISTANT_COPY, errorText } from "../copy";
import { backToDraft, canSend, fromDraft, fromOut } from "../attachments";
import { cardPageIds, updateActionCard } from "../card-state";
import { GOAL_KIND } from "../goal-chat";
import { MAX_ATTACHMENTS, MAX_MESSAGE_CHARS, type AssistantEvent } from "../types";
import { RESUME_WAITS_MS, STOP_404_RETRIES, STOP_RETRY_MS, messageBody } from "./shared";
import type { Conversation } from "./types";
import type { ControllerContext } from "./context";

export class TurnStreamer {
  /** The running turns' streams: `broken` while it waits to resume a dropped stream (a stop then ends it here at once). */
  private readonly turnStreams = new Map<Turn, { ctl: AbortController; broken: boolean }>();
  /** Pre-send abort controllers (while waiting on ending / handEditFirst / createSession before sendMessage goes out). */
  private readonly preSendAborts = new Map<Turn, AbortController>();
  /** The open page captured when a turn was sent so page switches during hand-edit sync or session create keep page context consistent. */
  private readonly turnPage = new WeakMap<Turn, string | null>();

  constructor(private readonly ctx: ControllerContext) {}

  /** The controller is disposed: every running turn's stream and pre-send wait is dropped. */
  dispose(): void {
    for (const ctl of this.preSendAborts.values()) ctl.abort();
    this.preSendAborts.clear();
    for (const { ctl } of this.turnStreams.values()) ctl.abort();
    this.turnStreams.clear();
  }

  /** Identity switched: drop any in-flight stream or pre-send wait belonging to the previous identity. */
  abortForIdentityChange(): void {
    for (const ctl of this.preSendAborts.values()) ctl.abort();
    this.preSendAborts.clear();
    for (const { ctl } of this.turnStreams.values()) ctl.abort();
    this.turnStreams.clear();
  }

  private raceAbort<T>(p: Promise<T>, signal: AbortSignal): Promise<T> {
    void p.catch(() => {});
    if (signal.aborted) return Promise.reject(new AbortedError());
    let onAbort = (): void => {};
    const aborted = new Promise<never>((_resolve, reject) => {
      onAbort = () => { reject(new AbortedError()); };
      signal.addEventListener("abort", onAbort, { once: true });
    });
    return Promise.race([p, aborted]).finally(() => { signal.removeEventListener("abort", onAbort); });
  }

  /**
   * A tap that already says what the learner wants (读完了's 理解有困难, app.js sendToAssistant): `text` is sent as the
   * learner's message in the target's conversation. While the conversation cannot send (busy, restoring), the text stays
   * in the box; false = not sent.
   */
  async sendIn(target: Target, text: string): Promise<boolean> {
    const c = this.ctx.composer.showForQuote(target);
    if (!c) return false;
    c.draft = text;
    this.ctx.focusTick++;
    if (!this.ctx.sessions.live() || !canSend(c)) { this.ctx.notify(); return false; }
    await this.send();
    return true;
  }

  async send(): Promise<void> {
    const c = this.ctx.sessions.conv(); if (!c || !this.ctx.sessions.live()) return;
    // A question the last turn ended on (ask_user) needs nothing special: his message is the answer (the server resumes
    // that turn with it), or a new request when it is not one.
    if (!canSend(c)) return;
    const viewing = this.ctx.viewing;
    // a rule edit still waiting out its pause is kept now, so the message below goes after it
    for (const { timer, run } of [...this.ctx.ruleTimers.values()]) { window.clearTimeout(timer); run(); }
    // an edit of a waiting card is on its way to the row: the message goes after it, so the model sees the row he sees (C6)
    if (this.ctx.keeping.size > 0) {
      await Promise.all([...this.ctx.keeping.values()].map((k) => k.chain));
      if (c !== this.ctx.sessions.conv() || !this.ctx.sessions.live() || !canSend(c)) return;
    }
    const quote = c.quote;
    // A quote alone asks the placeholder's question (app.js: send is enabled with a quote and no text). Attachments
    // alone go with no text (the server asks for the user).
    const question = c.draft.trim() || (quote ? ASSISTANT_COPY.quoteOnlyQuestion : "");
    if ([...question].length > MAX_MESSAGE_CHARS) return;
    // 跳过 typed while this conversation's chat diagnosis waits: the card's 「跳过，直接开始」, no message to the model
    if (quote === null && !c.attachments.some((d) => d.status !== "failed") && this.ctx.goals.skipTyped(c, question)) { c.draft = ""; this.ctx.notify(); return; }
    const attachments = c.attachments.filter((d) => d.status !== "failed").map(fromDraft);
    const reteach = c.reteachDraft === question;
    delete c.reteachDraft;
    if (c.quoteLive === true && quote !== null) this.ctx.selectionDone = quote.text;     // still selected in the note: it does not come back
    c.draft = ""; c.quote = null; c.quoteLive = false; c.attachments = [];
    const turn = newTurn(this.ctx.deps.newId(), question, quote, attachments);
    if (reteach) turn.reteach = true;
    c.turns.push(turn);
    await this.run(c, turn, this.ctx.active.kind === "page" ? this.ctx.active.pageId : undefined, viewing);
  }

  /** A fixed question (a page chip): the same guards as send(); the draft and the quote stay. False when a guard refused it. */
  async sendText(text: string): Promise<boolean> {
    const c = this.ctx.sessions.conv(); if (!c || !this.ctx.sessions.live() || c.busy || c.restore === "loading") return false;
    const question = text.trim();
    if (question === "" || [...question].length > MAX_MESSAGE_CHARS) return false;
    const turn = newTurn(this.ctx.deps.newId(), question, null);
    c.turns.push(turn);
    await this.run(c, turn);
    return true;
  }

  /** Only the last turn, only for a retryable error, never while busy. */
  async retry(turnId: string): Promise<void> {
    const c = this.ctx.sessions.conv(); if (!c || !this.ctx.sessions.live() || c.busy || c.restore === "loading") return;
    const turn = c.turns[c.turns.length - 1];
    if (!turn || turn.id !== turnId || turn.status !== "error" || !turn.error || !canRetry(turn.error, this.ctx.models?.reasoning)) return;
    if (turn.lost) { await this.syncLost(c, turn); return; }
    // A terminal error is already recorded. An explicit retry asks for a new attempt.
    if (turn.error.kind === "event") turn.messageId = newMessageId();
    resetForRetry(turn);
    await this.run(c, turn);
  }

  /**
   * The connection came back (the panel's 未连接到服务器 · 重试, or a reconnect ping): every conversation whose last
   * message could not be sent (offline) sends it again. Such a turn shows no line of its own (user:
   * 「未连接到服务器就好了，下面那个删掉」): the panel's status says it, and this is its retry.
   */
  async resendOffline(): Promise<void> {
    if (!this.ctx.sessions.live()) return;
    const who = this.ctx.sessions.whoKey();
    const gen = this.ctx.sessions.accountGen();
    const waiting = [...this.ctx.convs.values()].flatMap((c) => {
      if (!this.ctx.sessions.owns(c)) return [];
      const turn = c.turns[c.turns.length - 1];
      return !c.busy && c.restore !== "loading" && turn?.status === "error" && (turn.lost || turn.error?.kind === "offline") ? [{ c, turn }] : [];
    });
    await Promise.all(waiting.map(({ c, turn }) => {
      if (!this.ctx.sessions.sameAccount(who, gen) || !this.ctx.sessions.owns(c)) return Promise.resolve();
      if (turn.lost) return this.syncLost(c, turn);
      resetForRetry(turn);
      return this.run(c, turn);
    }));
  }

  /**
   * 同步对话 on a message whose delivery is unknown: the conversation is read back; when the server never got it, its text
   * goes back into the box (nothing he typed is lost; sending it again is his click).
   */
  private async syncLost(c: Conversation, turn: Turn): Promise<void> {
    const who = this.ctx.sessions.whoKey();
    const gen = this.ctx.sessions.accountGen();
    if (!this.ctx.sessions.owns(c)) return;
    const { messageId, question } = turn;
    await this.ctx.sessions.restoreConv(c);
    if (!this.ctx.sessions.sameAccount(who, gen) || !this.ctx.sessions.owns(c)) return;
    if (c.turns.some((t) => t.messageId === messageId) || c.draft.trim() !== "" || question.trim() === "") return;
    c.draft = question;
    this.ctx.notify();
  }

  /** The answer of this conversation is running and its message went out: the send slot is its stop. */
  canStop(): boolean {
    const c = this.ctx.sessions.conv();
    return c !== null && c !== undefined && c.busy && !c.ending && c.turns[c.turns.length - 1]?.status === "streaming";
  }

  /**
   * The send slot's stop: what is shown stays and the composer is free at once. The server ends the turn on the stream
   * `run` is still following, so a card that comes out meanwhile still arrives; a message sent before that end waits for it
   * (`run`). A stream that dropped and waits to resume is ended here at once. A 404 (the turn has not started on the
   * server yet, or is over there) is asked again STOP_404_RETRIES times; then the turn is ended here.
   */
  async stopTurn(): Promise<void> {
    const c = this.ctx.sessions.conv();
    if (!c || !this.canStop()) return;
    const turn = c.turns[c.turns.length - 1]!;
    const preCtl = this.preSendAborts.get(turn);
    if (preCtl) {
      // Turn has not sent a message to the server yet (still in handEditFirst or createSession): abort locally at once.
      const mine = c.running;
      turn.stopping = true; turn.thinking = false; turn.statusLine = ""; turn.rev++;
      preCtl.abort();
      if (c.running === mine) { c.busy = false; c.ending = null; }
      this.ctx.notify();
      if (mine) await mine;
      return;
    }
    turn.stopping = true; turn.thinking = false; turn.statusLine = ""; turn.rev++;
    c.busy = false; c.ending = c.running ?? null;
    this.ctx.notify();
    const stream = this.turnStreams.get(turn);
    if (stream?.broken) stream.ctl.abort();
    const who = this.ctx.sessions.whoKey();
    const gen = this.ctx.sessions.accountGen();
    try {
      const sid = await this.ctx.sessions.session(c);
      for (let i = 0; turn.status === "streaming" && !this.ctx.abort.signal.aborted && this.ctx.sessions.sameAccount(who, gen) && this.ctx.sessions.owns(c); i++) {
        try { await this.ctx.deps.api.stopTurn(sid); return; } catch (e) {
          if (!(e instanceof ApiError && e.status === 404)) throw e;
          if (i >= STOP_404_RETRIES) { this.turnStreams.get(turn)?.ctl.abort(); return; }
        }
        await new Promise((r) => { window.setTimeout(r, STOP_RETRY_MS); });
      }
    } catch (e) {
      if (!this.ctx.sessions.sameAccount(who, gen)) return;
      console.warn("EvoWiki assistant: could not stop the turn", e);
      ewNotice(ASSISTANT_COPY.stopFailed);
      turn.stopping = false;
      if (turn.status === "streaming" && c.ending === (c.running ?? null)) { c.busy = true; c.ending = null; }
      turn.rev++;
      this.ctx.notify();
    }
  }

  /** One create (only when the conversation has no session) + one message. Never retried automatically. */
  async run(c: Conversation, turn: Turn, pageToSync?: string, viewing?: string | null): Promise<void> {
    const who = this.ctx.sessions.whoKey();
    const gen = this.ctx.sessions.accountGen();
    const pageId = viewing !== undefined ? viewing : (this.turnPage.has(turn) ? this.turnPage.get(turn)! : this.ctx.viewing);
    this.turnPage.set(turn, pageId);
    const checkSend = (): void => {
      if (turn.stopping || !this.ctx.sessions.live() || !this.ctx.sessions.sameAccount(who, gen) || !this.ctx.sessions.owns(c)) throw new AbortedError();
    };
    const preCtl = new AbortController();
    if (this.ctx.abort.signal.aborted) preCtl.abort();
    this.preSendAborts.set(turn, preCtl);
    c.busy = true;
    let ended = (): void => {};
    const mine = new Promise<void>((r) => { ended = r; });
    c.running = mine;
    closeAsks(c.turns, turn);            // his message answers the question the last turn ended on
    this.ctx.notify();
    let phase: Phase = "create";
    let sid: string | null = c.sessionId;
    const existing = sid !== null;
    let gone = false;
    let applied = 0;
    try {
      const ending = c.ending;
      if (ending) {
        await this.raceAbort(ending, preCtl.signal);
        if (c.ending === ending) c.ending = null;
        this.ctx.notify();
      }   // the turn he stopped is over on the server
      checkSend();
      // Reserve the turn before sending note edits so a second click cannot send past it.
      if (pageToSync !== undefined && this.ctx.deps.handEditFirst) {
        await this.raceAbort(this.ctx.deps.handEditFirst(pageToSync), preCtl.signal);
        checkSend();
      }
      sid = sid ?? await this.raceAbort(this.ctx.sessions.session(c), preCtl.signal);
      phase = "message";
      checkSend();
      if (this.preSendAborts.get(turn) === preCtl) this.preSendAborts.delete(turn);
      await this.follow(c, sid, turn, pageId, () => { applied++; });
      if (turn.status === "streaming") {
        if (applied === 0) turn.lost = true;
        failTurn(turn, { kind: turn.lost ? "delivery_unknown" : "broken" });
      }
      if (turn.error?.kind === "event" && turn.error.code === "llm_busy") ewNotice(errorText(turn.error));
    } catch (e) {
      let err = (phase === "message" ? attachmentRefusal(e, turn.attachments.length > 0) : null) ?? classifyError(e, phase);
      if (err.kind === "attachment") this.backToComposer(c, turn);
      if (phase === "message" && applied === 0 && !turn.lost &&
        ((e instanceof OfflineError && !e.beforeSend) || err.kind === "broken" || (err.kind === "http" && err.status >= 500))) {
        turn.lost = true;
        err = { kind: "delivery_unknown" };
      }
      // The message did go out and part of the answer arrived: the answer broke off, it was not "not sent".
      if (err.kind === "offline" && phase === "message" && applied > 0) err = { kind: "broken" };
      if (err.kind === "session_gone" && sid !== null) { gone = true; await this.ctx.sessions.forget(c, sid); }
      failTurn(turn, err);
    } finally {
      if (this.preSendAborts.get(turn) === preCtl) this.preSendAborts.delete(turn);
      turn.afterRun?.();
      if (c.running === mine) { c.busy = false; c.ending = null; this.ctx.background.delete(c); }   // its turn ended: the server has it; a history row reads it back
      ended();
      this.ctx.notify();
      if (existing && !gone && sid !== null && this.ctx.sessions.accountGen() === gen) await this.ctx.sessions.touch(c, sid);
    }
    // 不用摸底了 ended the diagnosis on the server: while one is open, each turn reads it again, and the goal goes on
    if (!this.ctx.sessions.sameAccount(who, gen)) return;
    if (turn.status === "done" && !turn.stopped && this.ctx.keptGoals.currentGoal()?.flow.state.draftId != null) this.ctx.asks.diagnosisAnswered();
    const shownDraft = turn.status === "done" ? waitingAsk(c.turns)?.draftId ?? null : null;
    if (shownDraft !== null) void this.ctx.goals.followDiagnosis(shownDraft).catch((e: unknown) => { console.warn("EvoWiki assistant: could not read the diagnosis's goal", e); });
  }

  /**
   * A message refused for an attachment: its text, quote and attachments go back to the composer (where nothing else was
   * typed meanwhile) so the user can take the bad one out and send again. The turn stays with the server's reason.
   */
  private backToComposer(c: Conversation, turn: Turn): void {
    if (c.draft === "" && c.quote === null) {
      c.quote = turn.quote;
      c.draft = turn.quote && turn.question === ASSISTANT_COPY.quoteOnlyQuestion ? "" : turn.question;
    }
    const back = turn.attachments.filter((a) => !c.attachments.some((d) => d.sourceId === a.sourceId))
      .map((a) => backToDraft(this.ctx.deps.newId(), a));
    c.attachments = [...c.attachments, ...back].slice(0, MAX_ATTACHMENTS);
  }

  /**
   * The message, then - when its stream breaks off (dropped connection, or it ended without done/error) after the server
   * gave a resume id - a resume from that id: the server resends from there and text pieces carry their position, so
   * nothing shown is doubled or lost. A resume that breaks again (the backend restarting is not back yet) is tried again
   * after each wait of RESUME_WAITS_MS; the last break is the caller's error (the turn goes on on the server: reading the
   * session again follows it, `reattach`).
   */
  private async follow(c: Conversation, sid: string, turn: Turn, pageId: string | null, counted: () => void): Promise<void> {
    const api = this.ctx.deps.api;
    const who = this.ctx.sessions.whoKey();
    const gen = this.ctx.sessions.accountGen();
    const sameIdentity = (): boolean => this.ctx.sessions.sameAccount(who, gen) && this.ctx.sessions.owns(c);
    const stream = { ctl: new AbortController(), broken: false };
    if (this.ctx.abort.signal.aborted) stream.ctl.abort();
    this.turnStreams.set(turn, stream);
    const signal = stream.ctl.signal;
    let lastId: string | null = null;
    const sink = this.sink(c, turn, counted);
    const onEvent = (e: AssistantEvent): void => { stream.broken = false; sink(e); };
    const onId = (id: string): void => { lastId = id; };
    let failure: { error: unknown } | null = null;
    try {
      try {
        await api.sendMessage(sid, messageBody(turn, pageId), onEvent, signal, onId);
      } catch (e) { failure = { error: e }; }
      const stoppedHere = (): boolean => signal.aborted && !this.ctx.abort.signal.aborted;   // stopTurn or identity switch ended it, not an unload
      if (stoppedHere()) return;
      // A dropped socket can reconnect quickly. Once the idle deadline expires, give control back to the learner.
      const canResume = (e: unknown): boolean => !(e instanceof OfflineError && e.timedOut)
        && ["offline", "broken"].includes(classifyError(e, "message").kind);
      const broke = failure === null || canResume(failure.error);
      if (lastId !== null && api.resumeMessage && turn.status === "streaming" && broke && sameIdentity()) {
        const sleep = this.ctx.deps.sleep ?? ((ms: number) => new Promise<void>((r) => { window.setTimeout(r, ms); }));
        const aborted = new Promise<void>((r) => { signal.addEventListener("abort", () => r(), { once: true }); });
        for (let i = 0; ; i++) {
          if (!sameIdentity()) return;
          stream.broken = true;
          try {
            await api.resumeMessage(sid, lastId, onEvent, signal, onId);
            if (turn.status !== "streaming" || signal.aborted) return;
            throw new Error("Assistant resume stream ended without a terminal event");
          } catch (e) {
            if (stoppedHere() || !sameIdentity()) return;
            const again = i < RESUME_WAITS_MS.length && turn.status === "streaming" && !signal.aborted && canResume(e);
            if (!again) { turn.lost = true; throw e; }
          }
          stream.broken = true;
          await Promise.race([sleep(RESUME_WAITS_MS[i]!), aborted]);
          if (signal.aborted || !this.ctx.sessions.live() || !sameIdentity()) return;
        }
      }
      if (failure !== null) {
        if (lastId !== null && failure.error instanceof OfflineError && failure.error.timedOut) turn.lost = true;
        throw failure.error;
      }
    } finally {
      if (this.turnStreams.get(turn) === stream) {
        stream.ctl.abort();
        this.turnStreams.delete(turn);
      }
    }
  }

  /** Folds one turn's stream events into the conversation (the live send, a resume, a re-attach after a reload). */
  private sink(c: Conversation, turn: Turn, counted: () => void): (e: AssistantEvent) => void {
    return (e: AssistantEvent): void => {
      counted();
      // A card is shown once: an undo turn re-lists the id of the card it undid, and that card is updated where it stands.
      const earlier = e.type === "action" ? this.ctx.cards.cardOf(c, e.action_id) : null;
      const was = earlier?.card.status ?? null;
      // 「帮我复习」: the review card shows in the chat as this call ends (nothing due ends it not ok); 「考考我这页」 names the page
      if (e.type === "tool_end" && e.ok && turn.tools.find((l) => l.callId === e.call_id)?.name === OPEN_REVIEW) this.ctx.deps.results?.openReview(e.refs?.[0]?.page_id ?? null);
      if (e.type === "action" && earlier !== null && earlier.turn !== turn) {
        updateActionCard(earlier.card, e);
        earlier.turn.rev++; turn.rev++;
      } else {
        const kept = e.type === "done" ? this.ctx.composer.keptSources(c) : null;
        applyEvent(turn, e);
        if (kept !== null && e.type === "done") {
          this.ctx.composer.followNewUses(c, kept, [...turn.attachments, ...(e.session_attachments ?? []).map((a) => fromOut(a))]);
        }
        // 「好」 decided a page edit: its card sits in an earlier turn and no event names it
        if (e.type === "done" && e.confirmed === true) void this.ctx.writesPoll.syncProposals(c);
        if (e.type === "done") {
          try { this.ctx.deps.turnDone?.(); } catch (err) { console.warn("EvoWiki assistant: turn hook failed", err); }
        }
      }
      if (e.type === "action") {
        this.ctx.cards.wantDiff(c, e.action_id);
        const f = this.ctx.cards.cardOf(c, e.action_id);
        if (f && f.card.kind === GOAL_KIND) this.ctx.goals.goalCard(c, f.card, was === null);
        if (f && e.status === "executed") for (const id of cardPageIds(f.card)) this.ctx.fresh.add(id);
        // a tool moved this row (undo in the chat, or an edit done at once): the open note follows the page
        if (f && f.card.status !== was && e.page_id && (e.status === "undone" || e.status === "executed")) this.ctx.writesPoll.edited(e.page_id, []);
        // the tool wrote a ledger row (a new card, or a row whose status moved): the same row waits on its page
        // and its count follows; a re-sent row with the same status asks nothing
        if (f && f.card.status !== was) {
          try { this.ctx.deps.ledgerChanged?.(); } catch (err) { console.warn("EvoWiki assistant: ledger hook failed", err); }
        }
      }
      this.ctx.notify();
    };
  }

  /**
   * After a session read: a last question with no answer may still be running on the server (a durable turn that went on
   * while the plugin reloaded). Its stream is followed again from the start, so 正在思考 and the answer show and the
   * conversation stays busy until it ends. Nothing to follow (the turn is gone, or an inline server: 404, or an empty
   * stream) leaves the turn as it was read; any other failure is that turn's error.
   */
  async reattach(c: Conversation, sid: string): Promise<void> {
    const api = this.ctx.deps.api;
    const turn = c.turns[c.turns.length - 1];
    const mid = turn ? this.ctx.unanswered.get(turn) : undefined;
    if (!turn || mid === undefined || !api.resumeMessage || c.busy || !this.ctx.sessions.live() || !this.ctx.sessions.owns(c)) return;
    const who = this.ctx.sessions.whoKey();
    const gen = this.ctx.sessions.accountGen();
    const sameIdentity = (): boolean => this.ctx.sessions.sameAccount(who, gen) && this.ctx.sessions.owns(c);
    const stream = { ctl: new AbortController(), broken: false };
    if (this.ctx.abort.signal.aborted) stream.ctl.abort();
    this.turnStreams.set(turn, stream);
    const signal = stream.ctl.signal;
    let seen = 0;
    let lastId = `${mid}:0`;
    const sink = this.sink(c, turn, () => { seen++; });
    const onEvent = (e: AssistantEvent): void => { stream.broken = false; sink(e); };
    const onId = (id: string): void => { lastId = id; };
    let ended = (): void => {};
    const mine = new Promise<void>((r) => { ended = r; });
    c.busy = true; c.running = mine; turn.status = "streaming"; turn.thinking = true; turn.sentAt = Date.now(); turn.rev++;
    this.ctx.notify();
    const settle = (): void => { turn.status = "done"; turn.thinking = false; turn.rev++; };
    const stoppedHere = (): boolean => signal.aborted && !this.ctx.abort.signal.aborted;
    const canResume = (e: unknown): boolean => !(e instanceof OfflineError && e.timedOut)
      && ["offline", "broken"].includes(classifyError(e, "message").kind);
    const sleep = this.ctx.deps.sleep ?? ((ms: number) => new Promise<void>((r) => { window.setTimeout(r, ms); }));
    const aborted = new Promise<void>((r) => { signal.addEventListener("abort", () => r(), { once: true }); });
    try {
      for (let i = 0; ; i++) {
        if (!sameIdentity()) return;
        try {
          await api.resumeMessage(sid, lastId, onEvent, signal, onId);
          if (!sameIdentity()) return;
          if (turn.status !== "streaming") return;
          if (stoppedHere()) { if (turn.stopping) failTurn(turn, { kind: "aborted" }); return; }
          if (seen === 0 && i === 0) { settle(); return; }
          if (i >= RESUME_WAITS_MS.length) { failTurn(turn, { kind: "broken" }); return; }
        } catch (e) {
          if (!sameIdentity()) return;
          if (stoppedHere()) { if (turn.stopping) failTurn(turn, { kind: "aborted" }); return; }
          if (e instanceof ApiError && e.status === 404) { settle(); return; }
          const again = i < RESUME_WAITS_MS.length && turn.status === "streaming" && !signal.aborted && canResume(e);
          if (!again) { failTurn(turn, classifyError(e, "message")); return; }
        }
        stream.broken = true;
        await Promise.race([sleep(RESUME_WAITS_MS[i]!), aborted]);
        if (!sameIdentity()) return;
        if (stoppedHere()) { if (turn.stopping) failTurn(turn, { kind: "aborted" }); return; }
        if (signal.aborted || !this.ctx.sessions.live()) return;
      }
    } finally {
      if (this.turnStreams.get(turn) === stream) { stream.ctl.abort(); this.turnStreams.delete(turn); }
      if (c.running === mine) { c.busy = false; c.ending = null; }
      ended();
      this.ctx.notify();
    }
  }
}
