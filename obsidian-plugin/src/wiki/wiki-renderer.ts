import { uiLanguage } from "../i18n/index";
import { labelNode } from "../i18n/index";
import { localizedAttribute } from "../i18n/index";
/**
 * The EvoWiki sidebar (shell.html `aside.side`, app.js `sideTab`), inside a `.ew` wrapper:
 * `aside.ew-side` > `.ew-side-head` (`.ew-brand` star + EvoWiki, `.ew-seg` role=tablist: 今天 / 助手 / 参数 with
 * aria-selected and the red count `.ew-cnt`; offline, then the one 未连接到服务器 · 重试 line), then the tab slot (`div` min-height:0) holding the shown tab: 今天's
 * `.ew-side-body`, 参数's `.ew-side-body.ew-set.ew-side-set`, or the assistant panel's root. The header is built once
 * (only its attributes change); the 助手 panel is mounted once and only shown or hidden, so its input, caret and
 * streaming transcript are untouched by wiki updates. Today's form and miniature stay mounted; only changed sections
 * redraw. Engine rebuilds keep the focused field (and its caret), open <details> and the body's scroll position.
 */
import { btn, el } from "../ui/ew";
import type { AccountState } from "../account";
import { WIKI_COPY } from "./copy";
import type { CloudSlot, RenderCtx, WikiActions } from "./actions";
import type { Counts } from "./dots";
import { renderEngine } from "./render-engine";
import { offlineBanner } from "./render-common";
import { renderToday } from "./render-today";
import { renderLearn } from "./render-learn";
import { renderNext } from "./render-next";
import { progressOf, updateSourceCard } from "./sources/render-sources";
import { type Tab, TABS, type WikiState } from "./state";
import { TODAY_COPY } from "./today-copy";
import { setupText } from "../setup-copy";

const TAB_LABEL: Record<Tab, string> = { get today() { return TODAY_COPY.tabToday; }, get assistant() { return TODAY_COPY.tabAssistant; }, get engine() { return TODAY_COPY.tabEngine; } };
const SVG = "http://www.w3.org/2000/svg";
/** shell.html line 261: the brand star. */
const STAR = "M12 3l2.6 5.6 6 .7-4.5 4.1 1.2 6L12 16.5 6.7 19.4l1.2-6L3.4 9.3l6-.7z";

function brandMark(): SVGSVGElement {
  const svg = activeDocument.createElementNS(SVG, "svg");
  svg.setAttribute("viewBox", "0 0 24 24");
  const path = activeDocument.createElementNS(SVG, "path");
  path.setAttribute("d", STAR);
  svg.append(path);
  return svg;
}
/** Attributes that identify a control across rebuilds (with its tag). */
const KEY_ATTRS = ["aria-label", "data-action", "data-tab", "data-id", "data-sid", "data-cell", "data-concept", "data-value", "data-q",
  "data-choice", "data-followup"];

interface Focus { key: string; start: number | null; end: number | null }

const focusKey = (e: Element): string => [e.tagName, ...KEY_ATTRS.map((k) => e.getAttribute(k) ?? "")].join("|");
/** A <details>' own data-details-key when it has one (its summary text may change), else its class and summary text. */
const detailsKey = (d: HTMLDetailsElement): string => (d.dataset.detailsKey !== undefined ? `key|${d.dataset.detailsKey}`
  : [d.className, d.querySelector("summary")?.textContent ?? ""].join("|"));

