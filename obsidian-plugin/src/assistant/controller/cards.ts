/** The assistant controller's action cards: decide, undo, rate, the ledger sync. */
import { ApiError } from "../../api/errors";
import { tr } from "../../i18n/index";
import type { Decision } from "../client";
import { type ProposalCard, type VisualCardState, cardOpen, classifyError, ratingOf, type Rating, type Turn } from "../turn";
import { ewNotice } from "../../ui/ew-notice";
import { ACTION_COPY, ASSISTANT_COPY, RATING_COPY } from "../copy";
import { applyActionOut, cardPageIds, cardResult, cardRevise, cardPhase, cardSig, draftable, draftPayload, forward, revertDraft, rowOf, type ActionCardState, type QuizState, LEDGER_STALE } from "../card-state";
import type { ActionOut } from "../../wiki/bot/bot-schema";
import { retryable } from "../../wiki/revise/decisions";
import { GOAL_KIND } from "../goal-chat";
import { hasNewerRevise, inPageDraft, REVISE_KIND } from "../../wiki/revise/rows";
import { DRAFT_DEBOUNCE_MS, HandEditBlocked, KNOWN_KIND } from "./shared";
import type { Conversation } from "./types";
import type { ControllerContext } from "./context";

export class CardActions {
  /** Card ids whose 改动对比 was asked for. */
  private readonly diffAsked = new Set<string>();
  /** Per answer: the rating the server last confirmed, and the posts in flight (sent one after another, in click order). */
  private readonly rated = new WeakMap<Turn, { good: Rating; chain: Promise<void>; pending: number }>();
  /** In-page drafts this card is deciding itself (its own request is out): the shared decision then changes nothing here. */
  private readonly deciding = new Set<string>();
  /** In-flight visual inserts per card (token identity prevents stale completions from clearing a newer attempt). */
  private readonly insertingVisuals = new Map<VisualCardState, symbol>();
  /** In-flight card operations per card (token identity prevents stale completions from clobbering a newer attempt after A→B→A). */
  private readonly inFlightCards = new Map<object, { token: symbol; clear: () => void }>();

  constructor(private readonly ctx: ControllerContext) {}

  /** Capture account generation, server/user identity, and conversation ownership before any await. */
  private captureAccount(c: Conversation): () => boolean {
    const sessions = this.ctx.sessions;
    const who = typeof sessions.whoKey === "function" ? sessions.whoKey() : null;
    const gen = typeof sessions.accountGen === "function" ? sessions.accountGen() : null;
    const depGen = typeof this.ctx.deps.accountGen === "function" ? this.ctx.deps.accountGen() : null;
    const depIdentity = typeof this.ctx.deps.identity === "function" ? this.ctx.deps.identity() : null;
    const depWho = depIdentity ? JSON.stringify([depIdentity.server, depIdentity.user]) : null;
    return (): boolean => {
      if (this.ctx.abort?.signal.aborted) return false;
      if (!sessions.live()) return false;
      if (who !== null && gen !== null && typeof sessions.sameAccount === "function" && !sessions.sameAccount(who, gen)) return false;
      if (gen !== null && typeof sessions.accountGen === "function" && sessions.accountGen() !== gen) return false;
      if (who !== null && typeof sessions.whoKey === "function" && sessions.whoKey() !== who) return false;
      if (typeof sessions.owns === "function" && !sessions.owns(c)) return false;
      if (depGen !== null && typeof this.ctx.deps.accountGen === "function" && this.ctx.deps.accountGen() !== depGen) return false;
      if (depWho !== null && typeof this.ctx.deps.identity === "function") {
        const now = this.ctx.deps.identity();
        if (JSON.stringify([now.server, now.user]) !== depWho) return false;
      }
      return true;
    };
  }

  /** Clear busy state on the original card when an in-flight operation turns stale, without clobbering a newer attempt. */
  private clearStaleCard(card: object, token: symbol): void {
    const entry = this.inFlightCards.get(card);
    if (entry?.token !== token) return;
    this.inFlightCards.delete(card);
    entry.clear();
  }

  /** Account switched: invalidate in-flight card operations and reset busy flags so returning (A→B→A) can retry cleanly. */
  abortForIdentityChange(): void {
    this.insertingVisuals.clear();
    for (const { clear } of [...this.inFlightCards.values()]) clear();
    this.inFlightCards.clear();
    this.diffAsked.clear();
    for (const { timer } of this.ctx.ruleTimers.values()) window.clearTimeout(timer);
    this.ctx.ruleTimers.clear();
    for (const c of [...this.ctx.convs.values(), ...this.ctx.background]) {
      for (const turn of c.turns) {
        for (const card of turn.visuals) {
          if (card.status === "inserting") {
            card.status = "idle";
            card.note = "";
            turn.rev++;
          }
        }
      }
    }
  }

