/** The assistant controller's conversations: which one shows, identity changes, persistence, resume after a reload, the restored turns. */
import { AbortedError, ApiError } from "../../api/errors";
import { sessionKey, type ActiveNote, type ConvTarget } from "../session-store";
import { askOf, classifyError, newTurn, ratingOf, rowFields, visualOf, type Quote, type Turn } from "../turn";
import { ASSISTANT_COPY, historyReason } from "../copy";
import { fromOut } from "../attachments";
import { newActionCard } from "../card-state";
import { type ActionCard, type MessageOut, type SessionOut } from "../types";
import { OMIT_PREFIX, sameActive, targetOf } from "./shared";
import type { Conversation } from "./types";
import type { ControllerContext } from "./context";

export class Sessions {
  /** Materials the stored answers cite that are deleted or cleaned up by now (GET session), and one a click found gone. */
  private readonly goneSources = new Set<string>();
  private resumeSeq = 0;
  private resumingId: string | null = null;
  private restoreSeq = 0;
  /** Account generation bumped on every identityChanged(), invalidating stale callbacks even after A→B→A. */
  private gen = 0;
  /** Session ids deleted (or being deleted) in the current account generation: late reads of them never land or re-persist. */
  private readonly deletedSessions = new Set<string>();
  /** Per-conversation epoch bumped on clear / newSession / resume so delayed session creates cannot hijack a newer state. */
  private readonly convEpoch = new WeakMap<Conversation, number>();
  /** One session create per conversation epoch at a time (a turn and attachments added together share it). */
  private readonly opening = new Map<Conversation, { epoch: number; promise: Promise<string> }>();
  /** Active restore attempt per conversation so stale/interrupted restores never leave a conversation permanently loading. */
  private readonly restoring = new WeakMap<Conversation, { who: string; gen: number; sid: string; seq: number }>();

  constructor(private readonly ctx: ControllerContext) {}

  private noteGone(ids: readonly string[] | undefined): void { for (const id of ids ?? []) this.goneSources.add(id); }

  citationGone(id: string): boolean { return this.goneSources.has(id); }

  async openCitation(id: string, page: number): Promise<"opened" | "gone" | "failed"> {
    const who = this.whoKey();
    const gen = this.gen;
    const depGen = this.ctx.deps.accountGen?.();
    const r = await (this.ctx.deps.openCitation?.(id, page) ?? Promise.resolve("failed" as const));
    if (r === "gone" && this.sameAccount(who, gen) && (depGen === undefined || this.ctx.deps.accountGen?.() === depGen)) this.goneSources.add(id);
    return r;
  }

  /** He went from 学点新的 back to a note: the 助手 follows the note again (the panel reports it next). */
  followNotes(): void { this.ctx.heldFrom = null; this.ctx.holdFirst = false; }

  /** Shows target `t`'s conversation, kept while the panel re-reports the note that is open, as startGoalChat does. */
  showHeld(t: ConvTarget): void {
    const prev = this.ctx.active;
    this.ctx.holdFirst = false;
    this.show(t.kind === "free" ? { kind: "none" } : t);
    if (prev.kind !== "none") this.ctx.heldFrom = prev;
    else this.ctx.holdFirst = true;
  }

  /** Idempotent for the same key. A conversation seen for the first time with a stored session id starts one read. */
  show(active: ActiveNote): void {
    // the note open now, whichever conversation shows (a held one too): every message names its page
    this.ctx.viewing = active.kind === "page" ? active.pageId : null;
    if (this.ctx.heldPage !== null && active.kind === "page" && active.pageId === this.ctx.heldPage) return;
    if (this.ctx.heldPage !== null && (active.kind === "page" || active.kind === "note")) this.ctx.heldPage = null;
    if (this.ctx.holdFirst && active.kind !== "none") { this.ctx.holdFirst = false; this.ctx.heldFrom = active; return; }
    if (this.ctx.heldFrom !== null && sameActive(this.ctx.heldFrom, active)) return;
    this.ctx.heldFrom = null;
    if (this.ctx.models === null && !this.ctx.modelsLoading) void this.ctx.modelPicker.loadModels();   // the picker's first read
    const changed = !sameActive(this.ctx.active, active);
    this.ctx.active = active;
    const t = targetOf(active);
    const key = sessionKey(this.ctx.deps.identity(), t);
    const had = this.ctx.convs.get(key);
    if (had) {
      had.target = t;
      // made before any show (conv(): the composer's conversation) with a stored session never read, or a restore interrupted by an account switch
      if (this.ctx.unread.has(had) || (had.restore === "loading" && had.sessionId !== null && !this.hasActiveRestore(had))) void this.restoreConv(had);
      else if (changed) this.ctx.notify();
      return;
    }
    const c = this.create(key, t);
    this.ctx.notify();
    if (c.sessionId !== null) void this.restoreConv(c);
  }