export class WikiRenderer {
  /** The `.ew` wrapper (the view's whole content). */
  readonly root: HTMLDivElement = el("div");
  private readonly side: HTMLElement = el("aside", "side");
  private readonly tabs = new Map<Tab, HTMLButtonElement>();
  private shownTab: Tab | null = null;
  /** shell.html `<div id="side" style="min-height:0">`: the shown tab's body. */
  private readonly slot: HTMLDivElement = el("div");
  private body: HTMLElement | null = null;
  private bodyTab: Tab | null = null;
  private todayKeys = { next: "", learn: "", demo: false };
  /** What the 参数 body shown was drawn from (null: another tab). */
  private engineKey: string | null = null;
  /**
   * The one offline line of the whole sidebar (今天 / 助手 / 参数): 未连接到服务器 + 重试, last in the header, hidden
   * while connected. The tab bodies say nothing about being offline (their failed reads stay empty).
   */
  private readonly offline: HTMLDivElement = el("div");
  private connectionStatus = "";
  /** Open / closed state of every <details> seen so far, by key (kept across tab switches). */
  private readonly details = new Map<string, boolean>();
  /** Ties each tab to its panel (aria-controls / aria-labelledby); one per renderer, as popout windows hold several. */
  private static count = 0;
  private readonly uid = ++WikiRenderer.count;
  private tabId(t: Tab): string { return `ew-tab-${this.uid}-${t}`; }
  private panelId(t: Tab): string { return `ew-tabpanel-${this.uid}-${t}`; }

  /**
   * `assistant`: the assistant panel's root, shown as the 助手 tab (null: the tab is empty). `cloud`: the small
   * knowledge cloud of 今天, persistent nodes moved across redraws (null: 今天 shows the block without it).
   */
  constructor(private readonly actions: WikiActions, private readonly ctx: () => RenderCtx,
              private readonly assistant: HTMLElement | null = null, private readonly cloud: CloudSlot | null = null) {
    this.root.className = "ew";
    const head = el("div", "side-head");
    const brand = el("div", "brand");
    brand.append(brandMark(), labelNode(() => (TODAY_COPY.brand)));
    const seg = el("div", "seg");
    seg.setAttribute("role", "tablist");
    for (const t of TABS) {
      const b = el("button", null, () => (TAB_LABEL[t]));
      b.type = "button";
      b.setAttribute("role", "tab");
      b.setAttribute("aria-selected", "false");
      b.dataset.tab = t;
      b.id = this.tabId(t);
      b.onclick = () => this.actions.setTab(t);
      this.tabs.set(t, b);
      seg.append(b);
    }
    // roving tabindex: Left / Right (wrapping), Home and End move to a tab and show it
    seg.addEventListener("keydown", (e) => {
      const at = TABS.findIndex((t) => this.tabs.get(t) === e.target);
      if (at < 0 || e.altKey || e.ctrlKey || e.metaKey || e.shiftKey) return;
      const to = e.key === "ArrowRight" ? (at + 1) % TABS.length : e.key === "ArrowLeft" ? (at + TABS.length - 1) % TABS.length
        : e.key === "Home" ? 0 : e.key === "End" ? TABS.length - 1 : -1;
      if (to < 0) return;
      e.preventDefault();
      const next = TABS[to]!;
      this.tabs.get(next)?.focus();
      this.actions.setTab(next);
    });
    head.append(brand, seg, this.offline);
    this.offline.hidden = true;
    // A grid item defaults to min-width:auto: one long unbreakable line (a prompt's text in 参数) would widen the whole
    // sidebar past the pane and clip every row's control. min-width 0 keeps the body at the pane's width (min-height 0 likewise).
    this.slot.classList.add("ew-u-min0");
    if (assistant) { assistant.classList.add("ew-u-hide"); this.slot.append(assistant); }
    this.side.append(head, this.slot);
    // a tab he switches to fades in once (a redraw of the same tab does not)
    this.slot.addEventListener("animationend", (e) => { (e.target as Element).classList.remove("ew-fade"); });   // an animation's target is an element
    this.root.append(this.side);
  }

