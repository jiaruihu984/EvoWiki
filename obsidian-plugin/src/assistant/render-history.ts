/** The assistant renderer's head, history list and 删除对话 dialog. */
import { labelNode } from "../i18n/index";
import { localizedAttribute, localizedText } from "../i18n/index";
import { btn, el } from "../ui/ew";
import { openMenuAt } from "../ui/floating";
import type { AssistantState, Conversation, HistoryState } from "./controller";
import { ASSISTANT_COPY as C, FORGET_COPY as F } from "./copy";
import { groupOf, HISTORY_GROUPS, HISTORY_LABEL, rowSub, titleOf } from "./history";
import { usedLine, usedTip, type ForgetDialog } from "./forget";
import { parseWhen } from "../ui/dates";
import { type ForgetMaterialOut, type SessionSummaryOut } from "./types";
import { qTip } from "../wiki/q-tip";
import { SEARCH_DEBOUNCE_MS, histIcon, newIcon, trashIcon, upIcon, visible } from "./render-shared";
import type { RenderContext } from "./render-context";

export class HeadView {
  /** The history list as last drawn (redrawn only when it changes, so an open ⋯ menu survives other updates). */
  private histKey = "";
  /** A history row's open ⋯ menu. */
  private rowMenu: { sid: string; more: HTMLElement; menu: HTMLElement; stop: () => void; off: (e: Event) => void } | null = null;
  /** 删除对话's dialog on document.body (only the panel on screen draws it), and what it was drawn from. */
  private forgetEl: HTMLElement | null = null;
  private forgetKey = "";
  private forgetYes: HTMLButtonElement | null = null;
  private forgetEsc: ((e: KeyboardEvent) => void) | null = null;
  private threadTop = 0;
  readonly head = el("div", "ahead");
  private readonly titleEl = el("div", "atitle");
  private readonly histBtn: HTMLButtonElement;
  private readonly hist = el("div", "hist");
  private readonly search: HTMLInputElement;
  private readonly hlist = el("div", "hlist");
  private seenQ = "";
  private wasOpen = false;

  private searchTimer: number | null = null;

  /** The head (title, 历史对话, 新对话) and the history list with its search box (`inputId`: the composer's textarea id). */
  constructor(private readonly ctx: RenderContext, inputId: string) {
    const hb = el("button", "iconbtn");
    hb.type = "button"; localizedAttribute(hb, "aria-label", () => (C.historyTitle));
    hb.setAttribute("aria-pressed", "false");
    hb.append(histIcon());
    hb.onclick = () => this.ctx.actions.toggleHistory();
    this.histBtn = hb;
    const nb = el("button", "iconbtn");
    nb.type = "button"; localizedAttribute(nb, "aria-label", () => (C.newSession));
    nb.append(newIcon());
    nb.onclick = () => this.ctx.actions.newSession();
    this.head.append(this.titleEl, hb, nb);
    const sq = el("input");
    sq.type = "text"; sq.id = `${inputId}-hist-q`; localizedAttribute(sq, "placeholder", () => (C.searchHistory));
    sq.oninput = () => {
      if (this.searchTimer !== null) window.clearTimeout(this.searchTimer);
      this.searchTimer = window.setTimeout(() => { this.searchTimer = null; this.ctx.actions.searchHistory(sq.value); }, SEARCH_DEBOUNCE_MS);
    };
    this.search = sq;
    this.hist.append(sq, this.hlist);
  }

  /** The language changed: the history list is drawn again. */
  languageChanged(): void { this.histKey = ""; }

  /** The ⋯ menu and the delete dialog (outside the root) go, with the dialog's Esc handler. */
  dispose(): void {
    this.closeRowMenu(false);
    this.forgetKey = "";
    this.forgetEl?.remove(); this.forgetEl = null; this.forgetYes = null;
    if (this.forgetEsc) { this.ctx.root.ownerDocument.removeEventListener("keydown", this.forgetEsc, true); this.forgetEsc = null; }
  }

