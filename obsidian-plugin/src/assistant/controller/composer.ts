/** The assistant controller's composer: the quote, the draft text, attachments and their uploads; nothing is sent from here. */
import { tr } from "../../i18n";
import { type Target } from "../session-store";
import { reviewTurnOf, type Quote, type Turn } from "../turn";
import { ewNotice } from "../../ui/ew-notice";
import { ASSISTANT_COPY, attachErrorText } from "../copy";
import { applyProgress, applyUploaded, failDraft, learning, newDraft, type AttachmentPort, type DraftAttachment, type TurnAttachment } from "../attachments";
import { MAX_ATTACHMENTS } from "../types";
import { MAX_FILE_BYTES, MAX_TOTAL_BYTES, bytesOf, sameActive, textFile, thumbOf } from "./shared";
import type { Conversation } from "./types";
import type { ControllerContext } from "./context";

export class Composer {
  /** Progress streams: a draft attachment's (by localId) and the import a use from the chat started (by "use:" + source id). */
  private readonly follows = new Map<string, AbortController>();
  /** Current owning conversation for each draft attachment (updated when detach() / resume() transfers attachments). */
  private readonly draftOwner = new WeakMap<DraftAttachment, Conversation>();

  constructor(private readonly ctx: ControllerContext) {}

  /** The controller is disposed: no progress stream is followed any more. */
  dispose(): void {
    for (const ctl of this.follows.values()) ctl.abort();
    this.follows.clear();
  }

  /** Account changed: abort in-flight progress streams and settle interrupted draft uploads so they never stay permanently uploading. */
  abortForIdentityChange(): void {
    for (const ctl of this.follows.values()) ctl.abort();
    this.follows.clear();
    for (const c of [...this.ctx.convs.values(), ...this.ctx.background]) {
      for (const d of c.attachments) {
        if (d.status === "uploading" || d.status === "reading") failDraft(d, ASSISTANT_COPY.attachLost);
      }
    }
  }

  /**
   * Shows the target with the quote attached to its composer. Sends nothing. The conversation goes on: only ＋ starts a new one.
   */
  attachQuote(target: Target, quote: Quote, reteach?: string): void {
    const c = this.showForQuote(target);
    if (!c) return;
    c.quote = quote; c.quoteLive = false;
    if (reteach !== undefined) { c.draft = reteach; c.reteachDraft = reteach; }
    this.ctx.focusTick++;
    this.ctx.notify();
  }

  /** 今天's review round moved: the chat's card follows (main.ts). */
  reviewChanged(): void { this.ctx.reviewTick++; this.ctx.notify(); }

  /** A quote from the review card (反馈, 看不懂) while the shown conversation holds the card: it stays in this conversation. False: it holds none. */
  quoteInReview(quote: Quote): boolean {
    const c = this.ctx.sessions.conv();
    if (!c || reviewTurnOf(c.turns) === null) return false;
    c.quote = quote;
    this.ctx.focusTick++;
    this.ctx.notify();
    return true;
  }

  /**
   * A selection too long to go as a quote (over MAX_QUOTE_CHARS): shown like attachQuote, but the text goes along as a
   * text attachment (the attachment path reads big text whole), never refused or cut. `draft`: words to put in the box
   * (sent by the learner once the attachment is read). False when this conversation takes no files.
   */
  async attachTextFile(target: Target, text: string, draft = ""): Promise<boolean> {
    if (!this.ctx.deps.attachments || !this.ctx.sessions.live()) return false;
    const c = this.showForQuote(target);
    if (!c) return false;
    if (draft !== "") c.draft = draft;
    this.ctx.focusTick++;
    await this.addFiles([textFile(text, ASSISTANT_COPY.selectionFile)]);
    return true;
  }

  /** attachQuote's first half: show the target's conversation, whatever it holds (the demo's askAssistant). */
  showForQuote(target: Target): Conversation | null {
    const was = this.ctx.active;
    this.ctx.holdFirst = false;
    this.ctx.sessions.show(target);
    if (!sameActive(was, target)) this.ctx.heldFrom = was;
    const c = this.ctx.sessions.conv();
    if (!c) return null;
    this.ctx.history = { ...this.ctx.history, open: false };
    return c;
  }