  create(key: string, t: ConvTarget): Conversation {
    const c: Conversation = {
      key, target: t, sessionId: this.configured() ? this.ctx.deps.store.get(key) : null, turns: [],
      draft: "", quote: null, busy: false, attachments: [], restore: "none", recap: null,
    };
    this.ctx.convs.set(key, c);
    if (c.sessionId !== null) this.ctx.unread.add(c);
    return c;
  }

  /**
   * The server or user changed: the same note is re-shown under the new identity (its own conversation; at most the
   * one restore read for a stored session id). Called once by main.ts after settings reinit.
   */
  identityChanged(): void {
    this.gen++;
    this.resumeSeq++;
    this.resumingId = null;
    this.goneSources.clear();
    this.deletedSessions.clear();
    this.opening.clear();
    this.ctx.historyList.resetIdentity();
    this.ctx.streamer.abortForIdentityChange();
    this.ctx.composer.abortForIdentityChange();
    this.ctx.cards?.abortForIdentityChange();
    this.ctx.writesPoll?.resetIdentity();
    for (const c of this.ctx.convs.values()) {
      this.restoring.delete(c);
      if (c.restore === "loading" && c.sessionId !== null) {
        c.restore = "none";
        this.ctx.unread.add(c);
      }
    }
    for (const r of this.ctx.goalRuns.values()) r.dispose();          // another server / user: its rows are not these
    this.ctx.goalRuns.clear();
    this.ctx.heldPage = null;
    this.ctx.heldFrom = null;
    this.ctx.lastRun = null;
    this.ctx.savedLast = null;
    this.ctx.selectionDone = null;
    this.ctx.modelsSeq++;
    this.ctx.modelsLoading = false;
    this.ctx.modelPicking = false;
    this.ctx.models = null;
    this.ctx.modelsError = undefined;
    this.ctx.modelsOpen = false;
    const a = this.ctx.active;
    this.ctx.active = { kind: "none" };
    this.ctx.holdFirst = false;
    this.show(a);
  }

  /** A session was deleted (200 or 202): cancel any in-flight resume of it and reject late reads of it. */
  markDeleted(sessionId: string): void {
    this.deletedSessions.add(sessionId);
    if (this.resumingId === sessionId) {
      this.resumeSeq++;
      this.resumingId = null;
    }
  }

  private epochOf(c: Conversation): number { return this.convEpoch.get(c) ?? 0; }

  private bumpEpoch(c: Conversation): void {
    this.convEpoch.set(c, this.epochOf(c) + 1);
    this.opening.delete(c);
  }

  private hasActiveRestore(c: Conversation): boolean {
    const cur = this.restoring.get(c);
    return cur !== undefined && cur.sid === c.sessionId && this.sameAccount(cur.who, cur.gen) && this.owns(c);
  }

  /** The identity an upload started under: a switched server / user drops it (no request goes out under the new one). */
  whoKey(): string {
    const id = this.ctx.deps.identity();
    return JSON.stringify([id.server, id.user]);
  }

  accountGen(): number { return this.gen; }

  /** True only while both the active identity string AND account generation match (rejects A→B→A stale callbacks). */
  sameAccount(who: string, gen: number): boolean { return this.gen === gen && this.whoKey() === who; }

  /** True only when conversation `c` belongs to the currently active identity. */
  owns(c: Conversation): boolean { return c.key === sessionKey(this.ctx.deps.identity(), c.target); }