  /** The page's bar decided (or is deciding) an in-page draft: its card shows the same, at once. */
  followDecision(actionId: string): void {
    // any conversation held here: he may have moved to another note while the page's bar decided
    const conv = [this.ctx.sessions.conv(), ...this.ctx.convs.values(), ...this.ctx.background].find((c) => this.cardOf(c, actionId) !== null) ?? null;
    const found = this.cardOf(conv, actionId);
    if (!found || this.deciding.has(actionId) || !inPageDraft(found.card.kind)) return;
    const { card, turn } = found, d = this.ctx.deps.decisions!.get(actionId);
    // 重试 also goes for a draft whose 确认 already failed because the page moved
    if (cardPhase(card.status) !== "wait" && d.busy !== "redraft" && d.failed !== "redraft") return;
    card.busy = d.busy; card.retry = d.failed; card.error = "";
    this.changed(turn);
    if (d.settled !== null) this.syncLedger([d.settled], conv);
  }

  /** One request per click; ignored while the card is sending or already decided. */
  async decide(turnId: string, proposalId: string, d: Decision): Promise<void> {
    const c = this.ctx.sessions.conv(); if (!c || !this.ctx.sessions.live()) return;
    const turn = c.turns.find((t) => t.id === turnId);
    const card = turn?.proposals.find((p) => p.proposalId === proposalId);
    if (!turn || !card || !cardOpen(card)) return;
    const sameAccount = this.captureAccount(c);
    const prevStatus = card.status;
    const token = Symbol("proposal-decide");
    this.inFlightCards.set(card, {
      token,
      clear: () => { if (card.status === "sending") { card.status = prevStatus; turn.rev++; } },
    });
    const stillCurrent = (): boolean => sameAccount() && this.inFlightCards.get(card)?.token === token;
    card.status = "sending"; card.error = null; card.detail = ""; card.note = ""; turn.rev++;
    this.ctx.notify();
    try {
      if (d === "accept") {
        const ok = await this.handEditFirst(card, stillCurrent);
        if (!stillCurrent()) { this.clearStaleCard(card, token); return; }
        if (!ok) { card.status = "open"; return; }
      }
      if (!stillCurrent()) { this.clearStaleCard(card, token); return; }
      const r = await this.ctx.deps.api.decide(proposalId, d);
      if (!stillCurrent()) { this.clearStaleCard(card, token); return; }
      card.status = r.status;
      card.applied = r.applied ?? [];
      card.detail = r.detail ?? "";
      card.actionId = r.action_id; card.canUndo = r.can_undo;
      if (r.status === "accepted") {
        this.ctx.writesPoll.edited(card.draft.page_id, card.applied);
        // the server voided the other open drafts of this section (AssistantEditExecutor.voided_by): their cards say so now
        for (const t of c.turns) {
          for (const o of t.proposals) {
            if (o !== card && o.status === "open" && o.draft.kind === "rewrite_section" && card.draft.kind === "rewrite_section"
              && o.draft.page_id === card.draft.page_id && o.draft.section_id === card.draft.section_id) {
              o.status = "failed"; o.detail = LEDGER_STALE; t.rev++;
            }
          }
        }
      }
    } catch (e) {
      if (!stillCurrent()) { this.clearStaleCard(card, token); return; }
      card.status = "error";
      card.error = classifyError(e, "decide");
    } finally {
      const owned = this.inFlightCards.get(card)?.token === token;
      if (owned) this.inFlightCards.delete(card);
      if (owned && sameAccount()) { turn.rev++; this.ctx.notify(); }
    }
  }