  /** Pasted text that would not fit in one message: added as a text attachment instead (the typed words stay). */
  async addPastedText(text: string): Promise<void> {
    await this.addFiles([textFile(text, ASSISTANT_COPY.pastedFile)]);
  }

  /** A web link dropped on the panel: into the draft, after what is typed (it is never dropped silently). */
  appendToDraft(text: string): void {
    const c = this.ctx.sessions.conv();
    const t = text.trim();
    if (!c || t === "") return;
    c.draft = c.draft.trim() === "" ? t : `${c.draft.replace(/\s+$/, "")} ${t}`;
    this.ctx.focusTick++;
    this.ctx.notify();
  }

  removeQuote(): void {
    const c = this.ctx.sessions.conv();
    if (!c || !c.quote) return;
    if (c.quoteLive === true) this.ctx.selectionDone = c.quote.text;
    c.quote = null; c.quoteLive = false;
    this.ctx.notify();
  }

  /**
   * His selection in the open note, whatever conversation the chat is on (a goal's stays on while its first page is read): the chip over the composer, the same as 问陪读助手 (× takes it off, 问 sends it),
   * following the selection. null: nothing selected, a live chip goes; a quote he asked for from the menu or the review card stays.
   */
  selectionChanged(quote: Quote | null): void {
    if (quote === null) this.ctx.selectionDone = null;
    const c = this.ctx.sessions.conv();
    if (!c) return;
    if (c.quote !== null && c.quoteLive !== true) return;
    const next = quote !== null && quote.text !== this.ctx.selectionDone ? quote : null;
    if (next?.text === c.quote?.text && next?.heading === c.quote?.heading) return;
    c.quote = next; c.quoteLive = next !== null;
    this.ctx.notify();
  }

  /** A page edit asked for by a card (its 重试): sent with intent reteach_section, so the turn has the page-edit rule and tool at once. */
  sendEdit(text: string): void {
    const c = this.ctx.sessions.conv();
    if (c === null) return;
    c.draft = text; c.reteachDraft = text;
    void this.ctx.streamer.send();
  }

  setDraft(text: string): void {
    const c = this.ctx.sessions.conv();
    if (!c) return;
    c.draft = text;
    this.ctx.notify();
  }

  /**
   * Files dropped / picked into the composer: each becomes a card that uploads (use ask, this conversation's session -
   * created first when there is none), then follows its reading until the source is usable. Send stays off meanwhile.
   * Files over MAX_ATTACHMENTS are not added (a notice says so).
   */
  async addFiles(files: File[]): Promise<void> {
    const c = this.ctx.sessions.conv(); const port = this.ctx.deps.attachments;
    if (!c || !port || !this.ctx.sessions.live() || files.length === 0) return;
    const room = Math.max(0, MAX_ATTACHMENTS - c.attachments.length);
    if (files.length > room) ewNotice(ASSISTANT_COPY.attachTooMany(MAX_ATTACHMENTS));
    // one file over MAX_FILE_BYTES, or the cards' sum over MAX_TOTAL_BYTES, is refused here: no upload that cannot work
    let sum = c.attachments.reduce((n, a) => n + a.bytes, 0);
    const fits: File[] = [];
    for (const f of files.slice(0, room)) {
      if (f.size > MAX_FILE_BYTES) { ewNotice(tr("assistant.attachTooBig", { v0: f.name })); continue; }
      if (sum + f.size > MAX_TOTAL_BYTES) { ewNotice(tr("assistant.attachTotalTooBig", { v0: f.name })); continue; }
      sum += f.size; fits.push(f);
    }
    const taken = fits.map((f) => ({ f, d: newDraft(this.ctx.deps.newId(), f, thumbOf(f)) }));
    if (taken.length === 0) return;
    c.attachments.push(...taken.map((x) => x.d));
    this.ctx.notify();
    const who = this.ctx.sessions.whoKey();
    const gen = this.ctx.sessions.accountGen();
    await Promise.all(taken.map(({ f, d }) => this.upload(c, port, f, d, who, gen)));
  }

