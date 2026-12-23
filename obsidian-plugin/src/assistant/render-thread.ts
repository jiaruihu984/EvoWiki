/** The assistant renderer's transcript: status, summary, the thread, tool rows, live answers and citations. */
import { uiLanguage } from "../i18n/index";
import { bindCitationLabels, citationsToMarkdown } from "./citations";
import { btn, el } from "../ui/ew";
import { inlineEl } from "../ui/inline-md";
import type { AssistantState, Conversation } from "./controller";
import { ASSISTANT_COPY as C } from "./copy";
import { canRetry, missWithheld, reviewTurnOf, type ToolLine, type Turn } from "./turn";
import { FOLLOW_PX, STREAM_RENDER_MS, STREAM_WAIT_MS, type LiveAnswer, chevIcon, type CachedTurn, rated, askRated, quoteLabelEl } from "./render-shared";
import type { RenderContext } from "./render-context";

export class ThreadView {
  private readonly status = el("div", "muted");
  private readonly summary = el("div", "muted");
  private readonly cache = new Map<string, CachedTurn>();
  /** The tool rows opened by a click (`turn id|first call id`). */
  private readonly openRows = new Set<string>();
  private readonly userEls = new Map<string, { key: string; el: HTMLElement }>();
  /** The conversation the thread drew last: only a turn that comes while he is in it enters with an animation. */
  private threadKey: string | null = null;
  private summaryText: string | null = null;
  private statusKey: string | null = null;

  constructor(private readonly ctx: RenderContext) {
    this.ctx.thread.addEventListener("scroll", () => { this.ctx.stick = this.atEnd(); }, { passive: true });
    // an image (or other media) that loads late grows the thread: a thread that follows its end keeps following it
    this.ctx.thread.addEventListener("load", () => { this.pin(); }, true);
  }

  /** The language changed: the status line and summary are drawn again. */
  languageChanged(): void { this.statusKey = null; this.summaryText = null; }

  /**
   * Why nothing can be asked here (not set up, a stored conversation loading / lost): one muted line. No note open, or a
   * plain note, is no line: the conversation without a page is asked as usual.
   */
  renderStatus(s: AssistantState, c: Conversation | null): void {
    let text = "";
    let reload = false;
    if (!s.configured) text = C.needsSettings;
    else if (c && c.turns.length === 0) {
      // Ruling P10: restore notices only while the conversation has no turns.
      if (c.restore === "loading") text = C.restoring;
      else if (c.restore === "failed") { text = C.restoreFailed; reload = true; }
      else if (c.restore === "gone") text = C.restoreGone;
    }
    const key = `${text}|${reload ? 1 : 0}`;
    if (key === this.statusKey) return;
    this.statusKey = key;
    this.status.replaceChildren(text);
    if (reload) this.status.append(btn(() => (C.reload), "link", () => this.ctx.actions.reload()));
  }

  renderSummary(c: Conversation | null): void {
    const r = c?.recap ?? null;
    const groups: [() => string, string[]][] = r ? [[() => C.recapUnderstood, r.understood], [() => C.recapUnclear, r.unclear], [() => C.recapEdits, r.edits]] : [];
    const shown = groups.filter(([, items]) => items.length > 0);
    const key = shown.length > 0 ? JSON.stringify([uiLanguage(), shown.map(([label, items]) => [label(), items])]) : "";
    if (key === this.summaryText) return;
    this.summaryText = key;
    if (shown.length === 0) { this.summary.replaceChildren(); return; }
    const det = el("details");
    det.append(el("summary", null, () => (C.summary)));
    for (const [label, items] of shown) {
      const ul = el("ul", "titems");
      for (const it of items) ul.append(el("li", "", it));
      det.append(el("div", null, label), ul);
    }
    this.summary.replaceChildren(det);
  }

  private atEnd(): boolean {
    const box = this.ctx.thread;
    return box.scrollHeight - box.scrollTop - box.clientHeight <= FOLLOW_PX;
  }

  /** Keeps a following thread at its end (after a late render or load changed its height). */
  pin(): void {
    if (this.ctx.stick && this.ctx.thread.clientHeight > 0) this.ctx.thread.scrollTop = this.ctx.thread.scrollHeight;
  }