  /** Header (title, clock toggle) and which body shows: the conversation or the history list. */
  renderHead(s: AssistantState, c: Conversation | null): void {
    const h = s.history;
    const open = h.open && s.configured;
    const first = c?.turns[0];
    localizedText(this.titleEl, () => (open ? C.historyTitle : (first ? titleOf(first.question) : "") || C.newTitle));
    this.histBtn.setAttribute("aria-pressed", String(open));
    this.histBtn.disabled = !s.configured;
    const body: HTMLElement[] = open ? [this.hist] : [this.ctx.thread, this.ctx.composer];
    const cur = [...this.ctx.root.children].slice(1);
    if (cur.length !== body.length || cur.some((e, i) => e !== body[i])) {
      // a detached thread loses its scroll position: closing the history list puts it back where he left it
      if (open) this.threadTop = this.ctx.thread.scrollTop;
      this.ctx.root.replaceChildren(this.head, ...body);
      for (const e of body) { e.classList.remove("ew-fade"); void e.offsetWidth; e.classList.add("ew-fade"); }
      if (!open) { if (this.ctx.stick) this.ctx.thread.scrollTop = this.ctx.thread.scrollHeight; else this.ctx.thread.scrollTop = this.threadTop; }
    }
    if (open) this.renderHistory(s, h);
    if (open && !this.wasOpen && visible(this.search)) this.search.focus();
    this.wasOpen = open;
  }

  /** app.js historyView: rows grouped 今天 / 昨天 / 更早, or one empty / loading / error line (never an empty list on failure). */
  private renderHistory(s: AssistantState, h: HistoryState): void {
    // The box only follows the controller when the query changed from outside (a resume clears it), never while typing.
    if (h.q !== this.seenQ) { this.seenQ = h.q; if (this.search.value !== h.q) this.search.value = h.q; }
    const now = this.ctx.hooks.now?.() ?? new Date();
    const cur = s.conv?.sessionId ?? null;
    // 「删除中」 rows only on the whole list (the server's search does not know them)
    const deleting = h.q.trim() ? [] : h.deleting;
    const key = JSON.stringify([h.q, h.notice, h.status, h.error, h.items, deleting, cur, now.toDateString()]);
    if (key === this.histKey) return;
    this.histKey = key;
    this.closeRowMenu(false);
    const out: HTMLElement[] = [];
    if (h.notice) out.push(el("div", "hempty", h.notice));
    // a reload keeps the rows it has (a search keystroke must not blank the list); the loading line only stands in for none
    if (h.status === "loading" && h.items.length === 0 && deleting.length === 0) out.push(el("div", "hempty", () => (C.historyLoading)));
    else if (h.status === "error") {
      const e = el("div", "hempty", () => (C.historyFailed));
      e.append(btn(() => (C.retry), "link", () => this.ctx.actions.reloadHistory()));
      out.push(e);
    } else if (h.items.length === 0 && deleting.length === 0) out.push(el("div", "hempty", () => (h.q.trim() ? C.historyNoHits : C.historyEmpty)));
    else {
      type Entry = { at: string; row?: SessionSummaryOut; del?: HistoryState["deleting"][number] };
      const time = (x: Entry): number => parseWhen(x.at)?.getTime() ?? 0;
      const entries: Entry[] = [...h.items.map((r) => ({ at: r.last_activity_at, row: r })), ...deleting.map((d) => ({ at: d.at, del: d }))]
        .sort((a, b) => time(b) - time(a));
      for (const g of HISTORY_GROUPS) {
        const rows = entries.filter((x) => groupOf(x.at, now) === g);
        if (rows.length === 0) continue;
        out.push(el("div", "hgroup", () => HISTORY_LABEL[g]));
        for (const x of rows) out.push(x.row ? this.historyRow(x.row, x.row.session_id === cur, now) : this.deletingRow(x.del!));
      }
    }
    this.hlist.replaceChildren(...out);
  }

