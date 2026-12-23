/** The assistant renderer's cards in a turn: sent attachments, drafts, action cards, their changes and errors. */
import { localizedAttribute } from "../i18n/index";
import { btn, el } from "../ui/ew";
import { withSettingsLink } from "../ui/settings-link";
import { expiresInDays, learning, type DraftAttachment, type TurnAttachment } from "./attachments";
import { LEDGER_STALE } from "./card-state";
import { REVISE_COPY } from "../wiki/revise/copy";
import { ACTION_COPY, ASSISTANT_COPY as C, attFacts, decidedFailedText, draftStatus, errorText, proposalErrorText, turnStatus } from "./copy";
import { cardOpen, type ProposalCard, type TurnError } from "./turn";
import { changeView } from "./proposal-diff";
import { type ProposalChange } from "./types";
import { attThumb, attText, progressBar } from "./render-shared";
import type { RenderContext } from "./render-context";

export class CardView {
  readonly atts = el("div", "atts");
  private attsKey: string | null = null;
  /** The proposal cards whose 看改动 is open. */
  private readonly openDiffs = new Set<string>();

  constructor(private readonly ctx: RenderContext) {
    this.atts.hidden = true;
  }

  /** A redrawn turn keeps what was typed in a draft's 加一页 box (and its focus). */
  keepAddBoxes(old: HTMLElement[], fresh: HTMLElement[]): void {
    const rules = (els: HTMLElement[]): Map<string, HTMLTextAreaElement> => new Map(els.flatMap((e) => [...e.querySelectorAll<HTMLTextAreaElement>(".ew-rule-draft")])
      .map((input) => [input.closest<HTMLElement>("[data-action]")?.dataset.action ?? "", input]));
    const previous = rules(old);
    for (const [id, now] of rules(fresh)) {
      const before = previous.get(id);
      if (!before || now.disabled) continue;
      before.disabled = now.disabled;
      if (before.ownerDocument.activeElement === before) this.ctx.focusReq = { actionId: id, k: "rule", start: before.selectionStart, end: before.selectionEnd };
      if (before.value !== now.value) before.value = now.value;
      before.oninput = now.oninput;
      now.replaceWith(before);
    }
    const box = (els: HTMLElement[]): Map<string, HTMLInputElement> => new Map(els.flatMap((e) => [...e.querySelectorAll<HTMLElement>(".ew-propcard[data-action]")])
      .flatMap((c) => { const i = c.querySelector<HTMLInputElement>(".ew-aadd input"); return i ? [[c.dataset.action ?? "", i] as const] : []; }));
    const was = box(old);
    for (const [id, now] of box(fresh)) {
      const before = was.get(id);
      if (!before || before.value === "" || id === this.ctx.added) continue;
      now.value = before.value;
      if (before.ownerDocument.activeElement === before && this.ctx.focusReq === null) this.ctx.focusReq = { actionId: id, k: "add" };
    }
  }

  /** Gives the focus back to the control a draft edit was made with (the redraw replaced it). */
  applyFocus(): void {
    const req = this.ctx.focusReq;
    if (req === null) return;
    this.ctx.focusReq = null;
    const card = [...this.ctx.thread.querySelectorAll<HTMLElement>(".ew-propcard[data-action]")].find((x) => x.dataset.action === req.actionId);
    const target = req.k === "add" ? card?.querySelector<HTMLElement>(".ew-aadd input")
      : req.k === "rule" ? card?.querySelector<HTMLTextAreaElement>(".ew-rule-draft")
      : card?.querySelector<HTMLElement>(`.ew-alist.ew-drag li[data-k="${req.k}"]`);
    target?.focus();
    if (req.k === "rule" && target?.instanceOf(HTMLTextAreaElement)) target.setSelectionRange(req.start ?? 0, req.end ?? 0);
  }