  /** The card's x: stops its upload / reading follow and drops it (an uploaded source stays an unused ask material). */
  removeAttachment(localId: string): void {
    const c = this.ctx.sessions.conv(); if (!c) return;
    const d = c.attachments.find((a) => a.localId === localId);
    if (!d) return;
    this.follows.get(localId)?.abort();
    this.follows.delete(localId);
    this.drop(c, d);
    this.ctx.notify();
  }

  private drop(c: Conversation, d: DraftAttachment): void {
    if (d.thumb !== undefined && typeof URL.revokeObjectURL === "function") URL.revokeObjectURL(d.thumb);
    c.attachments = c.attachments.filter((a) => a !== d);
  }

  /**
   * After a turn's done (`outs`: its own cards, then the session's earlier attachments done re-sent after an action):
   * every card of each source takes the server's uses and expiry (a kept file has no 「N 天后清理」). A source that got its
   * first use beyond ask in this turn (the assistant inferred what the learner wants with it: a goal from it, past exams,
   * kept to learn) follows the import that use started (正在解析 + bar) - only while the server says a run is going
   * (`importing`): an already imported material shows no bar.
   */
  followNewUses(c: Conversation, kept: ReadonlySet<string>, outs: readonly TurnAttachment[]): void {
    const port = this.ctx.deps.attachments;
    if (!port || !this.ctx.sessions.live()) return;
    for (const out of outs) {
      const cards = c.turns.flatMap((t) => t.attachments.filter((a) => a.sourceId === out.sourceId).map((a) => ({ t, a })));
      if (cards.length === 0) continue;
      for (const { t, a } of cards) { a.uses = out.uses; a.expiresAt = out.expiresAt; a.importing = out.importing; t.rev++; }
      if (out.deleted || !learning(out.uses) || kept.has(out.sourceId) || !out.importing) continue;
      for (const { a } of cards) { a.progress = { done: 0, total: 0 }; a.error = ""; }
      void this.followImport(port, out.sourceId, cards);
    }
    this.ctx.notify();
  }

  /** Sources some card of the conversation already shows with a use beyond ask. */
  keptSources(c: Conversation): Set<string> {
    return new Set(c.turns.flatMap((t) => t.attachments.filter((a) => learning(a.uses)).map((a) => a.sourceId)));
  }

  /** The import a use started, until done / error. A lost stream only drops the bar (the use is recorded). */
  private async followImport(port: AttachmentPort, sourceId: string, cards: { t: Turn; a: TurnAttachment }[]): Promise<void> {
    const id = `use:${sourceId}`;
    this.follows.get(id)?.abort();
    const ctl = new AbortController();
    this.follows.set(id, ctl);
    const who = this.ctx.sessions.whoKey();
    const gen = this.ctx.sessions.accountGen();
    const mark = (f: (a: TurnAttachment) => void): void => {
      if (!this.ctx.sessions.sameAccount(who, gen)) return;
      for (const { t, a } of cards) { f(a); t.rev++; }
      this.ctx.notify();
    };
    try {
      await port.follow(sourceId, (p) => {
        if (ctl.signal.aborted) return;
        if (!this.ctx.sessions.sameAccount(who, gen)) { ctl.abort(); return; }
        if (p.kind === "progress") mark((a) => { a.progress = { done: p.done, total: p.total }; });
        else if (p.kind === "done") mark((a) => { a.progress = null; });
        else if (p.kind === "error") mark((a) => { a.progress = null; a.error = p.detail; });
      }, ctl.signal);
    } catch (e) {
      if (!ctl.signal.aborted) console.warn("EvoWiki assistant: lost the import progress of an attachment", e);
    } finally {
      if (this.follows.get(id) === ctl) this.follows.delete(id);
      if (!ctl.signal.aborted && this.ctx.sessions.sameAccount(who, gen) && cards.some(({ a }) => a.progress !== null)) mark((a) => { a.progress = null; });
    }
  }