  update(s: WikiState, counts: Counts = { today: 0, engine: 0, log: 0 }, account: AccountState | null = null): void {
    const tab = s.tab;
    for (const [t, b] of this.tabs) {
      b.setAttribute("aria-selected", String(t === tab));
      b.tabIndex = t === tab ? 0 : -1;
      // only the shown tab has a panel in the document
      if (t === tab) b.setAttribute("aria-controls", this.panelId(t)); else b.removeAttribute("aria-controls");
      // app.js `updateDots`: the label, then the red count when there is one; the aria-label names it.
      const k = t === "today" ? counts.today : t === "engine" ? counts.engine : 0;
      b.replaceChildren(TAB_LABEL[t]);
      if (k > 0) b.append(el("span", "cnt", String(k)));
      localizedAttribute(b, "aria-label", () => (k > 0 ? TODAY_COPY.tabCountLabel(TAB_LABEL[t], k) : TAB_LABEL[t]));
    }
    const off = s.conn === "offline";
    const pending = account?.kind === "ready" && account.setupPending === true;
    const message = account?.kind === "error" ? account.message : account?.kind === "loading" ? WIKI_COPY.loading : pending ? setupText("cancel") : null;
    const status = message === null ? (off ? "offline" : "") : `${account?.kind}:${pending}:${message}`;
    if (status !== this.connectionStatus) {
      this.connectionStatus = status;
      let line = offlineBanner(off, () => this.actions.retryConnection(), this.ctx().installUrl);
      if (message !== null) {
        line = el("div", "muted");
        line.dataset.role = "account-status";
        line.setAttribute("role", account?.kind === "error" ? "alert" : "status");
        line.append(el("span", "", message));
        if (account?.kind === "error") {
          const retry = btn(() => (WIKI_COPY.retry), "link", () => this.actions.retryConnection());
          retry.dataset.action = "retry-connection";
          line.append(" ", retry);
        } else if (pending) {
          // retryConnection reopens the unfinished first-run setup (main.ts reconnect).
          const resume = btn(() => setupText("continue"), "link", () => this.actions.retryConnection());
          resume.dataset.action = "continue-setup";
          line.append(" ", resume);
        }
      }
      this.offline.replaceChildren(...(line ? [line] : []));
      this.offline.hidden = line === null;
    }
    this.slot.hidden = account?.kind === "error" || account?.kind === "loading";
    this.slot.inert = this.slot.hidden;
    const ctx: RenderCtx = this.cloud ? { ...this.ctx(), cloud: this.cloud } : this.ctx();
    const keys = {
      next: JSON.stringify([uiLanguage(), s.demo, s.configured, s.conn, s.busy, s.review, s.bot, s.catalog, s.progress, s.path, s.followups]),
      learn: JSON.stringify([uiLanguage(), s.configured, s.conn, s.k, s.recommendations]),
      demo: s.demo,
    };
    // Controller notifications include unrelated page/engine polling. Keep Today's
    // mounted form, miniature and goal rows; redraw only a section whose data changed.
    if (tab === "today" && this.bodyTab === "today" && this.body !== null && this.todayKeys.demo === s.demo) {
      const focus = this.captureFocus();
      if (keys.next !== this.todayKeys.next) this.body.querySelector('[data-section="next"]')?.replaceWith(renderNext(s, this.actions, ctx));
      if (keys.learn !== this.todayKeys.learn) this.body.querySelector('[data-section="learn"]')?.replaceWith(renderLearn(s, this.actions));
      else {
        const input = this.body.querySelector<HTMLInputElement>('[data-action="learn-topic"]')!;
        if (input.value !== s.learnTopic) input.value = s.learnTopic;
      }
      this.todayKeys = keys;
      this.cloud?.sync();
      if (focus && !this.body.contains(activeDocument.activeElement)) this.restoreFocus(focus);
      return;
    }
    // 参数 is drawn from the state, the day (活动记录's 今天 / 昨天), the language and the new-tools count only (its actions
    // return nothing): a notification that changed none of them keeps the body, its open ? tooltip, hover and selection.
    const engineKey = tab === "engine" ? JSON.stringify([uiLanguage(), new Date().toDateString(), counts.log, engineFields(s)]) : null;
    if (engineKey !== null && engineKey === this.engineKey && this.bodyTab === "engine" && this.body !== null) return;
    this.engineKey = engineKey;
    this.todayKeys = keys;
    const focus = this.captureFocus();
    if (this.body !== null) for (const d of this.body.querySelectorAll("details")) this.details.set(detailsKey(d), d.open);
    const scroll = this.body !== null && this.bodyTab === tab ? this.body.scrollTop : 0;
    this.body?.remove();
    this.body = null;
    this.bodyTab = null;

    const switched = this.shownTab !== null && this.shownTab !== tab;
    this.shownTab = tab;
    this.assistant?.classList.toggle("ew-u-hide", tab !== "assistant");
    if (this.assistant) {
      this.assistant.setAttribute("role", "tabpanel");
      this.assistant.id = this.panelId("assistant");
      this.assistant.setAttribute("aria-labelledby", this.tabId("assistant"));
    }
    if (switched && tab === "assistant" && this.assistant) { this.assistant.classList.remove("ew-fade"); void this.assistant.offsetWidth; this.assistant.classList.add("ew-fade"); }
    if (tab !== "assistant") {
      const body = tab === "engine" ? renderEngine(s, this.actions, counts.log) : renderToday(s, this.actions, ctx);
      body.setAttribute("role", "tabpanel");
      body.id = this.panelId(tab);
      body.setAttribute("aria-labelledby", this.tabId(tab));
      this.slot.insertBefore(body, this.assistant && this.assistant.parentElement === this.slot ? this.assistant : null);
      this.body = body;
      this.bodyTab = tab;
      if (switched) body.classList.add("ew-fade");
      for (const d of body.querySelectorAll("details")) {
        const open = this.details.get(detailsKey(d));
        if (open !== undefined) d.open = open;
      }
      body.scrollTop = scroll;
    }
    // The cloud was moved (or left out): it picks up whether it is on screen and reads its data once shown.
    this.cloud?.sync();
    if (focus) this.restoreFocus(focus);
  }