  /**
   * The demo's +: a conversation with questions is forgotten (stored id and turns; the draft and quote stay) and a
   * new one starts; an empty one only closes the history view. No request. The input gets the focus either way.
   */
  async newSession(): Promise<void> {
    const c = this.conv(); if (!c) return;
    this.resumeSeq++;
    this.resumingId = null;
    this.ctx.history = { ...this.ctx.history, open: false, notice: "" };
    this.ctx.focusTick++;
    if (c.busy || c.ending) { this.detach(c); this.ctx.notify(); await this.save(c.key, null); return; }
    this.bumpEpoch(c);
    if (c.turns.length === 0 && c.sessionId === null) { this.ctx.notify(); return; }
    this.clear(c);
    this.ctx.notify();
    if (this.ctx.deps.store.get(c.key) !== null) await this.save(c.key, null);
  }

  /**
   * A conversation with a running turn makes way for a new one under its key: it goes on in the background (its turn
   * keeps streaming into it; nothing it does writes the stored session id of the key any more), and a fresh conversation
   * takes the key with the composer's draft, quote and uploaded attachments. Returns the fresh one.
   */
  detach(c: Conversation): Conversation {
    this.ctx.convs.delete(c.key);
    this.ctx.background.add(c);
    const fresh = this.create(c.key, c.target);
    fresh.sessionId = null;
    this.ctx.unread.delete(fresh);
    fresh.draft = c.draft; fresh.quote = c.quote;
    fresh.attachments = c.attachments.filter((a) => a.sourceId !== undefined && a.status !== "uploading");
    c.draft = ""; c.quote = null; c.attachments = c.attachments.filter((a) => !fresh.attachments.includes(a));
    this.ctx.composer.rebindAttachments(fresh, fresh.attachments);
    return fresh;
  }

  /** The conversation is the one shown under its key (not one sent to the background). */
  private isShown(c: Conversation): boolean { return this.ctx.convs.get(c.key) === c; }

  clear(c: Conversation): void {
    this.bumpEpoch(c);
    this.restoring.delete(c);
    c.sessionId = null; c.turns = []; c.restore = "none"; c.recap = null;
    this.ctx.focusTick++;
  }