  /** 撤销 on an accepted proposal card: the ledger row's undo (refused when the page changed since: the card says why). */
  async undoProposal(turnId: string, proposalId: string): Promise<void> {
    const c = this.ctx.sessions.conv(); if (!c || !this.ctx.sessions.live()) return;
    const turn = c.turns.find((t) => t.id === turnId);
    const card = turn?.proposals.find((p) => p.proposalId === proposalId);
    if (!turn || !card || !card.canUndo || card.undoing) return;
    const sameAccount = this.captureAccount(c);
    const token = Symbol("proposal-undo");
    this.inFlightCards.set(card, {
      token,
      clear: () => { if (card.undoing) { card.undoing = false; turn.rev++; } },
    });
    const stillCurrent = (): boolean => sameAccount() && this.inFlightCards.get(card)?.token === token;
    card.undoing = true; card.note = ""; turn.rev++;
    this.ctx.notify();
    try {
      const ok = await this.handEditFirst(card, stillCurrent);
      if (!stillCurrent()) { this.clearStaleCard(card, token); return; }
      if (!ok) return;
      await this.ctx.deps.api.undoAction(card.actionId);
      if (!stillCurrent()) { this.clearStaleCard(card, token); return; }
      card.status = "undone"; card.canUndo = false;
      this.ctx.writesPoll.edited(card.draft.page_id, card.applied);
      try { this.ctx.deps.ledgerChanged?.(); } catch (e) { console.warn("EvoWiki assistant: ledger hook failed", e); }
    } catch (e) {
      if (!stillCurrent()) { this.clearStaleCard(card, token); return; }
      card.note = ACTION_COPY.error(e);
    } finally {
      const owned = this.inFlightCards.get(card)?.token === token;
      if (owned) { this.inFlightCards.delete(card); card.undoing = false; }
      if (owned && sameAccount()) { turn.rev++; this.ctx.notify(); }
    }
  }

  /** Insert a chat visual preview into the target/active page after hand-edit sync, version capture, and staleness checks (G4.4b /). */
  async insertVisual(turnId: string, visualId: string): Promise<void> {
    const sessions = this.ctx.sessions;
    const c = sessions.conv();
    if (!c || !sessions.live()) return;
    const turn = c.turns.find((t) => t.id === turnId);
    const card = turn?.visuals.find((v) => v.visualId === visualId);
    if (!turn || !card || card.status === "inserting" || card.status === "inserted" || this.insertingVisuals.has(card)) return;
    const pageId = card.pageId ?? this.ctx.viewing ?? (this.ctx.active?.kind === "page" ? this.ctx.active.pageId : null);
    if (!pageId) {
      card.status = "error";
      card.note = tr("assistant.visual.noPage");
      turn.rev++;
      this.ctx.notify();
      return;
    }
    const api = this.ctx.deps.api;
    if (typeof api.insertVisual !== "function") return;

    // Capture account generation, identity, session, viewing page, and card before any await.
    const sessionId = c.sessionId;
    const viewing = this.ctx.viewing;
    const prevStatus = card.status;
    const who = typeof sessions.whoKey === "function" ? sessions.whoKey() : null;
    const gen = typeof sessions.accountGen === "function" ? sessions.accountGen() : null;
    const depGen = typeof this.ctx.deps.accountGen === "function" ? this.ctx.deps.accountGen() : null;
    const depIdentity = typeof this.ctx.deps.identity === "function" ? this.ctx.deps.identity() : null;
    const depWho = depIdentity ? JSON.stringify([depIdentity.server, depIdentity.user]) : null;

    const token = Symbol("visual-insert");
    this.insertingVisuals.set(card, token);

    const sameAccount = (): boolean => {
      if (this.insertingVisuals.get(card) !== token) return false;
      if (this.ctx.abort?.signal.aborted) return false;
      if (!sessions.live()) return false;
      if (who !== null && gen !== null && typeof sessions.sameAccount === "function" && !sessions.sameAccount(who, gen)) return false;
      if (gen !== null && typeof sessions.accountGen === "function" && sessions.accountGen() !== gen) return false;
      if (who !== null && typeof sessions.whoKey === "function" && sessions.whoKey() !== who) return false;
      if (typeof sessions.owns === "function" && !sessions.owns(c)) return false;
      if (depGen !== null && typeof this.ctx.deps.accountGen === "function" && this.ctx.deps.accountGen() !== depGen) return false;
      if (depWho !== null && typeof this.ctx.deps.identity === "function") {
        const now = this.ctx.deps.identity();
        if (JSON.stringify([now.server, now.user]) !== depWho) return false;
      }
      return true;
    };

    const cardStillInConv = (): boolean => {
      if (c.sessionId !== sessionId) return false;
      const curTurn = c.turns.find((t) => t.id === turnId);
      return curTurn === turn && curTurn.visuals.includes(card);
    };

    const stillValid = (): boolean => {
      if (!sameAccount()) return false;
      if (sessions.conv() !== c) return false;
      if (!cardStillInConv()) return false;
      if (this.ctx.viewing !== viewing) return false;
      return true;
    };

    // Recover card status if aborted before the write request went out (e.g. rapid page switch within the same live account).
    const revertPreSend = (): void => {
      if (!sameAccount() || !cardStillInConv() || card.status !== "inserting") return;
      card.status = prevStatus;
      turn.rev++;
      if (sessions.conv() === c) this.ctx.notify();
    };

    card.status = "inserting";
    card.note = "";
    turn.rev++;
    this.ctx.notify();

    try {
      // 1. Flush any local vault hand-edits before reading versions or touching the page on the server.
      if (this.ctx.deps.handEditFirst) {
        const ok = await this.ctx.deps.handEditFirst(pageId);
        if (!stillValid()) {
          revertPreSend();
          return;
        }
        if (!ok) {
          card.status = "error";
          card.note = ASSISTANT_COPY.proposalHandBlocked;
          turn.rev++;
          this.ctx.notify();
          return;
        }
      }

      // 2. Collect synchronized page and section versions after hand-edit sync.
      let syncedPageVer: string | null = null;
      let syncedSecVer: string | null = null;
      if (this.ctx.deps.pageVersions) {
        const versions = await this.ctx.deps.pageVersions(pageId, card.sectionId ?? null);
        if (!stillValid()) {
          revertPreSend();
          return;
        }
        syncedPageVer = nonEmpty(versions?.pageVersion);
        syncedSecVer = nonEmpty(versions?.sectionVersion);
        if (versions === null || (!syncedPageVer && !(card.sectionId && syncedSecVer))) {
          card.status = "error";
          card.note = tr("assistant.visual.versionUnavailable");
          turn.rev++;
          this.ctx.notify();
          return;
        }
      }

      const expectedPageVersion = syncedPageVer ?? nonEmpty(card.pageVersion);
      const expectedSectionVersion = syncedSecVer ?? nonEmpty(card.sectionVersion);

      const out = await api.insertVisual({
        page_id: pageId,
        ...(card.sectionId ? { section_id: card.sectionId } : {}),
        title: card.title,
        block: card.block,
        ...(expectedPageVersion ? { expected_page_version: expectedPageVersion } : {}),
        ...(expectedSectionVersion ? { expected_section_version: expectedSectionVersion } : {}),
        idempotency_key: `vis_insert:${sessionId ?? "local"}:${card.visualId}:${pageId}`,
      });

      // 3. Re-verify account generation, session, card, and viewing page before applying side effects.
      if (!stillValid()) {
        // Same-account page/session switch while request was in flight: do not mark inserted on
        // the switched view, and never leave the card permanently wedged at "inserting" (retrying
        // later uses the same idempotency_key so the server replays the commit cleanly).
        if (sameAccount() && cardStillInConv() && card.status === "inserting") {
          card.status = prevStatus;
          turn.rev++;
        }
        return;
      }

      card.status = "inserted";
      card.actionId = out.action_id;
      card.note = tr("assistant.visual.inserted");
      this.ctx.writesPoll.edited(out.page_id, [out.section_id]);
      try { this.ctx.deps.ledgerChanged?.(); } catch (e) { console.warn("EvoWiki assistant: ledger hook failed", e); }
      turn.rev++;
      this.ctx.notify();
    } catch (e) {
      if (!stillValid()) {
        if (sameAccount() && cardStillInConv() && card.status === "inserting") {
          card.status = prevStatus;
          turn.rev++;
        }
        return;
      }
      card.status = "error";
      card.note = visualErrorNote(e);
      turn.rev++;
      this.ctx.notify();
    } finally {
      if (this.insertingVisuals.get(card) === token) this.insertingVisuals.delete(card);
    }
  }