  renderThread(c: Conversation | null): void {
    const list = c ? c.turns : [];
    const box = this.ctx.thread;
    // a thread off screen (the history list is open) has no geometry: it keeps what it last knew
    const atBottom = box.clientHeight > 0 ? this.atEnd() : this.ctx.stick;
    this.ctx.stick = atBottom;
    const top = box.scrollTop;
    const seen = new Set<string>();
    const seenVisuals = new Set<string>();
    const els: HTMLElement[] = [];
    if (this.summaryText) els.push(this.summary);
    if (this.status.childNodes.length > 0 && this.status.textContent !== "") els.push(this.status);
    let newTurn = false;
    const sameConv = c !== null && c.key === this.threadKey;
    this.threadKey = c?.key ?? null;
    // app.js lastAi: the latest answer (one still being written does not count) always shows its rating row.
    let last = -1;
    list.forEach((t, i) => { if (t.status !== "streaming") last = i; });
    // one review card: while the round runs it stays under the newest turn (he talks about a card, then goes on with it);
    // after that, under the last turn that opened the round
    this.ctx.reviewTurn = reviewTurnOf(list)?.id ?? null;
    if (this.ctx.reviewTurn !== null && this.ctx.actions.reviewLive?.() === true) this.ctx.reviewTurn = list[list.length - 1]!.id;
    const runs: NonNullable<CachedTurn["run"]>[] = [];
    list.forEach((t, i) => {
      for (const vis of t.visuals) seenVisuals.add(`${t.id}|${vis.visualId}`);
      const showRetry = t.error !== null && canRetry(t.error, this.ctx.lastState.models?.reasoning) && i === list.length - 1 && !(c?.busy ?? false);
      // a materials draft card says 打开这一页 only when another page is open: its turn follows the active page
      const key = `${t.rev}|${showRetry ? 1 : 0}|${[...this.openRows].filter((k) => k.startsWith(`${t.id}|`)).join(",")}|${t.actions.some((x) => x.kind === "page_revise") || t.visuals.length > 0 ? this.ctx.activePage ?? "" : ""}|${t.id === this.ctx.reviewTurn ? `r${this.ctx.reviewTick}` : ""}`;
      let cached = this.cache.get(t.id);
      const entering = !cached && sameConv;
      if (!cached) newTurn = true;
      if (!cached || cached.key !== key) {
        const fast = cached ? this.streamTextUpdate(t, showRetry, cached) : false;
        if (fast && cached) {
          cached.key = key;
        } else {
          const old = cached?.els;
          cached = { key, els: this.ctx.turnView.buildTurn(t, showRetry) };
          cached.streamKey = this.streamStructKey(t, showRetry)?.streamKey;
          // once, when the turn first appears (a rebuild of the same turn and a conversation opened from history do not animate)
          if (entering) for (const e of cached.els) e.classList.add("ew-enter");
          if (old) this.ctx.cardView.keepAddBoxes(old, cached.els);
          const box = cached.els.flatMap((e) => [...e.querySelectorAll<HTMLElement>(".ew-goalrun")]).pop();
          if (box !== undefined) cached.run = { home: box.parentElement!, box };
          this.cache.set(t.id, cached);
        }
      }
      if (cached.run) runs.push(cached.run);
      seen.add(t.id);
      const row = this.ctx.rows.get(t.id);
      if (row && (rated(t) || askRated(t))) {
        // a question he has answered folds its 👎 reasons away (the pressed thumb stays)
        row.paint(t.rating, !askRated(t) || t.asks[t.asks.length - 1]!.status === "waiting");
        cached.els[1]?.classList.toggle("ew-last", i === last);
      }
      els.push(...cached.els);
    });
    // the latest run's step reads where he is looking, under the turns that came after its goal's card
    const latest = runs.pop();
    for (const r of runs) if (r.box.parentElement !== r.home) r.home.append(r.box);
    if (latest !== undefined) {
      if (this.cache.get(list[list.length - 1]!.id)?.run === latest) { if (latest.box.parentElement !== latest.home) latest.home.append(latest.box); } else els.push(latest.box);
    }
    for (const id of [...this.cache.keys()]) if (!seen.has(id)) this.cache.delete(id);
    for (const [k, live] of this.ctx.liveAnswers) if (!seen.has(k.split("|")[0]!)) { window.clearTimeout(live.timer); this.ctx.liveAnswers.delete(k); }
    for (const k of [...this.ctx.doneBodies.keys()]) if (!seen.has(k.split("|")[0]!)) this.ctx.doneBodies.delete(k);
    for (const k of new Set([...this.ctx.visualDisposers.keys(), ...this.ctx.visualMounts.keys()])) if (!seenVisuals.has(k)) this.ctx.disposeVisual(k);
    for (const id of [...this.userEls.keys()]) if (!seen.has(id)) this.userEls.delete(id);
    for (const id of [...this.ctx.rows.keys()]) if (!seen.has(id)) this.ctx.rows.delete(id);
    // only the nodes that changed move: the turns around them stay put (their selection, focus and animations survive)
    let moved = false;
    els.forEach((e, i) => {
      const at = box.children[i];
      if (at === e) return;
      box.insertBefore(e, at ?? null);
      moved = true;
    });
    while (box.children.length > els.length) { box.lastElementChild!.remove(); moved = true; }
    if (moved && (atBottom || newTurn)) { this.ctx.stick = true; box.scrollTop = box.scrollHeight; }
    // a rebuilt turn leaves the thread shorter for a moment: he stays where he was reading
    else if (moved) box.scrollTop = top;
  }