  /**
   * A history row: the current conversation becomes that session (messages, proposal decisions; later questions go to
   * it). A failed read keeps the current conversation and says so in the list.
   */
  async resume(sessionId: string): Promise<"ok" | "gone" | "failed"> {
    let c = this.conv();
    const fail = (reason: string): void => {
      this.ctx.history = { ...this.ctx.history, notice: `${ASSISTANT_COPY.resumeFailed}：${reason}` };
      this.ctx.notify();
    };
    if (!this.live()) return "failed";
    if (!c) { fail(ASSISTANT_COPY.resumeNoNote); return "failed"; }
    if (this.deletedSessions.has(sessionId)) return "gone";
    if (c.sessionId === sessionId && c.restore === "none" && !this.ctx.unread.has(c)) {
      this.resumeSeq++;
      this.resumingId = null;
      this.ctx.history = { ...this.ctx.history, open: false, q: "", notice: "" };
      // reopened where it is: a 我早会了 whose confirm question could not be read asks it again (KNOWN_COPY.itemFailed)
      this.ctx.asks.askKnownAgain(c);
      this.ctx.notify();
      return "ok";
    }
    // the session of a conversation sent to the background: that conversation comes back as it is (its turn may still run)
    const cur = c;
    const back = [...this.ctx.background].find((b) => b.key === cur.key && b.sessionId === sessionId);
    if (back !== undefined) {
      this.resumeSeq++;
      this.resumingId = null;
      const composer = cur.busy || cur.ending ? this.detach(cur) : cur;          // the composer's text goes along
      this.ctx.background.delete(back);
      this.ctx.convs.set(back.key, back);
      back.draft = composer.draft; back.quote = composer.quote; back.attachments = composer.attachments;
      composer.draft = ""; composer.quote = null; composer.attachments = [];
      this.ctx.composer.rebindAttachments(back, back.attachments);
      this.ctx.history = { ...this.ctx.history, open: false, q: "", notice: "" };
      this.ctx.notify();
      await this.save(back.key, sessionId);
      return "ok";
    }
    const seq = ++this.resumeSeq;
    this.resumingId = sessionId;
    const who = this.whoKey();
    const gen = this.gen;
    this.ctx.unread.delete(c);                 // this read is the one: the panel's own first read must not run as well
    this.ctx.history = { ...this.ctx.history, notice: "" };
    try {
      const out = await this.ctx.deps.api.getSession(sessionId);
      if (seq !== this.resumeSeq || !this.sameAccount(who, gen) || !this.live() || this.deletedSessions.has(sessionId)) return "failed";
      this.resumingId = null;
      this.noteGone(out.gone_sources);
      if (c.busy || c.ending) c = this.isShown(c) ? this.detach(c) : this.conv() ?? c;
      this.bumpEpoch(c);
      this.restoring.delete(c);
      this.ctx.unread.delete(c);
      c.sessionId = sessionId;
      c.turns = this.turnsFrom(out);
      c.recap = out.recap ?? null;
      c.restore = "none";
      this.ctx.keptGoals.restoreGoals(c, out);
      this.ctx.history = { ...this.ctx.history, open: false, q: "", notice: "" };
      this.ctx.notify();
      await this.save(c.key, sessionId);
      if (seq !== this.resumeSeq || !this.sameAccount(who, gen) || !this.live() || c.sessionId !== sessionId) return "failed";
      void this.ctx.streamer.reattach(c, sessionId);
      this.ctx.asks.askKnownAgain(c);
      return "ok";
    } catch (e) {
      if (seq !== this.resumeSeq || !this.sameAccount(who, gen) || !this.live() || this.deletedSessions.has(sessionId)) return "failed";
      this.resumingId = null;
      const why = classifyError(e, "restore");
      fail(historyReason(why));
      return why.kind === "session_gone" ? "gone" : "failed";
    }
  }

  /** Re-runs a failed or interrupted restore (one read). */
  async reload(): Promise<void> {
    const c = this.conv();
    if (!c || !this.live() || c.sessionId === null) return;
    if (c.restore !== "failed" && !(c.restore === "loading" && !this.hasActiveRestore(c))) return;
    await this.restoreConv(c);
  }

  configured(): boolean {
    const id = this.ctx.deps.identity();
    return id.server !== "" && id.user !== "";
  }

  live(): boolean { return this.configured() && !this.ctx.abort.signal.aborted; }

  conv(): Conversation | null {
    const t = targetOf(this.ctx.active);
    const key = sessionKey(this.ctx.deps.identity(), t);
    // No note shown (before any show, too): the conversation without a page is there to type into. Its stored session
    // (the last free chat, e.g. after a plugin reload) is read once, after this call (it may run inside a render).
    const had = this.ctx.convs.get(key);
    if (had !== undefined || t.kind !== "free") return had ?? null;
    const c = this.create(key, t);
    if (c.sessionId !== null) queueMicrotask(() => { if (this.ctx.unread.has(c)) void this.restoreConv(c); });   // unless a show read it first
    return c;
  }

  /** The conversation's session id, creating it once per epoch (a pending create is shared). */
  session(c: Conversation): Promise<string> {
    if (c.sessionId !== null) return Promise.resolve(c.sessionId);
    const epoch = this.epochOf(c);
    const cur = this.opening.get(c);
    if (cur && cur.epoch === epoch) return cur.promise;
    const promise = this.open(c, epoch).finally(() => {
      if (this.opening.get(c)?.promise === promise) this.opening.delete(c);
    });
    this.opening.set(c, { epoch, promise });
    return promise;
  }