  /** asst.js historyView's row: `div.hitem` > the row button and its ⋯ (删除). */
  private historyRow(r: SessionSummaryOut, on: boolean, now: Date): HTMLElement {
    const it = el("div", "hitem");
    const b = el("button", `hrow${on ? " on" : ""}`);
    b.type = "button";
    b.append(el("span", "ht", () => (r.title || C.newTitle)), el("span", "hs", rowSub(r, now)));
    b.onclick = () => this.ctx.actions.resume(r.session_id);
    it.append(b);
    if (!this.ctx.actions.openForget) return it;
    const more = el("button", "more", "⋯");
    more.type = "button";
    localizedAttribute(more, "aria-label", () => (F.more)); more.setAttribute("aria-haspopup", "menu"); more.setAttribute("aria-expanded", "false");
    more.onclick = (e) => { e.stopPropagation(); this.toggleRowMenu(r.session_id, more); };
    it.append(more);
    return it;
  }

  /** A conversation being deleted: greyed, 「删除中」 (or 「未能完成删除，将自动重试」 after a failed try), never opened. */
  private deletingRow(d: HistoryState["deleting"][number]): HTMLElement {
    const it = el("div", "hitem");
    const b = el("button", "hrow del");
    b.type = "button"; b.disabled = true;
    const st = el("span", "hs");
    if (d.state === "failed") st.append(labelNode(() => (F.retrying)));
    else { const w = el("span", "ws"); w.append(el("i"), labelNode(() => (F.deleting))); st.append(w); }
    b.append(el("span", "ht", () => (d.title || F.untitled)), st);
    it.append(b);
    return it;
  }

  /** asst.js convMenu: one item, 删除, under the ⋯ (ui/floating.ts openMenuAt; Esc / Tab back on the ⋯, a click elsewhere closes). */
  private toggleRowMenu(sid: string, more: HTMLElement): void {
    const was = this.rowMenu?.sid === sid;
    this.closeRowMenu(false);
    if (was) return;
    more.setAttribute("aria-expanded", "true");
    const menu = el("div", "menu");
    menu.setAttribute("role", "menu");
    menu.onclick = (e) => e.stopPropagation();
    const item = el("button", "", () => (F.menu));
    item.type = "button"; item.setAttribute("role", "menuitem");
    item.onclick = () => { this.closeRowMenu(false); this.ctx.actions.openForget?.(sid); };
    menu.append(item);
    more.parentElement?.append(menu);
    const stop = openMenuAt(more, menu, (refocus) => this.closeRowMenu(refocus), true, { placement: "bottom-start", gap: 4, overhang: (w) => w - 190 });
    const off = (): void => this.closeRowMenu(false);
    this.rowMenu = { sid, more, menu, stop, off };
    more.ownerDocument.addEventListener("click", off);
  }

  private closeRowMenu(refocus: boolean): void {
    const m = this.rowMenu;
    if (!m) return;
    this.rowMenu = null;
    m.stop(); m.menu.remove();
    m.more.setAttribute("aria-expanded", "false");
    m.more.ownerDocument.removeEventListener("click", m.off);
    if (refocus) m.more.focus();
  }

  /**
   * asst.js forgetDialog (the user's mockup of) on document.body: the trash title, the conversation's title, what
   * stays; 「同时删除已保存的学习偏好与背景」 (rules as 学习偏好, profile lines as 学习背景) and 「同时删除这段对话使用过的资料」
   * (a material used elsewhere says where, the names behind ?), each folding, nothing ticked; 取消 and the red 删除对话
   * (waits for the read and for its own answer). Esc and a click outside are 取消. Only the panel on screen draws it.
   */
  renderForget(s: AssistantState): void {
    const d = s.forget ?? null;
    const show = d !== null && visible(this.ctx.root);
    const key = show ? JSON.stringify([d.sessionId, d.title, d.preview]) : "";
    if (key !== this.forgetKey) {
      this.forgetKey = key;
      this.forgetEl?.remove(); this.forgetEl = null; this.forgetYes = null;
      if (this.forgetEsc) { this.ctx.root.ownerDocument.removeEventListener("keydown", this.forgetEsc, true); this.forgetEsc = null; }
      if (show) this.buildForget(d, s.history.items);
    }
    if (show && this.forgetEl) {
      this.forgetYes!.disabled = d.preview === null || d.busy;
      this.forgetEl.querySelectorAll<HTMLInputElement>("input[type=checkbox]").forEach((x) => { x.disabled = d.busy; });
    }
  }