  /**
   * A source's progress changed without a redraw (SourcesController.follow): only the reading cards' status text and bar
   * change, in place; the panel, its scroll, focus and any open rename field stay as they are.
   */
  progress(s: WikiState): void {
    if (this.body === null || this.bodyTab !== "engine" || s.sources.kind !== "ready") return;
    for (const x of s.sources.value) if (x.status === "reading") updateSourceCard(this.body, x, progressOf(s, x));
  }

  private captureFocus(): Focus | null {
    const a = activeDocument.activeElement;
    if (!a || this.body === null || !this.body.contains(a)) return null;
    let start: number | null = null;
    let end: number | null = null;
    if (a.instanceOf(HTMLInputElement) || a.instanceOf(HTMLTextAreaElement)) {
      try { start = a.selectionStart; end = a.selectionEnd; } catch { /* no selection on this input type */ }
    }
    return { key: focusKey(a), start, end };
  }

  private restoreFocus(f: Focus): void {
    if (this.body === null) return;
    const e = [...this.body.querySelectorAll("input, textarea, select, button")].find((x) => focusKey(x) === f.key);
    if (!(e?.instanceOf(HTMLElement))) return;
    e.focus();
    if ((e.instanceOf(HTMLInputElement) || e.instanceOf(HTMLTextAreaElement)) && f.start !== null && f.end !== null) {
      try { e.setSelectionRange(f.start, f.end); } catch { /* no selection on this input type */ }
    }
  }
}

/**
 * The state 参数 reads: all of it but the 今天 / page fields it never reads (they change with the page and review polls).
 * Leaving a field in only costs a redraw; leaving out one it reads would show a stale panel.
 */
const NOT_ENGINE = new Set<keyof WikiState>(["tab", "page", "pageEnd", "path", "pathPlans", "review", "k", "kSelected", "kNote",
  "followups", "recommendations", "progress", "learnTopic", "stopped", "pageGoal"]);
function engineFields(s: WikiState): Record<string, unknown> {
  return Object.fromEntries(Object.entries(s).filter(([k]) => !NOT_ENGINE.has(k as keyof WikiState)));
}