  private async open(c: Conversation, epoch: number): Promise<string> {
    const who = this.whoKey();
    const gen = this.gen;
    if (!this.live() || !this.owns(c)) throw new AbortedError();
    const stale = (): boolean => this.epochOf(c) !== epoch || c.sessionId !== null || this.ctx.abort.signal.aborted || this.gen !== gen;
    const t = c.target;
    // a page the server no longer has (its note left in the vault, another account's note) must not cost him the chat: the chat goes on without that page
    const r = await this.ctx.deps.api.createSession(t.kind === "page" ? { page_id: t.pageId } : t.kind === "note" ? { note_concept_id: t.conceptId } : {})
      .catch((e: unknown) => {
        if (t.kind === "page" && e instanceof ApiError && e.status === 404) {
          if (stale() || !this.live() || !this.sameAccount(who, gen) || !this.owns(c)) throw new AbortedError();
          return this.ctx.deps.api.createSession({});
        }
        throw e;
      });
    if (stale()) throw new AbortedError();
    c.sessionId = r.session_id;
    // If this write fails the in-memory id is still valid: the turn goes on with it (only the remembering is lost). A
    // conversation sent to the background meanwhile no longer owns the key's stored id.
    if (this.isShown(c)) await this.save(c.key, r.session_id);
    return r.session_id;
  }

  /** A plugin-data write that never throws: a failed save is logged and never freezes or fails a conversation. */
  async save(key: string, sessionId: string | null): Promise<void> {
    try { await this.ctx.deps.store.set(key, sessionId); } catch (e) { console.warn("EvoWiki assistant: could not save the session id", e); }
  }

  /** Marks a stored session as recently used (plugin-data write only, no request); skipped if the stored id changed. */
  async touch(c: Conversation, sid: string): Promise<void> {
    if (this.isShown(c) && this.ctx.deps.store.get(c.key) === sid) await this.save(c.key, sid);
  }

  /** Compare-and-clear: the stored id is removed only if it is still the one that turned out gone. */
  async forget(c: Conversation, sid: string): Promise<void> {
    if (c.sessionId === sid) c.sessionId = null;
    if (this.isShown(c) && this.ctx.deps.store.get(c.key) === sid) await this.save(c.key, null);
  }

  async restoreConv(c: Conversation): Promise<void> {
    if (!this.owns(c)) return;
    this.ctx.unread.delete(c);
    const sid = c.sessionId;
    if (sid === null) return;
    const who = this.whoKey();
    const gen = this.gen;
    const attempt = { who, gen, sid, seq: ++this.restoreSeq };
    this.restoring.set(c, attempt);
    c.restore = "loading"; this.ctx.notify();
    // the conversation was replaced (another note, another account, newer restore) while it was read: its turns are no one's now
    const stale = (): boolean => this.restoring.get(c) !== attempt || c.sessionId !== sid || !this.sameAccount(who, gen) || !this.owns(c) || this.deletedSessions.has(sid) || this.ctx.abort.signal.aborted || (this.ctx.convs.get(c.key) !== c && !this.ctx.background.has(c));
    try {
      const out = await this.ctx.deps.api.getSession(sid);
      if (stale()) return;
      this.noteGone(out.gone_sources);
      c.turns = this.turnsFrom(out);
      c.recap = out.recap ?? null;
      c.restore = "none";
      this.ctx.keptGoals.restoreGoals(c, out);
      for (const t of c.turns) for (const a of t.actions) this.ctx.cards.wantDiff(c, a.actionId);
      await this.touch(c, sid);
      if (stale()) return;
      void this.ctx.streamer.reattach(c, sid);
      this.ctx.asks.askKnownAgain(c);
    } catch (e) {
      if (stale()) return;
      if (classifyError(e, "restore").kind === "session_gone") {
        c.restore = "gone";
        await this.forget(c, sid);
      } else c.restore = "failed";
    } finally {
      if (this.restoring.get(c) === attempt) this.restoring.delete(c);
      if (this.sameAccount(who, gen)) this.ctx.notify();
    }
  }