  /** Structural key for a streaming turn whose active live answer is already mounted, excluding `t.rev` and active tail text. */
  private streamStructKey(t: Turn, showRetry: boolean): { streamKey: string; liveKey: string; text: string } | null {
    if (t.status !== "streaming") return null;
    const askAt = t.asks.length > 0 ? Math.min(t.askAt ?? 0, t.answer.length) : 0;
    const split = t.cardAt !== null && t.actions.length > 0 && (t.cardAt ?? 0) >= askAt;
    const at = split ? Math.min(t.cardAt ?? 0, t.answer.length) : t.answer.length;
    const head = t.answer.slice(askAt, at);
    const tail = t.answer.slice(at);
    const activeStart = split ? at : askAt;
    const text = split ? tail : head;
    const liveKey = `${t.id}|${activeStart}`;
    if (text.trim() === "" || !this.ctx.liveAnswers.has(liveKey)) return null;
    const streamKey = JSON.stringify([
      showRetry,
      [...this.openRows].filter((k) => k.startsWith(`${t.id}|`)),
      t.actions.some((x) => x.kind === "page_revise") || t.visuals.length > 0 ? this.ctx.activePage ?? "" : "",
      t.id === this.ctx.reviewTurn ? `r${this.ctx.reviewTick}` : "",
      t.thinking, t.statusLine, t.stopped, t.stopping, t.interrupted, t.error,
      askAt, split, split ? at : -1, head !== "", tail.trim() !== "",
      askAt > 0 ? t.answer.slice(0, askAt) : "", split ? head : "",
      t.tools, t.proposals, t.actions, t.visuals, t.quizzes, t.asks, t.quote, t.attachments, t.question,
    ]);
    return { streamKey, liveKey, text };
  }

  /** Fast path for streaming `text_delta` updates: updates the mounted live answer in place without rebuilding the turn DOM or reparenting EvoUI iframes. */
  private streamTextUpdate(t: Turn, showRetry: boolean, cached: CachedTurn): boolean {
    if (cached.streamKey === undefined) return false;
    const info = this.streamStructKey(t, showRetry);
    if (!info || info.streamKey !== cached.streamKey) return false;
    const live = this.ctx.liveAnswers.get(info.liveKey);
    if (!live) return false;
    live.text = info.text;
    this.renderLive(info.liveKey, live);
    return true;
  }

  /**
   * asst.js rowsEl (as Codex / Claude Code show an agent turn): each read / search call is one quiet row, the spinner and
   * 正在… while it runs, then what was done; consecutive finished rows of one group fold into one (已读取 3 页); a row with
   * results opens on a click to their titles (a folded row: each call's line). Null: no rows.
   */
  toolRows(t: Turn): HTMLElement | null {
    // only what the server worded (a call from an older server has no label: no row, never its raw summary)
    // 处理待确认的记忆 reads the groups between questions (app.js cfNextMsg: no tool line)
    const lines = t.tools.filter((l) => (l.status === "running" ? l.label : l.done) !== "" && !missWithheld(t, l));
    if (lines.length === 0) return null;
    const groups: ToolLine[][] = [];
    for (const l of lines) {
      const g = groups[groups.length - 1], prev = g?.[g.length - 1];
      if (g && prev && l.group !== "" && l.group === prev.group && l.status !== "running" && prev.status !== "running") g.push(l);
      else groups.push([l]);
    }
    const box = el("div", "trows");
    for (const g of groups) {
      const l0 = g[0]!;
      if (l0.status === "running") {
        const d = el("div", "trow run");
        d.append(el("i", "spin"), el("span", "", l0.label));
        box.append(d);
        continue;
      }
      const many = g.length > 1;
      const items = many ? g.map((l) => l.done) : l0.items;
      const label = many && l0.groupLabel !== ""
        ? l0.groupLabel.replace("{n}", String(g.length)).replace("{k}", String(new Set(g.flatMap((l) => l.items)).size))
        : many ? g.map((l) => l.done).join("；") : l0.done;
      if (items.length === 0) { box.append(el("div", "trow", label)); continue; }
      const key = `${t.id}|${l0.callId}`, open = this.openRows.has(key);
      const b = el("button", "trow");
      b.type = "button";
      b.setAttribute("aria-expanded", String(open));
      b.dataset.row = l0.callId;
      const chev = el("span", "chev");
      chev.append(chevIcon());
      b.append(el("span", "", label), chev);
      b.onclick = () => {
        if (this.openRows.has(key)) this.openRows.delete(key); else this.openRows.add(key);
        this.renderThread(this.ctx.lastState.conv);
      };
      box.append(b);
      if (open) {
        const ul = el("ul", "titems");
        for (const it of items) ul.append(el("li", "", it));
        box.append(ul);
      }
    }
    return box;
  }