  /** Rebinds transferred draft attachments (e.g. after `+` detach mid-turn) so active `"reading"` polls follow `target` instead of aborting. */
  rebindAttachments(target: Conversation, attachments: readonly DraftAttachment[]): void {
    const port = this.ctx.deps.attachments;
    const who = this.ctx.sessions.whoKey();
    const gen = this.ctx.sessions.accountGen();
    for (const d of attachments) {
      this.draftOwner.set(d, target);
      if (d.status !== "reading" || d.sourceId === undefined || this.follows.has(d.localId)) continue;
      if (!port || !this.ctx.sessions.live() || !this.ctx.sessions.owns(target)) continue;
      const here = (): boolean => {
        const cur = this.draftOwner.get(d) ?? target;
        return cur.attachments.includes(d) && this.ctx.sessions.live() && this.ctx.sessions.sameAccount(who, gen) && this.ctx.sessions.owns(cur);
      };
      void this.followDraft(port, d, here);
    }
  }

  /** One draft attachment: session (shared create), bytes, upload, then its reading until usable. Fails closed on the card. */
  private async upload(c: Conversation, port: AttachmentPort, f: File, d: DraftAttachment, who: string, gen: number): Promise<void> {
    this.draftOwner.set(d, c);
    const owner = (): Conversation => this.draftOwner.get(d) ?? c;
    const here = (): boolean => {
      const cur = owner();
      return cur.attachments.includes(d) && this.ctx.sessions.live() && this.ctx.sessions.sameAccount(who, gen) && this.ctx.sessions.owns(cur);
    };
    const settleInterrupted = (): void => {
      const cur = owner();
      if (cur.attachments.includes(d) && (d.status === "uploading" || d.status === "reading")) {
        failDraft(d, ASSISTANT_COPY.attachLost);
        this.ctx.notify();
      }
    };
    try {
      const sid = await this.ctx.sessions.session(c);
      const data = await bytesOf(f);
      if (!here()) { settleInterrupted(); return; }
      const out = await port.upload({ name: f.name, data }, sid);
      if (!here()) { settleInterrupted(); return; }
      // The same content again (a 200 dedupe) is the same source: one card for it.
      if (c.attachments.some((a) => a !== d && a.sourceId === out.id)) { this.drop(c, d); this.ctx.notify(); return; }
      applyUploaded(d, out);
      this.ctx.notify();
    } catch (e) {
      if (!here()) { settleInterrupted(); return; }
      failDraft(d, attachErrorText(e));
      this.ctx.notify();
      return;
    }
    if (d.status === "reading") await this.followDraft(port, d, here);
  }

  /** Follows a reading attachment until it is usable (ready / partial), fails, or is removed; then stops the stream. */
  private async followDraft(port: AttachmentPort, d: DraftAttachment, here: () => boolean): Promise<void> {
    const ctl = new AbortController();
    this.follows.set(d.localId, ctl);
    try {
      await port.follow(d.sourceId!, (p) => {
        if (ctl.signal.aborted) return;
        if (!here()) { ctl.abort(); return; }
        applyProgress(d, p);
        if (d.status !== "reading") ctl.abort();
        this.ctx.notify();
      }, ctl.signal);
    } catch (e) {
      // The upload went through; the reading stream broke (offline, a server error): not read through.
      if (!ctl.signal.aborted && here()) {
        console.warn("EvoWiki assistant: lost the reading progress of an attachment", e);
        failDraft(d, ASSISTANT_COPY.attachLost); this.ctx.notify();
      }
      return;
    } finally {
      if (this.follows.get(d.localId) === ctl) this.follows.delete(d.localId);
    }
    // The stream ended with the source still reading: never left spinning (fail closed; the user removes and re-adds).
    if (!ctl.signal.aborted && d.status === "reading" && here()) { failDraft(d, ASSISTANT_COPY.attachLost); this.ctx.notify(); }
  }
}