  private async handEditFirst(card: ProposalCard, stillCurrent?: () => boolean): Promise<boolean> {
    const ok = await (this.ctx.deps.handEditFirst?.(card.draft.page_id) ?? true);
    if (!ok && (stillCurrent === undefined || stillCurrent())) card.note = ASSISTANT_COPY.proposalHandBlocked;
    return ok;
  }

  // ---------------- answer ratings ----------------

  /**
   * 👍 / 👎 (with 👎's reason chip and note) on a finished answer: shown at once, then posted. Posts of one answer go one
   * after another (the server keeps the latest); a failed one puts back the last rating the server confirmed and says so.
   */
  async rate(turnId: string, next: Rating): Promise<void> {
    const c = this.ctx.sessions.conv(); if (!c || !this.ctx.sessions.live()) return;
    const turn = c.turns.find((t) => t.id === turnId);
    const sid = c.sessionId;
    if (!turn || turn.status !== "done" || turn.answerId === null || sid === null) return;
    const sameAccount = this.captureAccount(c);
    const want: Rating = next.value === "down" ? { value: "down", chips: [...next.chips], note: next.note } : { value: next.value, chips: [], note: "" };
    const st = this.rated.get(turn) ?? { good: turn.rating, chain: Promise.resolve(), pending: 0 };
    this.rated.set(turn, st);
    turn.rating = want;
    st.pending++;
    this.ctx.notify();
    const mid = turn.answerId;
    const post = async (): Promise<void> => {
      try {
        if (!sameAccount()) {
          if (st.pending === 1) turn.rating = st.good;
          return;
        }
        const out = await this.ctx.deps.api.rate(sid, mid, want);
        if (!sameAccount()) return;
        st.good = ratingOf(out);
        if (st.pending === 1) turn.rating = st.good;
      } catch (e) {
        if (!sameAccount()) {
          if (st.pending === 1) turn.rating = st.good;
          return;
        }
        console.warn("EvoWiki assistant: could not save the rating", e);
        if (st.pending === 1) turn.rating = st.good;     // a later click still on its way decides what shows
        ewNotice(RATING_COPY.error(e));
      } finally {
        st.pending--;
        if (sameAccount()) this.ctx.notify();
      }
    };
    st.chain = st.chain.then(post);
    await st.chain;
  }