  /** Each user message with the following assistant message is one finished turn; an unanswered one has an empty answer. */
  turnsFrom(out: SessionOut): Turn[] {
    const messages: MessageOut[] = out.messages;
    const decided = new Map((out.decisions ?? []).map((d) => [d.proposal_id, d]));
    const drafts = new Map((out.proposals ?? []).map((p) => [p.proposal_id, p]));
    const stored = new Map<string, ActionCard>((out.actions ?? []).map((a) => [a.action_id, a]));
    const visualsByMsg = new Map<string, typeof out.visuals>();
    for (const v of out.visuals ?? []) {
      const mid = v.message_id || "";
      const list = visualsByMsg.get(mid) ?? [];
      list.push(v);
      visualsByMsg.set(mid, list);
    }
    const shown = new Set<string>();     // an id re-listed by a later (undo) turn is the same card
    const turns: Turn[] = [];
    let open: Turn | null = null;
    for (const m of messages) {
      if (m.role === "user") {
        // The quote this question was sent with, replayed from the session record.
        const q = m.selection;
        const quote: Quote | null = q ? { kind: q.kind, text: q.text, heading: q.heading ?? null } : null;
        open = newTurn(this.ctx.deps.newId(), m.text, quote, (m.attachments ?? []).map((a) => fromOut(a)));
        open.messageId = m.message_id;
        open.status = "done";
        // how it was sent, as the session log stored it (学点新的's 开始 / 确认): its cards show as when it was live
        if (m.intent === "learn_goal" || m.intent === "diagnose") open.intent = m.intent;
        if (m.draft_id) open.diagnose = m.draft_id;
        this.ctx.unanswered.set(open, m.message_id);
        turns.push(open);
        continue;
      }
      const isOmit = m.message_id.startsWith(OMIT_PREFIX);
      if (isOmit && open !== null) {
        this.ctx.unanswered.delete(open);
        open = null;
      }
      // An assistant message with no question before it still shows, under an empty question.
      const t: Turn = open ?? newTurn(this.ctx.deps.newId(), "", null);
      if (!open) { t.status = "done"; turns.push(t); }
      this.ctx.unanswered.delete(t);
      t.answer = m.text;
      t.stopped = m.stopped === true;
      // The 「更早的 N 轮对话已省略」 notice (omit_<entry>) is no answer: it gets no 👍 / 👎 (the server knows no such answer).
      t.answerId = isOmit ? null : m.message_id;
      t.rating = ratingOf(m.rating);
      // The turn's stored tool calls: the same tool line a live turn showed (finished: ok / failed).
      t.tools = (m.tools ?? []).map((x) => ({ callId: x.call_id, name: x.name, effect: x.effect, summary: x.summary ?? "",
        status: x.ok ? "ok" : "failed", sources: x.sources ?? [], label: "", ...rowFields(x) }));
      const ids = (m.proposals ?? []).filter((id) => decided.get(id)?.detail !== "replaced");
      t.restored = { sources: m.sources ?? [], proposalCount: ids.length };
      // The same card a live stream builds: undecided → open (buttons work), decided → its latest result.
      t.proposals = ids.flatMap((id) => {
        const p = drafts.get(id);
        if (!p) return [];
        const d = decided.get(id);
        return [{ proposalId: id, draft: p.draft, status: d?.status ?? "open", applied: d?.applied ?? [], error: null, detail: d?.detail ?? "", change: p.change, actionId: d?.action_id ?? "", canUndo: d?.can_undo ?? false, undoing: false, note: "" }];
      });
      // The ledger cards and quizzes of the turn, with the ledger's status now.
      t.actions = (m.actions ?? []).flatMap((id) => {
        const a = stored.get(id);
        if (!a || shown.has(id)) return [];
        shown.add(id);
        return [newActionCard(a)];
      });
      // the question the turn ended on, still answerable while no message came after it: the turn ends with it, so it
      // sits under the answer, as it showed live
      t.visuals = (visualsByMsg.get(t.messageId) ?? visualsByMsg.get(m.message_id) ?? []).map((v) => visualOf(v));
      t.asks = (m.asks ?? []).map((x) => askOf(x, x.status));
      t.askAt = t.asks.length > 0 ? t.answer.length : null;
      // Where the live stream put the cards in the answer (text → card → text). The stored message carries it as
      // `card_at`; without it the whole answer shows above the cards.
      const at = m.card_at;
      t.cardAt = typeof at === "number" && at > 0 && at < m.text.length && t.actions.length > 0 ? at : null;
      open = null;
    }
    return turns;
  }
}
