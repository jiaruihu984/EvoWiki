/** The assistant controller's history list and 删除对话. */
import type { SessionSummaryOut } from "../types";
import type { ForgetDialog } from "../forget";
import { classifyError } from "../turn";
import { ewNotice } from "../../ui/ew-notice";
import { FORGET_COPY, historyReason } from "../copy";
import { forgetReason } from "./shared";
import type { ControllerContext } from "./context";

export class HistoryList {
  /** The conversations listed here, by id (a 「删除中」 row is no longer listed by the server: its title and place come from here). */
  private readonly titles = new Map<string, SessionSummaryOut>();
  /** Only the newest list request / resume is applied. */
  private listSeq = 0;

  constructor(private readonly ctx: ControllerContext) {}

  /** Account changed: drop any in-flight list/preview and clear the old user's history and forget dialog. */
  resetIdentity(): void {
    this.listSeq++;
    this.titles.clear();
    this.ctx.history = { open: false, q: "", status: "loading", items: [], error: "", notice: "", deleting: [] };
    this.ctx.forgetDialog = null;
  }

  /** The clock button: opens the list (and reads it) or closes it. */
  toggleHistory(): void {
    if (!this.ctx.sessions.configured()) return;
    if (this.ctx.history.open) { this.ctx.history = { ...this.ctx.history, open: false, notice: "" }; this.ctx.notify(); return; }
    this.ctx.history = { ...this.ctx.history, open: true, notice: "" };
    void this.loadHistory();
  }

  /** The search box: the server searches titles, page titles and message text. */
  searchHistory(q: string): void {
    if (q === this.ctx.history.q) return;
    this.ctx.history = { ...this.ctx.history, q };
    void this.loadHistory();
  }

  /** (Re)reads the list for the current q; also the 重试 button. */
  async loadHistory(): Promise<void> {
    if (!this.ctx.sessions.live()) return;
    const seq = ++this.listSeq;
    const who = this.ctx.sessions.whoKey();
    const gen = this.ctx.sessions.accountGen();
    this.ctx.history = { ...this.ctx.history, status: "loading", error: "", notice: "" };
    this.ctx.notify();
    try {
      const api = this.ctx.deps.api;
      const [items, pending] = await Promise.all([api.listSessions(this.ctx.history.q.trim()), api.forgetRequests ? api.forgetRequests() : []]);
      if (seq !== this.listSeq || !this.ctx.sessions.sameAccount(who, gen) || !this.ctx.sessions.live()) return;
      for (const x of items) this.titles.set(x.session_id, x);
      const deleting = pending.map((p) => {
        const seen = this.titles.get(p.session_id);
        return { ...p, title: seen?.title ?? "", at: seen?.last_activity_at ?? p.requested_at };
      });
      const gone = new Set(pending.map((p) => p.session_id));
      if (this.ctx.history.deleting.some((old) => !gone.has(old.session_id) && !items.some((item) => item.session_id === old.session_id))) {
        try { this.ctx.deps.memoryForgotten?.(); } catch (error) { console.warn("EvoWiki assistant: forget reconciliation failed", error); }
      }
      this.ctx.history = { ...this.ctx.history, status: "ready", items: items.filter((x) => !gone.has(x.session_id)), deleting, error: "" };
    } catch (e) {
      if (seq !== this.listSeq || !this.ctx.sessions.sameAccount(who, gen) || !this.ctx.sessions.live()) return;
      this.ctx.history = { ...this.ctx.history, status: "error", items: [], error: historyReason(classifyError(e, "restore")) };
    }
    this.ctx.notify();
  }

  /** A history row's ⋯ → 删除: the dialog opens (删除对话 waits for the read) with what the conversation left behind, nothing ticked. */
  async openForget(sessionId: string): Promise<void> {
    const api = this.ctx.deps.api;
    if (!this.ctx.sessions.live() || !api.forgetPreview) return;
    const who = this.ctx.sessions.whoKey();
    const gen = this.ctx.sessions.accountGen();
    const d: ForgetDialog = { sessionId, title: this.titles.get(sessionId)?.title ?? "", preview: null, busy: false,
      picks: { revokeRuleIds: [], revokeFactKeys: [], deleteSourceIds: [] } };
    this.ctx.forgetDialog = d; this.ctx.notify();
    try {
      const preview = await api.forgetPreview(sessionId);
      if (this.ctx.forgetDialog !== d || !this.ctx.sessions.sameAccount(who, gen) || !this.ctx.sessions.live()) return;
      this.ctx.forgetDialog = { ...d, preview };
    } catch (e) {
      if (this.ctx.forgetDialog !== d || !this.ctx.sessions.sameAccount(who, gen) || !this.ctx.sessions.live()) return;
      this.ctx.forgetDialog = null;                  // nothing to ask about: the dialog closes and says what to do
      ewNotice(forgetReason(e, FORGET_COPY.previewFailed));
    }
    this.ctx.notify();
  }