  /** app.js: `.ew-umsg` (quote above the bubble), then `.ew-amsg` (tools, paragraphs, sources, proposal cards). */
  /** His side of a turn, kept while what it shows is the same: a streamed answer rebuilds its turn on every token, and
   * the question, its quote and the attachment thumbnails must not be re-created (selection kept, no image flash). */
  userSide(t: Turn): HTMLElement {
    const key = JSON.stringify([t.quote, t.attachments, t.question, new Date().toDateString()]);
    const kept = this.userEls.get(t.id);
    if (kept?.key === key) return kept.el;
    const u = el("div", "umsg");
    if (t.quote) u.append(quoteLabelEl("div", "uquote", t.quote));
    for (const att of t.attachments) u.append(this.ctx.cardView.sentCard(att));
    // 待确认的记忆 · 处理: the chat opens on the assistant's first group (app.js startMemories), no bubble of his
    if (t.question !== "") u.append(inlineEl("div", "ubub", t.question));   // a picked option can hold a formula
    this.userEls.set(t.id, { key, el: u });
    return u;
  }

  /** One render at a time, at most every STREAM_RENDER_MS; a thread that was following the end keeps following it. */
  renderLive(key: string, live: LiveAnswer): void {
    if (live.busy || live.timer !== undefined || live.text === live.rendered) return;
    const wait = live.at + STREAM_RENDER_MS - Date.now();
    if (wait > 0) {
      live.timer = window.setTimeout(() => { live.timer = undefined; this.renderLive(key, live); }, wait);
      return;
    }
    live.rendered = live.text; live.at = Date.now(); live.busy = true;
    const after = (): void => {
      live.busy = false;
      if (this.ctx.liveAnswers.get(key) !== live) return;
      this.pin();     // read now, not before the render: he may have scrolled up meanwhile
      this.renderLive(key, live);
    };
    void Promise.resolve(this.renderMarkdown(live.body, this.cited(live.text), STREAM_WAIT_MS)).then(after, after);
  }

  cited(text: string): string {
    return citationsToMarkdown(text, (id) => this.ctx.actions.citationGone?.(id) ?? false);
  }

  renderMarkdown(body: HTMLElement, markdown: string, waitMs?: number): void | Promise<void> {
    const result = waitMs === undefined ? this.ctx.hooks.renderMarkdown(body, markdown) : this.ctx.hooks.renderMarkdown(body, markdown, waitMs);
    if (result) return result.then(() => { bindCitationLabels(body); });
    bindCitationLabels(body);
  }

  /** A citation in a rendered answer: opens the original at its page; a material deleted meanwhile shows as deleted at once. */
  citationClick(e: MouseEvent): void {
    const a = e.targetNode?.instanceOf(Element) ? e.targetNode.closest<HTMLElement>("a.ew-cite[data-source]") : null;
    if (a === null) return;
    e.preventDefault();
    const open = this.ctx.actions.openCitation;
    if (open === undefined) return;
    void open(a.dataset.source ?? "", Number(a.dataset.page)).then((r) => {
      if (r !== "gone") return;
      const gone = el("span", "cite gone", () => (`${a.textContent ?? ""}${C.citeDeleted}`));
      gone.title = a.title;
      a.replaceWith(gone);
    });
  }

  async openMaterial(id: string, page: number): Promise<void> {
    if (await this.ctx.actions.openCitation?.(id, page) !== "gone") return;
    for (const button of this.ctx.root.querySelectorAll<HTMLButtonElement>("button.ew-srclink[data-source]")) {
      if (button.dataset.source !== id) continue;
      const footer = button.parentElement;
      button.remove();
      if (!footer?.querySelector("button.ew-srclink")) footer?.remove();
    }
  }
}