  // ---------------- action cards, quizzes, writing status ----------------

  /** The card with this ledger id in the conversation (the first turn that has it) and its turn. */
  /**
   * 查看详情: opens the action's result (card-state.ts cardResult). False: none to open here (an RSI row: its row in 个性化 · 活动记录, the
   * caller's), or no destinations wired.
   */
  showResult(actionId: string): boolean {
    const r = this.ctx.deps.results;
    const found = [...this.ctx.convs.values(), ...this.ctx.background].map((c) => this.cardOf(c, actionId)).find((x) => x !== null);
    const res = found ? cardResult(found.card) : null;
    if (!r || res === null) return false;
    if (res.kind === "page") { r.openPage(res.pageId, res.sectionId, res.blockId ?? null); return true; }
    if (res.kind === "goal") { if (this.ctx.goalRuns.has(actionId)) this.ctx.lastRun = actionId; r.openGoal(actionId, res.mapId); return true; }
    if (res.kind === "memory") { if (r.openMemory) r.openMemory(res.slug); else r.openRules(); return true; }
    if (res.kind === "rules") { r.openRules(); return true; }
    return false;
  }

  /** Open the actual section using the same destination as an action result. */
  showProposal(turnId: string, proposalId: string): void {
    const card = this.ctx.sessions.conv()?.turns.find((t) => t.id === turnId)?.proposals.find((p) => p.proposalId === proposalId);
    if (card) this.ctx.deps.results?.openPage(card.draft.page_id, card.draft.section_id);
  }

  cardOf(c: Conversation | null, actionId: string): { card: ActionCardState; turn: Turn } | null {
    for (const turn of c?.turns ?? []) {
      const card = turn.actions.find((a) => a.actionId === actionId);
      if (card) return { card, turn };
    }
    return null;
  }

  quizOf(quizId: string): { quiz: QuizState; turn: Turn } | null {
    for (const turn of this.ctx.sessions.conv()?.turns ?? []) {
      const quiz = turn.quizzes.find((z) => z.quizId === quizId);
      if (quiz) return { quiz, turn };
    }
    return null;
  }

  changed(turn: Turn): void { turn.rev++; this.ctx.notify(); }

  /** 确认: approve the row, with the learner's edited list when it was changed. The card becomes the finished action. */
  async confirmAction(actionId: string): Promise<void> { await this.decideAction(actionId, "approve"); }

  /** Keep keystrokes without rebuilding the focused editor. */
  editRuleText(actionId: string, text: string): void {
    const c = this.ctx.sessions.conv();
    const found = this.cardOf(c, actionId);
    if (!c || !found || found.card.kind !== "rule" || cardPhase(found.card.status) !== "wait" || found.card.busy !== null || found.card.ruleText === null) return;
    const sameAccount = this.captureAccount(c);
    found.card.ruleText = text;
    found.card.edited = true;
    // kept on the row after he pauses (the card is not redrawn meanwhile: the editor keeps its focus)
    const id = actionId;
    window.clearTimeout(this.ctx.ruleTimers.get(id)?.timer);
    const run = (): void => {
      if (this.ctx.ruleTimers.get(id)?.run !== run) return;
      this.ctx.ruleTimers.delete(id);
      if (!sameAccount()) return;
      const f = this.cardOf(this.ctx.sessions.conv(), id);
      if (f && f.card.kind === "rule" && cardPhase(f.card.status) === "wait" && f.card.busy === null) this.ctx.drafts.draftEdited(c, f.card, f.turn, true);
    };
    this.ctx.ruleTimers.set(id, { timer: window.setTimeout(run, DRAFT_DEBOUNCE_MS), run });
  }