  /**
   * A card on a sent message (asst.js msgAtt): thumbnail and state, then 正在解析 + bar while an import the chat started runs
   * and 「N 天后清理」 while nothing keeps it. No buttons: what to do with the file comes from the chat.
   */
  sentCard(a: TurnAttachment): HTMLElement {
    const [line, tone] = turnStatus(a);
    const c = el("div", `att m${a.deleted ? " gone" : tone === "err" ? " bad" : tone === "warn" ? " warn" : ""}`);
    const top = el("div", "atop");
    top.append(attThumb(a.kind, a.thumb, !a.deleted && a.kind === "image"), attText(a.title, line, tone, a.deleted ? "" : attFacts(a)));
    c.append(top);
    if (a.deleted || a.status === "failed" || a.status === "reading" || a.status === "uploading") return c;
    if (a.progress !== null) {
      const j = el("div", "ajoin");
      j.append(el("span", null, () => (C.attReading)), progressBar(a.progress));
      c.append(j);
    }
    const days = learning(a.uses) ? null : expiresInDays(a.expiresAt, Date.now());
    if (days !== null) c.append(el("div", "aexp", () => (C.attExpires(days))));
    if (a.error !== "") c.append(el("div", "aerr", a.error));
    return c;
  }

  /** The draft cards above the textarea (asst.js attCard): rebuilt only when what they show changes. */
  renderAttachments(list: DraftAttachment[]): void {
    const key = JSON.stringify(list.map((d) => [d.localId, d.name, d.status, d.progress ?? null, d.error ?? "", d.pages, d.unreadable ?? null, d.thumb ?? ""]));
    if (key === this.attsKey) return;
    this.attsKey = key;
    this.atts.hidden = list.length === 0;
    this.atts.replaceChildren(...list.map((d) => this.draftCard(d)));
  }

  private draftCard(d: DraftAttachment): HTMLElement {
    const [line, tone] = draftStatus(d);
    const working = d.status === "uploading" || d.status === "reading";
    const c = el("div", `att${tone === "err" ? " bad" : tone === "warn" ? " warn" : ""}`);
    c.append(attThumb(d.kind, d.thumb, false));
    const b = attText(d.name, line, tone, working || d.status === "failed" ? "" : attFacts(d));
    if (working) b.append(progressBar(d.progress ?? { done: 0, total: 0 }));
    c.append(b);
    const x = el("button", "x", "×");
    x.type = "button"; localizedAttribute(x, "aria-label", () => (C.attachRemoveNamed(d.name)));
    x.onclick = () => this.ctx.actions.removeAttachment(d.localId);
    c.append(x);
    return c;
  }

  /** app.js `.propcard` (内容建议): the section label, the title = what is added, then the verbs while undecided, else the result. */
  buildCard(turnId: string, card: ProposalCard, turnEnded: boolean): HTMLElement[] {
    const kind = card.draft.kind;
    const label = el("div", "asec", () => (C.proposalSection));
    const pc = el("div", "propcard");
    pc.append(el("b", null, () => (C.proposalAsk(kind, card.draft.heading))));
    if (card.change) pc.append(this.changeEl(turnId, card.proposalId, card.change, card.draft.heading));
    if (card.status === "accepted" || card.status === "rejected" || card.status === "already_decided" || card.status === "undone") {
      const status = card.status;
      const res = el("div", "res propres", () => (C.decided(kind)[status]));
      if (card.status === "accepted" && card.canUndo) {
        const u = btn(() => (ACTION_COPY.undo), "link", () => this.ctx.actions.undoProposal(turnId, card.proposalId));
        u.disabled = card.undoing;
        u.dataset.op = "undo";
        res.append(u);
      }
      pc.append(res);
      if (card.note !== "") pc.append(el("div", "muted", card.note));
      return [label, pc];
    }
    // The ledger decides once: a failed apply is final (a second click would only answer already_decided).
    if (card.status === "failed") {
      if (card.detail === LEDGER_STALE) {
        // the page moved where it goes (the section it rewrites was edited since): nothing was written, and a quiet 重试
        // asks for it again in the chat, for the page as it is now
        pc.append(el("div", "res", () => (C.proposalStale(kind))));
        const row = el("div", "row");
        const again = btn(() => (REVISE_COPY.redraft), "link", () => { this.ctx.actions.sendEdit(C.proposalAgain(kind, card.draft.heading, card.draft.why)); });
        again.classList.add("ew-retry");
        again.dataset.op = "redraft";
        row.append(again);
        pc.append(row);
      } else pc.append(el("div", "muted", decidedFailedText(card.detail)));
      return [label, pc];
    }
    const open = cardOpen(card) && turnEnded;
    const row = el("div", "row");
    const acc = btn(() => (C.accept(kind)), "primary", () => this.ctx.actions.decide(turnId, card.proposalId, "accept"));
    const rej = btn(() => (C.reject(kind)), null, () => this.ctx.actions.decide(turnId, card.proposalId, "reject"));
    acc.disabled = !open; rej.disabled = !open;
    row.append(acc, rej);
    pc.append(row);
    const status = card.status === "sending" ? C.sending
      : card.status === "error" ? (card.error ? proposalErrorText(card.error) : "") : card.note;
    if (status) pc.append(el("div", "muted", status));
    return [label, pc];
  }