  /** A checkbox of the dialog: a rule / profile line to revoke too, or a material to delete too. */
  pickForget(kind: "rule" | "fact" | "source", id: string, on: boolean): void {
    const d = this.ctx.forgetDialog; if (!d || d.busy) return;
    const k = kind === "rule" ? "revokeRuleIds" : kind === "fact" ? "revokeFactKeys" : "deleteSourceIds";
    const rest = d.picks[k].filter((x) => x !== id);
    this.ctx.forgetDialog = { ...d, picks: { ...d.picks, [k]: on ? [...rest, id] : rest } };
    this.ctx.notify();
  }

  /** 取消 (or Esc / a click outside): nothing is sent. */
  /** 取消 / Esc: also while the delete is out (a hung server must not hold the dialog); its result still says itself in a notice. */
  closeForget(): void {
    if (!this.ctx.forgetDialog) return;
    this.ctx.forgetDialog = null; this.ctx.notify();
  }

  /**
   * 删除对话: one DELETE with the ticked ids. Done (200) → 「已删除」; recorded, not finished (202) → 「删除尚未完成，将自动继续」
   * and its row shows 删除中. Either way a conversation showing it here is emptied. A refusal (503, offline) keeps the dialog
   * open (nothing changed) and a notice says what to do.
   */
  async confirmForget(): Promise<void> {
    const d = this.ctx.forgetDialog, api = this.ctx.deps.api;
    if (!d || d.busy || d.preview === null || !api.deleteSession) return;
    const mine: ForgetDialog = { ...d, busy: true };
    this.ctx.forgetDialog = mine; this.ctx.notify();
    const who = this.ctx.sessions.whoKey();
    const gen = this.ctx.sessions.accountGen();
    try {
      const out = await api.deleteSession(d.sessionId, d.picks);
      if (this.ctx.forgetDialog === mine) this.ctx.forgetDialog = null;
      // another account (or generation) is shown now: its conversations are not the ones that held this session
      if (!this.ctx.sessions.sameAccount(who, gen) || !this.ctx.sessions.live()) { this.ctx.notify(); return; }
      this.ctx.sessions.markDeleted(d.sessionId);
      for (const c of [...this.ctx.convs.values(), ...this.ctx.background]) {
        if (!this.ctx.sessions.owns(c) || c.sessionId !== d.sessionId) continue;
        if (this.ctx.background.has(c)) { this.ctx.background.delete(c); continue; }
        // still answering: its turn ends on its own, out of sight; the key gets a fresh conversation he can type in now
        if (c.busy || c.ending) { this.ctx.sessions.detach(c); this.ctx.background.delete(c); }
        else this.ctx.sessions.clear(c);
        if (this.ctx.deps.store.get(c.key) === d.sessionId) await this.ctx.sessions.save(c.key, null);
      }
      // an answer of another open conversation that quoted the deleted one is gone from the server: read it again
      if (out.state === "committed") for (const c of this.ctx.convs.values()) if (this.ctx.sessions.owns(c) && c.sessionId !== null && !c.busy) void this.ctx.sessions.restoreConv(c);
      if (out.state === "committed") {
        try { this.ctx.deps.memoryForgotten?.(); } catch (error) { console.warn("EvoWiki assistant: forget reconciliation failed", error); }
      }
      ewNotice(out.state === "committed" ? FORGET_COPY.done : FORGET_COPY.notYet);
      void this.loadHistory();
    } catch (e) {
      if (!this.ctx.sessions.sameAccount(who, gen) || !this.ctx.sessions.live()) return;
      if (this.ctx.forgetDialog === mine) this.ctx.forgetDialog = { ...d, busy: false };
      ewNotice(forgetReason(e, FORGET_COPY.failed));
    }
    this.ctx.notify();
  }
}
