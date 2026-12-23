/** The assistant controller's draft edits: a waiting draft's list edits, kept on the server after a pause. */
import { ApiError } from "../../api/errors";
import { type Turn } from "../turn";
import { ewNotice } from "../../ui/ew-notice";
import { ACTION_COPY } from "../copy";
import { addDraft, applyActionOut, renameDraft, cardPhase, draftable, keptDraft, moveDraft, removeDraft, revertDraft, wholeDraft, type ActionCardState } from "../card-state";
import type { Conversation } from "./types";
import type { ControllerContext } from "./context";

export class DraftSyncer {
  constructor(private readonly ctx: ControllerContext) {}

  /**
   * Draft edits change the card at once. A goal's blocks draft keeps each edit on its row as it happens (POST …/draft, so a
   * chat edit — edit_goal_blocks — starts from it); other drafts send their list at 确认.
   */
  moveDraft(actionId: string, from: number, to: number): void {
    const c = this.ctx.sessions.conv(), f = this.ctx.cards.cardOf(c, actionId);
    if (f && cardPhase(f.card.status) === "wait" && f.card.busy === null && moveDraft(f.card, from, to)) this.draftEdited(c!, f.card, f.turn);
  }

  removeDraft(actionId: string, k: number): void {
    const c = this.ctx.sessions.conv(), f = this.ctx.cards.cardOf(c, actionId);
    if (f && cardPhase(f.card.status) === "wait" && f.card.busy === null && removeDraft(f.card, k)) this.draftEdited(c!, f.card, f.turn);
  }

  addDraft(actionId: string, title: string): void {
    const c = this.ctx.sessions.conv(), f = this.ctx.cards.cardOf(c, actionId);
    if (f && cardPhase(f.card.status) === "wait" && f.card.busy === null && addDraft(f.card, title)) this.draftEdited(c!, f.card, f.turn);
  }

  /** 学点新的's ⋯ 改名 on a block of the waiting draft (kept on the row as {key, title}). */
  renameDraft(actionId: string, k: number, title: string): void {
    const c = this.ctx.sessions.conv(), f = this.ctx.cards.cardOf(c, actionId);
    if (f && cardPhase(f.card.status) === "wait" && f.card.busy === null && renameDraft(f.card, k, title)) this.draftEdited(c!, f.card, f.turn);
  }

  /** `quiet`: a rule's text being typed: the card is redrawn only when the save failed (its editor keeps the focus). */
  draftEdited(c: Conversation, card: ActionCardState, turn: Turn, quiet = false): void {
    if (!quiet) { this.ctx.cards.changed(turn); this.ctx.goals.goalRow(c, card); }
    const api = this.ctx.deps.api;
    if ((card.kind !== "rule" && !draftable(card)) || !api.editDraft || !this.ctx.sessions.live()) return;
    const k = this.ctx.keeping.get(card.actionId) ?? { chain: Promise.resolve(true), seq: 0, hash: card.contentHash };
    const seq = ++k.seq;
    this.ctx.keeping.set(card.actionId, k);
    k.chain = k.chain.then(async () => {
      if (seq !== k.seq || cardPhase(card.status) !== "wait") return false;      // a newer edit sends the newest list
      try {
        const sentText = card.ruleText;
        const out = await api.editDraft!(card.actionId, card.kind === "rule" ? { text: (sentText ?? "").trim() } : wholeDraft(card), k.hash);
        k.hash = out.content_hash;
        card.contentHash = k.hash;
        if (card.kind === "rule") { if (card.ruleText === sentText) card.edited = false; }
        else if (seq === k.seq && cardPhase(card.status) === "wait") keptDraft(card, out);
        if (quiet) return seq === k.seq;
      } catch (e) {
        ++k.seq;  // queued edits also came from the refused version
        // refused (e.g. 已经有这一块了) or the row is no longer waiting: the server's text, and the card as the row is
        ewNotice(e instanceof ApiError && e.status === 409 && e.detail.trim() !== "" ? e.detail : ACTION_COPY.error(e));
        if (cardPhase(card.status) === "wait" && card.kind !== "rule") revertDraft(card);
        try {
          const row = (await api.listActions()).find((r) => r.action_id === card.actionId);
          if (row !== undefined && card.busy === null) { card.edited = false; applyActionOut(card, row); if (cardPhase(card.status) === "wait" && card.kind !== "rule") revertDraft(card); }
        } catch (err) { console.warn("EvoWiki assistant: could not reload the draft row", err); }
      }
      this.ctx.cards.changed(turn);
      this.ctx.goals.goalRow(c, card);
      return seq === k.seq;
    });
    const saved = k.chain;
    void saved.finally(() => { if (k.chain === saved) this.ctx.keeping.delete(card.actionId); });
  }
}