  /** 看改动: closed unless he opened it (`openDiffs`: a card is drawn again on every change of its turn), its size on the line. */
  private changeEl(turnId: string, proposalId: string, change: ProposalChange, heading: string): HTMLElement {
    const view = changeView(change);
    const d = el("details", "propdiff");
    d.open = this.openDiffs.has(proposalId);
    d.ontoggle = () => {
      if (d.open) {
        const opened = !this.openDiffs.has(proposalId);
        this.openDiffs.add(proposalId);
        if (opened) this.ctx.actions.showProposal?.(turnId, proposalId);
      } else this.openDiffs.delete(proposalId);
    };
    const s = el("summary", null, () => (C.proposalDiff));
    const size = C.proposalDiffSize(view.removed, view.added);
    if (size !== "") s.append(el("span", "faint", size));
    const body = el("div", "diff");
    localizedAttribute(body, "aria-label", () => (ACTION_COPY.diffLabel));
    const line = (kind: string, mark: string, content: HTMLElement): void => {
      const l = el("div", "dl " + kind);
      l.append(el("span", "mk", mark), content);
      body.append(l);
    };
    if (change.old_heading != null && change.old_heading !== heading) {
      line("del", "−", el("span", null, () => (C.proposalHeading(change.old_heading!))));
      line("add", "+", el("span", null, () => (C.proposalHeading(heading))));
    }
    for (const ln of view.lines) {
      if (ln.kind !== "mod") { line(ln.kind, ln.kind === "add" ? "+" : ln.kind === "del" ? "−" : "…", el("span", null, ln.text)); continue; }
      const t = el("span", "trk");
      for (const [k, text] of ln.ops) t.append(k === "=" ? text : el(k === "-" ? "del" : "ins", null, text));
      line("mod", "~", t);
    }
    d.append(s, body);
    return d;
  }

  /** A turn's error line; 「切换模型」 in it opens the picker (asst.js errLine), when there is one. */
  errorLine(error: TurnError): HTMLElement {
    const line = el("div", "muted");
    const text = errorText(error);
    const code = error.kind === "event" ? error.code : "";
    const modelAction = error.kind === "not_enabled" || ["reasoning_unsupported", "llm_unavailable", "llm_busy", "llm_timeout", "tool_limit", "needs_vision"].includes(code);
    if (!modelAction || !this.ctx.actions.toggleModels) {
      line.append(...withSettingsLink(text, this.ctx.actions.openSettings, code === "budget_exceeded"));
      return line;
    }
    const link = el("button", "elink", () => code === "reasoning_unsupported" ? C.switchModelAndRetry : C.switchModel);
    link.type = "button";
    link.onclick = (e) => { e.stopPropagation(); this.ctx.actions.toggleModels?.(true); };
    link.dataset.action = "switch-model";
    line.append(el("span", "", text), " · ", link);
    const openVision = this.ctx.actions.openVisionModel ?? this.ctx.actions.openSettings;
    if (code === "needs_vision" && openVision) {
      const settingsLink = el("button", "elink", () => C.openModelSettings);
      settingsLink.type = "button";
      settingsLink.onclick = (e) => { e.stopPropagation(); openVision(); };
      settingsLink.dataset.action = "open-model-settings";
      line.append(" · ", settingsLink);
    }
    return line;
  }
}