  /** 取消: the row is rejected, nothing changes. */
  async cancelAction(actionId: string): Promise<void> { await this.decideAction(actionId, "reject"); }

  /**
   * 重试 on an in-page draft that no longer fits its page (it waits, or its 确认 failed because the page moved): the server
   * writes it again for the same request against the page as it is now (a practice: this row, a new draft, waiting again;
   * a materials draft: a new row, which the ledger read brings). One decision with the page's bar (decisions.ts).
   */
  async redraftAction(actionId: string): Promise<void> {
    const conv = this.ctx.sessions.conv();
    const found = this.cardOf(conv, actionId), api = this.ctx.deps.api;
    if (!conv || !found || !this.ctx.sessions.live() || api.redraftAction === undefined) return;
    const { card, turn } = found;
    if (card.busy !== null) return;
    const sameAccount = this.captureAccount(conv);
    const shared = inPageDraft(card.kind) ? this.ctx.deps.decisions : undefined;
    if (shared !== undefined && !shared.start(actionId, "redraft")) return;
    const token = Symbol("action-redraft");
    this.inFlightCards.set(card, {
      token,
      clear: () => {
        if (card.busy === "redraft") { card.busy = null; turn.rev++; }
        this.deciding.delete(actionId);
        if (shared !== undefined && shared.get(actionId).busy === "redraft") shared.clear(actionId);
      },
    });
    const stillCurrent = (): boolean => sameAccount() && this.inFlightCards.get(card)?.token === token;
    this.deciding.add(actionId);
    card.busy = "redraft"; card.error = ""; card.retry = null;
    this.changed(turn);
    try {
      const out = await api.redraftAction(actionId, card.contentHash);
      if (!stillCurrent()) { this.clearStaleCard(card, token); return; }
      if (out.action_id === actionId) applyActionOut(card, out); else card.busy = null;
      this.deciding.delete(actionId);
      shared?.clear(actionId);
    } catch (e) {
      if (!stillCurrent()) { this.clearStaleCard(card, token); return; }
      card.busy = null;
      card.error = ACTION_COPY.error(e);
      card.retry = retryable(e) ? "redraft" : null;
      await this.reloadChangedCard(e, card, stillCurrent);
      if (!stillCurrent()) { this.clearStaleCard(card, token); return; }
      this.deciding.delete(actionId);
      if (shared !== undefined) { if (card.retry !== null) shared.fail(actionId, "redraft"); else shared.clear(actionId); }
    } finally {
      const owned = this.inFlightCards.get(card)?.token === token;
      if (owned) this.inFlightCards.delete(card);
      if (owned && sameAccount()) {
        this.changed(turn);
        try { this.ctx.deps.ledgerChanged?.(); } catch (e) { console.warn("EvoWiki assistant: ledger hook failed", e); }
      }
    }
  }

  /** 撤销 of a done action. */
  async undoAction(actionId: string): Promise<void> { await this.decideAction(actionId, "undo"); }

  private async reloadChangedCard(error: unknown, card: ActionCardState, stillCurrent: () => boolean): Promise<void> {
    if (!(error instanceof ApiError && error.status === 409 && error.code === "action_changed")) return;
    if (!stillCurrent()) return;
    try {
      const rows = await this.ctx.deps.api.listActions();
      if (!stillCurrent()) return;
      if (rows.some((r) => r.action_id === card.actionId)) card.edited = false;
      this.syncLedger(rows);
    }
    catch (e) { if (stillCurrent()) console.warn("EvoWiki assistant: could not reload the changed card", e); }
  }

