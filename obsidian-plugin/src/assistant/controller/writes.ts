/** The assistant controller's page-write polling for the cards in view. */
import type { WritesTracker } from "../../wiki/writes-watcher";
import { cardPageIds, isWriting } from "../card-state";
import { sharedWritesFor, type WritesSnapshot } from "../../wiki/writes-watcher";
import { UNWRITTEN_POLL_MS, WRITES_MISSES, WRITES_POLL_MS, WRITES_RETRY_MS } from "./shared";
import type { Conversation } from "./types";
import type { ControllerContext } from "./context";

export class WritesPoller {
  private readonly tracker: WritesTracker = {
    due: () => this.pollAt,
    poll: (snap) => { this.pollAt = null; void this.readWrites(snap); },
  };
  private readonly misses = new Map<string, number>();
  /** Whether a panel showing the conversation is on screen (none registered: assumed so). */
  private readonly probes = new Set<() => boolean>();

  /** When the cards' writes are read next (a Date.now() time on the writes clock; null: no read due). */
  private pollAt: number | null = null;
  private untrack: (() => void) | null = null;
  constructor(private readonly ctx: ControllerContext) {}

  /** The controller is disposed: no read is due, the writes clock lets go of these cards. */
  dispose(): void {
    this.pollAt = null;
    this.untrack?.(); this.untrack = null;
  }

  /** Account switched: drop cached write state and any scheduled poll belonging to the old account. */
  resetIdentity(): void {
    this.pollAt = null;
    this.misses.clear();
    this.ctx.writes.clear();
    this.ctx.written.clear();
    this.ctx.fresh.clear();
  }

  private captureAccount(c?: Conversation | null): () => boolean {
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
      if (c && typeof sessions.owns === "function" && !sessions.owns(c)) return false;
      if (depGen !== null && typeof this.ctx.deps.accountGen === "function" && this.ctx.deps.accountGen() !== depGen) return false;
      if (depWho !== null && typeof this.ctx.deps.identity === "function") {
        const now = this.ctx.deps.identity();
        if (JSON.stringify([now.server, now.user]) !== depWho) return false;
      }
      return true;
    };
  }

  /** The pages of the shown cards. */
  private pollIds(): string[] {
    const ids = new Set<string>();
    for (const t of this.ctx.sessions.conv()?.turns ?? []) for (const a of t.actions) for (const id of cardPageIds(a)) ids.add(id);
    return [...ids];
  }

  /**
   * The cards' writes are read (on the writes clock) while a visible card has a page that is queued / planning / writing (and
   * once for a page never read); when nothing is, no read is due. Nothing else re-renders the cards: the renderer paints the status in place.
   */
  schedulePoll(): void {
    if (this.pollAt !== null || !this.ctx.sessions.live()) return;
    const ids = this.pollIds();
    const first = ids.some((id) => !this.ctx.written.has(id));
    const moving = ids.some((id) => this.pending(id));
    // a page still 未生成 starts when he opens it, from anywhere: looked at again now and then
    if (!first && !moving && !ids.some((id) => this.ctx.writes.get(id)?.state === "unwritten")) return;
    this.pollIn(first ? 0 : moving ? WRITES_POLL_MS : UNWRITTEN_POLL_MS);
  }

  private pollIn(ms: number): void {
    const feed = this.ctx.deps.writes;
    if (feed === undefined) return;
    this.pollAt = Date.now() + ms;
    this.untrack ??= feed.track(this.tracker);
    feed.wake();
  }

  /** A page still to ask about: queued / planning / writing, or one this session made that has no run yet (a few tries). */
  pending(id: string): boolean {
    const w = this.ctx.writes.get(id);
    if (isWriting(w)) return true;
    return (w === undefined || w.state === "unwritten") && this.ctx.fresh.has(id) && (this.misses.get(id) ?? 0) < WRITES_MISSES;
  }

  /** A panel that shows the conversation registers how to tell whether it is on screen; reads wait while none is. Returns the remover. */
  observeVisible(probe: () => boolean): () => void {
    this.probes.add(probe);
    this.schedulePoll();
    return () => { this.probes.delete(probe); };
  }

  private shown(): boolean { return this.probes.size === 0 || [...this.probes].some((p) => p()); }

  async readWrites(snap: WritesSnapshot | null): Promise<void> {
    const ids = this.pollIds();
    if (ids.length === 0 || !this.ctx.sessions.live()) return;
    // Hidden panel: nothing is asked; the clock looks again until it is on screen.
    if (!this.shown()) { this.pollIn(WRITES_POLL_MS); return; }
    const sameAccount = this.captureAccount(this.ctx.sessions.conv());
    try {
      const out = sharedWritesFor(snap, ids) ?? await this.ctx.deps.api.writes(ids);
      if (!sameAccount()) return;
      for (const id of ids) {
        const w = out.find((x) => x.page_id === id);
        if (w) this.ctx.writes.set(id, w); else this.ctx.writes.delete(id);
        if (w && w.state !== "unwritten") this.misses.delete(id); else this.misses.set(id, (this.misses.get(id) ?? 0) + 1);
        this.ctx.written.add(id);
      }
    } catch (e) {
      if (!sameAccount()) return;
      console.warn("EvoWiki assistant: could not read the writing status", e);
      if (this.ctx.sessions.live() && this.pollAt === null) this.pollIn(WRITES_RETRY_MS);
      return;
    }
    this.ctx.notify();
  }

  /** The page-edited hook; a throwing hook is logged and never changes the card. */
  /** The open proposal cards as the server has them now (a card the chat's 「好」 decided, its voided siblings); the page follows. */
  async syncProposals(c: Conversation): Promise<void> {
    if (c.sessionId === null) return;
    const sameAccount = this.captureAccount(c);
    if (!sameAccount()) return;
    try {
      const fresh = this.ctx.sessions.turnsFrom(await this.ctx.deps.api.getSession(c.sessionId)).flatMap((t) => t.proposals);
      if (!sameAccount()) return;
      for (const t of c.turns) {
        for (const o of t.proposals) {
          const n = fresh.find((x) => x.proposalId === o.proposalId);
          if (n === undefined || o.status !== "open" || n.status === "open") continue;
          Object.assign(o, { status: n.status, applied: n.applied, detail: n.detail, actionId: n.actionId, canUndo: n.canUndo });
          t.rev++;
          if (n.status === "accepted") this.edited(o.draft.page_id, n.applied);
        }
      }
      this.ctx.notify();
      try { this.ctx.deps.ledgerChanged?.(); } catch (e) { console.warn("EvoWiki assistant: ledger hook failed", e); }
    } catch (e) { if (sameAccount()) console.warn("EvoWiki assistant: could not read the cards after a confirm", e); }
  }

  edited(pageId: string, applied: string[]): void {
    try { this.ctx.deps.pageEdited?.(pageId, [...applied]); } catch (e) { console.warn("EvoWiki assistant: page-edited hook failed", e); }
  }
}