  private buildForget(d: ForgetDialog, listed: readonly SessionSummaryOut[]): void {
    const doc = this.ctx.root.ownerDocument;
    const close = (): void => this.ctx.actions.closeForget?.();
    const layer = el("div", "layer");
    layer.className = "ew ew-layer";
    const scrim = el("div", "scrim");
    scrim.onclick = (e) => { if (e.target === scrim) close(); };
    const m = el("div", "modal fg");
    m.setAttribute("role", "dialog"); m.setAttribute("aria-modal", "true"); localizedAttribute(m, "aria-label", () => (F.title));
    const head = el("div", "fg-head"), ic = el("span", "fg-ic");
    ic.append(trashIcon());
    head.append(ic, el("h2", "", () => (F.title)));
    const desc = el("div", "fg-desc");
    desc.append(labelNode(() => (F.desc)), el("br"), labelNode(() => (F.keep)), el("b", "", () => (F.keepBold)));
    m.append(head, el("div", "fg-title", () => (d.title || F.untitled)), desc);
    const p = d.preview;
    const row = (text: string, kind: string | HTMLElement, pick: "rule" | "fact" | "source", id: string, on: boolean): HTMLElement => {
      const l = el("label", "fg-item"), cb = el("input");
      cb.type = "checkbox"; cb.checked = on;
      cb.onchange = () => this.ctx.actions.pickForget?.(pick, id, cb.checked);
      const t = el("div");
      t.append(el("div", "fg-it", text), typeof kind === "string" ? el("div", "fg-ik", kind) : kind);
      l.append(cb, t);
      return l;
    };
    const section = (title: string, rows: HTMLElement[]): void => {
      const sh = el("button", "fg-sh");
      sh.type = "button"; sh.setAttribute("aria-expanded", "true");
      const t = el("div");
      t.append(el("div", "fg-st", title), el("div", "fg-ss", () => (F.sectionSub)));
      const ch = el("span", "fg-ch");
      ch.append(upIcon());
      sh.append(t, ch);
      const box = el("div", "fg-box");
      box.append(...rows);
      sh.onclick = () => { const open = sh.getAttribute("aria-expanded") !== "true"; sh.setAttribute("aria-expanded", String(open)); box.hidden = !open; };
      const sec = el("div", "fg-sec");
      sec.append(sh, box);
      m.append(el("hr", "fg-hr"), sec);
    };
    if (p && (p.rules.length > 0 || p.facts.length > 0)) {
      section(F.prefs, [
        ...p.rules.map((r) => row(r.text, F.rule, "rule", r.item_id, d.picks.revokeRuleIds.includes(r.item_id))),
        ...p.facts.map((f) => row(f.text, F.fact, "fact", f.key, d.picks.revokeFactKeys.includes(f.key))),
      ]);
    }
    if (p && p.materials.length > 0) {
      const title = (id: string): string | null => listed.find((x) => x.session_id === id)?.title || null;
      section(F.materials, p.materials.map((x: ForgetMaterialOut) => {
        const on = d.picks.deleteSourceIds.includes(x.source_id);
        if (!x.in_use_elsewhere) return row(x.title, F.material, "source", x.source_id, on);
        const k = el("div", "fg-ik fg-used");
        k.append(labelNode(() => (F.usedElsewhere(usedLine(x.used_by)))), qTip(usedTip(x, title), () => (F.usedTipLabel)));
        return row(x.title, k, "source", x.source_id, on);
      }));
    }
    const ops = el("div", "fg-ops");
    const yes = btn(() => (F.confirm), "fg-yes", () => this.ctx.actions.confirmForget?.());
    ops.append(btn(() => (F.cancel), "fg-no", close), yes);
    m.append(ops);
    scrim.append(m);
    layer.append(scrim);
    doc.body.append(layer);
    this.forgetEl = layer; this.forgetYes = yes;
    this.forgetEsc = (e: KeyboardEvent) => { if (e.key === "Escape" && !e.defaultPrevented && !layer.querySelector(".ew-qtip.ew-open")) { e.stopPropagation(); close(); } };
    doc.addEventListener("keydown", this.forgetEsc, true);
  }
}