  private async decideAction(actionId: string, op: "approve" | "reject" | "undo"): Promise<void> {
    const conv = this.ctx.sessions.conv();
    const found = this.cardOf(conv, actionId);
    if (!conv || !found || !this.ctx.sessions.live()) return;
    const sameAccount = this.captureAccount(conv);
    const { card, turn } = found;
    const phase = cardPhase(card.status);
    if (card.busy !== null || (op === "undo" ? phase !== "live" : phase !== "wait")) return;
    if (op === "approve" && card.kind === "rule" && !card.ruleText?.trim()) return;
    if (op === "approve" && draftable(card) && card.draft.length === 0) return;
    window.clearTimeout(this.ctx.ruleTimers.get(actionId)?.timer); this.ctx.ruleTimers.delete(actionId);   // approve carries the text itself
    const saving = this.ctx.keeping.get(actionId);
    if (saving && !await saving.chain) return;       // a refused edit must never approve the reloaded row
    if (!sameAccount()) return;
    const expectedHash = saving?.hash ?? card.contentHash;
    if (card.busy !== null || cardPhase(card.status) !== (op === "undo" ? "live" : "wait")) return;
    // an in-page draft: one decision with the page's bar (claimed there; the bar follows its outcome)
    const dop = op === "undo" ? null : op;
    const shared = dop !== null && inPageDraft(card.kind) ? this.ctx.deps.decisions : undefined;
    if (shared !== undefined && dop !== null) {
      if (!shared.start(actionId, dop)) return;
      this.deciding.add(actionId);
    }
    const token = Symbol("action-decide");
    this.inFlightCards.set(card, {
      token,
      clear: () => {
        if (card.busy === op) { card.busy = null; turn.rev++; }
        this.deciding.delete(actionId);
        if (shared !== undefined && dop !== null && shared.get(actionId).busy === dop) shared.clear(actionId);
      },
    });
    const stillCurrent = (): boolean => sameAccount() && this.inFlightCards.get(card)?.token === token;
    card.busy = op; card.error = ""; card.retry = null;
    this.changed(turn);
    let decided: ActionOut | undefined;
    try {
      const api = this.ctx.deps.api;
      // an in-page draft is checked against the page's version: what he typed in its note goes up first
      const draftPage = op !== "reject" && inPageDraft(card.kind) ? card.revise?.pageId || "" : "";
      if (draftPage !== "" && this.ctx.deps.handEditFirst) {
        const ok = await this.ctx.deps.handEditFirst(draftPage);
        if (!stillCurrent()) { this.clearStaleCard(card, token); return; }
        if (!ok) throw new HandEditBlocked();
      }
      if (!stillCurrent()) { this.clearStaleCard(card, token); return; }
      const sent = op === "approve" ? draftPayload(card) : null, rows = card.draft.map((d) => ({ ...d }));
      const out = op === "approve" ? await api.approveAction(actionId, sent ?? undefined, expectedHash)
        : op === "reject" ? await api.rejectAction(actionId, expectedHash) : await api.undoAction(actionId);
      if (!stillCurrent()) { this.clearStaleCard(card, token); return; }
      decided = out;
      applyActionOut(card, out);
      if (shared !== undefined) { this.deciding.delete(actionId); shared.settle(actionId, out); }
      // a goal confirmed with an edited list: the card counts the blocks that were confirmed (app.js blocksAct did)
      if (card.kind === GOAL_KIND && sent !== null && cardPhase(card.status) === "live" && card.items.length !== rows.length) {
        card.items = rows.map((d, k) => ({ key: d.key ?? `new${k}`, title: d.title, page_id: null, covers: d.covers !== "" ? d.covers : null, n: null, level: d.level !== "" ? d.level : null }));
        card.draft = card.items.map(rowOf);
      }
      const now = cardPhase(card.status);
      this.ctx.goals.settleGoalCard(card);
      // an in-page draft (materials / practice) confirmed or undone from the chat: the page's note follows the page (as
      // after any page save)
      const rv = inPageDraft(card.kind) ? card.revise?.pageId || out.revise?.page_id || out.page_id || "" : "";
      if (rv !== "" && (now === "live" || now === "undone")) this.ctx.writesPoll.edited(rv, []);
      if (now === "live") for (const id of cardPageIds(card)) this.ctx.fresh.add(id);
      if (op === "approve" && now === "live" && card.kind === KNOWN_KIND) void this.ctx.asks.askKnown(turn, actionId);
    } catch (e) {
      if (!stillCurrent()) { this.clearStaleCard(card, token); return; }
      card.busy = null;
      card.error = e instanceof HandEditBlocked ? ASSISTANT_COPY.proposalHandBlocked : ACTION_COPY.error(e);
      // did not go through: only a quiet 请重试 (the card draws it in place of the text)
      card.retry = retryable(e) ? op : null;
      await this.reloadChangedCard(e, card, stillCurrent);
      if (!stillCurrent()) { this.clearStaleCard(card, token); return; }
      if (shared !== undefined) {
        this.deciding.delete(actionId);
        if (dop !== null && card.retry !== null) shared.fail(actionId, dop); else shared.clear(actionId);
      }
    } finally {
      const owned = this.inFlightCards.get(card)?.token === token;
      if (owned) this.inFlightCards.delete(card);
      if (owned && sameAccount()) {
        this.changed(turn);
        if (decided !== undefined) this.ctx.goals.goalRow(conv, card, decided);
        try { this.ctx.deps.ledgerChanged?.(); } catch (e) { console.warn("EvoWiki assistant: ledger hook failed", e); }
      }
    }
  }

  /**
   * The ledger changed elsewhere (个性化 approved, rejected or undid a row): the cards of those rows follow, in place.
   * A draft still waiting keeps the learner's edits.
   */
  syncLedger(rows: readonly ActionOut[], c: Conversation | null = this.ctx.sessions.conv()): void {
    if (!c) return;
    let any = false;
    for (const turn of c.turns) {
      for (const card of turn.actions) {
        const row = rows.find((r) => r.action_id === card.actionId);
        if (!row || card.busy !== null) continue;
        // a materials draft: where its draft is (writing → ready / failed) and whether the page has a newer one
        // (a practice draft: where it is shown in the page, for the card's 在页面中查看)
        if (inPageDraft(card.kind) && row.revise != null) {
          const next = cardRevise(row, card.kind === REVISE_KIND && hasNewerRevise(rows, { action_id: row.action_id, page_id: row.revise.page_id || row.page_id }));
          if (JSON.stringify(next) !== JSON.stringify(card.revise)) { card.revise = next; turn.rev++; any = true; }
        }
        // Only forward: a stale row read after a local decision (still `proposed`) never pushes the card back.
        if (row.status !== card.status) {
          if (!forward(card.status, row.status)) continue;
        } else if (cardPhase(row.status) === "wait") {
          if (this.ctx.keeping.has(card.actionId) || (card.edited && card.contentHash !== row.content_hash)) continue;
          if (card.contentHash !== row.content_hash) {
            card.edited = false;
            applyActionOut(card, row);
            revertDraft(card);
            turn.rev++; any = true;
            this.ctx.goals.goalRow(c, card, row);
          } else if (card.kind === "rule") {
            const before = cardSig(card);
            applyActionOut(card, row);
            if (cardSig(card) !== before) { turn.rev++; any = true; }
          } else if (!draftable(card) && card.diff.length === 0 && row.diff.length > 0) { card.diff = row.diff.map((d) => ({ ...d })); turn.rev++; any = true; }
          continue;
        }
        const before = cardSig(card);
        applyActionOut(card, row);
        this.ctx.goals.settleGoalCard(card);
        if (cardSig(card) === before) continue;
        if (cardPhase(card.status) === "live") for (const id of cardPageIds(card)) this.ctx.fresh.add(id);
        turn.rev++; any = true;
        this.ctx.goals.goalRow(c, card, row);
      }
    }
    if (any) this.ctx.notify();
  }

  /** A waiting card without a page list shows 改动对比 from the ledger (one read per card). */
  wantDiff(c: Conversation, actionId: string): void {
    const f = this.cardOf(c, actionId);
    if (!f || draftable(f.card) || cardPhase(f.card.status) !== "wait" || f.card.diff.length > 0 || this.diffAsked.has(actionId)) return;
    const sameAccount = this.captureAccount(c);
    this.diffAsked.add(actionId);
    void (async () => {
      try {
        const row = (await this.ctx.deps.api.listActions("proposed")).find((r) => r.action_id === actionId);
        if (!sameAccount()) { this.diffAsked.delete(actionId); return; }
        if (!row || cardPhase(f.card.status) !== "wait" || f.card.busy !== null) return;
        applyActionOut(f.card, row);
        this.changed(f.turn);
      } catch (e) {
        this.diffAsked.delete(actionId);
        if (!sameAccount()) return;
        if (cardPhase(f.card.status) === "wait") { f.card.error = ACTION_COPY.error(e); this.changed(f.turn); }
      }
    })();
  }
}

function nonEmpty(value: string | null | undefined): string | null {
  return typeof value === "string" && value !== "" ? value : null;
}

/** Format visual insertion errors for the card note, unwrapping structured FastAPI `{code, message}` 409 payloads. */
function visualErrorNote(e: unknown): string {
  if (e instanceof ApiError && e.detail) {
    const trimmed = e.detail.trim();
    if (trimmed.startsWith("{")) {
      try {
        const parsed = JSON.parse(trimmed) as { message?: unknown; detail?: unknown };
        if (typeof parsed.message === "string" && parsed.message.trim() !== "") return parsed.message.trim();
        if (typeof parsed.detail === "string" && parsed.detail.trim() !== "") return parsed.detail.trim();
      } catch { /* fall through to ACTION_COPY.error */ }
    } else if (!trimmed.startsWith("[")) {
      return trimmed;
    }
  }
  return ACTION_COPY.error(e);
}
