/** The assistant renderer's one turn: its question, asks and answer. */
import { labelNode, localizedText, tr } from "../i18n/index";
import { plainCitations } from "./citations";
import { btn, el, ewClass } from "../ui/ew";
import { inlineEl } from "../ui/inline-md";
import { buildActionCard, isNoteLine, type ActionCardHooks } from "./action-card";
import { cardPhase } from "./card-state";
import { ASSISTANT_COPY as C } from "./copy";
import { buildQuizCard } from "./quiz-card";
import { buildGoalRunCard } from "./goal-run-card";
import { GOAL_RUN_COPY } from "./goal-run";
import { type AskState, fromLearn, type Turn, type VisualCardState } from "./turn";
import { RatingRow } from "./rating-row";
import { buildCheckCard, buildRoughCard, CHECK_KIND } from "./diag-cards";
import { type LiveAnswer, elapsedSpan, inLearn, SAID_DONT, dontOption, rated, askRated, openable, materialLocation, turnSources } from "./render-shared";
import type { RenderContext } from "./render-context";

export class TurnView {
  private readonly cardHooks: ActionCardHooks = {
    confirm: (id) => this.ctx.actions.confirmAction(id), cancel: (id) => this.ctx.actions.cancelAction(id), undo: (id) => this.ctx.actions.undoAction(id),
    editRuleText: (id, text) => this.ctx.actions.editRuleText?.(id, text),
    move: (id, from, to, refocus) => { if (refocus) this.ctx.focusReq = { actionId: id, k: to }; this.ctx.actions.moveDraft(id, from, to); },
    remove: (id, k) => this.ctx.actions.removeDraft(id, k),
    add: (id, title) => { this.ctx.focusReq = { actionId: id, k: "add" }; this.ctx.added = id; this.ctx.actions.addDraft(id, title); this.ctx.added = null; },
    showPage: (pid) => this.ctx.actions.showPage(pid), showInParams: (id) => this.ctx.actions.showInParams(id),
    showResult: (id) => (this.ctx.actions.showResult ?? this.ctx.actions.showInParams)(id),
    showRevise: (pid, actionId) => (this.ctx.actions.showRevise ?? ((p: string) => { this.ctx.actions.showPage(p); }))(pid, actionId),
    ...(this.ctx.actions.redraftAction ? { redraft: (id: string) => this.ctx.actions.redraftAction!(id) } : {}),
  };

  constructor(private readonly ctx: RenderContext) {}

  buildTurn(t: Turn, showRetry: boolean): HTMLElement[] {
    const u = this.ctx.threadView.userSide(t);
    const a = el("div", "amsg");
    const thinking = t.status === "streaming" && t.thinking;
    // asst.js: the paragraphs, the cards, then what the reply says after its card (`m.tail`). The text the stream sent
    // before the first action card shows above it; the rest under the cards (Turn.cardAt).
    // A question it asked mid-turn (ask_user) sits where the answer stood when it was asked (Turn.askAt): the text before
    // it, the question and his reply, then the rest. Cards that came before the question show after the whole answer.
    const askAt = t.asks.length > 0 ? Math.min(t.askAt ?? 0, t.answer.length) : 0;
    const split = t.cardAt !== null && t.actions.length > 0 && (t.cardAt ?? 0) >= askAt;
    const at = split ? Math.min(t.cardAt ?? 0, t.answer.length) : t.answer.length;
    const head = t.answer.slice(askAt, at), tail = t.answer.slice(at);
    const textEnd = (): void => {
      if (t.stopped || t.stopping) a.append(el("div", "muted", () => (C.stopped)));
      if (t.answer && t.interrupted) {
        const cut = el("div", "muted", () => (C.interrupted));
        if (showRetry) cut.append(" ", btn(() => (C.retry), "link", () => this.ctx.actions.retry(t.id)));
        a.append(cut);
      }
      // While the model works with no row running: one line, the spinner and 正在思考… (or what a drafting step is doing:
      // 正在生成页面修改草稿). A running read / search is its own row above (asst.js turn).
      if (thinking && !t.tools.some((l) => l.status === "running" && l.label !== "")) {
        const tl = el("div", "tools");
        tl.append(el("i", "spin"), labelNode(() => (t.statusLine || C.thinking)));
        if (t.statusLine) tl.append(elapsedSpan(t.statusSince));
        a.append(tl);
      }
    };
    const rows = this.ctx.threadView.toolRows(t);
    if (rows !== null) a.append(rows);
    if (askAt > 0) a.append(this.answerBody(t, 0, t.answer.slice(0, askAt)));
    for (const q of t.asks) a.append(...this.askBlock(q, t));
    if (head !== "") a.append(this.answerBody(t, askAt, head));
    if (!split) textEnd();
    const sources = turnSources(t).filter((src) => {
      const location = materialLocation(src);
      return location === null || !this.ctx.actions.citationGone?.(location.id);
    });
    if (sources.length > 0 && t.status !== "streaming") {
      const sr = el("div", "srcl");
      sr.append(el("span", "srcl-h", () => (C.sourcesHead)));
      for (const src of sources) {
        const link = el("button", "srclink", src.title);
        link.type = "button";
        const location = materialLocation(src);
        if (location !== null && this.ctx.actions.openCitation !== undefined) {
          link.dataset.source = location.id;
          link.dataset.page = String(location.page);
          link.onclick = () => { void this.ctx.threadView.openMaterial(location.id, location.page); };
        } else if (openable(src)) link.onclick = () => this.ctx.actions.openSource(src);
        else link.disabled = true;
        sr.append(link);
      }
      a.append(sr);
    }
    // The server refuses a decision (409) while the turn that raised the proposal is still streaming.
    for (const card of t.proposals) a.append(...this.ctx.cardView.buildCard(t.id, card, t.status !== "streaming"));
    // asst.js: the ledger card (actCard), then the quiz (quizCard).
    // a recorded preference is a quiet line of its own (no 内容建议 label)
    for (const card of t.actions) {
      // 学点新的 → 开始: its blocks are 学点新的's list (edited and confirmed there), so the chat shows no blocks card
      // (asst.js startBlocks: one line); a draft that failed still says so here
      if (inLearn(t, card)) continue;
      // 内容建议 is what still waits for him: a change that took effect at once is not a suggestion
      if (card.confirm && !isNoteLine(card)) a.append(el("div", "asec", () => (C.proposalSection)));
      a.append(buildActionCard(card, this.cardHooks, this.ctx.activePage));
    }
    if (split) {
      if (tail.trim() !== "") a.append(this.answerBody(t, at, tail));
      textEnd();
    }
    for (const vis of t.visuals) a.append(this.buildVisualCard(t, vis));
    for (const quiz of t.quizzes) {
      a.append(buildQuizCard(quiz, { answer: (id, k) => this.ctx.actions.answerQuiz(id, k), next: (id) => this.ctx.actions.nextQuiz(id) }));
      quiz.fresh = false;     // the pop and the tick play once, on the draw right after the answer
    }
    if (t.id === this.ctx.reviewTurn) {
      const card = this.ctx.actions.reviewCard?.() ?? null;
      if (card !== null) a.append(card);
    }
    // a goal confirmed in the chat: its diagnosis, the block entered, the first page (goal-run.ts)
    for (const card of t.actions) {
      // only a live card has a run to draw (an undone or rejected one is a plain card)
      if (cardPhase(card.status) !== "live") continue;
      const run = this.ctx.actions.goalRun?.(card.actionId);
      // 学点新的's goal: its progress (the block entered, the page written) is shown there, not in a card here; only a
      // failure (重试) or a stopped write (重新写) is said in the chat
      const v = run !== undefined && fromLearn(t) ? run.view().kind : null;
      if (v !== null && v !== "failed" && v !== "stopped") {
        // nothing was asked (零基础): the chat still says where he starts, once a block is entered
        const name = run?.enteredName ?? null;
        if (run?.askedInChat === false && run.onFirstPage && name !== null && (v === "writing" || v === "written")) a.append(el("p", null, () => (GOAL_RUN_COPY.startsAt(name))));
        continue;
      }
      const box = run ? buildGoalRunCard(run, { pick: (id, k) => this.ctx.actions.pickGoal?.(id, k), skip: (id) => this.ctx.actions.skipGoal?.(id),
        // 学点新的's goal shows its write there, not here: 重试 / 重新写 bring that tab up
        retry: (id) => { this.ctx.actions.retryGoal?.(id); if (v !== null) (this.ctx.actions.showResult ?? this.ctx.actions.showInParams)(id); },
        restart: (id) => { this.ctx.actions.restartGoal?.(id); if (v !== null) (this.ctx.actions.showResult ?? this.ctx.actions.showInParams)(id); },
        stop: (id) => this.ctx.actions.stopGoal?.(id),
        ...(this.ctx.actions.openPageModel ? { switchModel: () => this.ctx.actions.openPageModel?.() } : {}),
        showPage: (pid) => this.ctx.actions.showPage(pid), showGoal: (id) => (this.ctx.actions.showResult ?? this.ctx.actions.showInParams)(id) }) : null;
      if (box) a.append(box);
    }
    // a message that could not be sent (offline) has no line of its own: the panel's 未连接到服务器 · 重试 says it and
    // sends it again once connected (AssistantController.resendOffline)
    if (t.error && t.error.kind !== "offline") {
      const line = this.ctx.cardView.errorLine(t.error);
      if (showRetry && !t.interrupted) line.append(" ", btn(() => (t.lost ? C.syncConversation : C.retry), "link", () => this.ctx.actions.retry(t.id)));
      a.append(line);
    }
    // app.js rateRow: last, under a finished answer (复制 / 👍 / 👎).
    if (rated(t)) {
      let row = this.ctx.rows.get(t.id);
      if (!row) {
        row = new RatingRow(() => plainCitations(t.answer), (next) => this.ctx.actions.rate(t.id, next));
        this.ctx.rows.set(t.id, row);
      }
      a.append(row.root);
    }
    // 待确认的记忆 · 处理 sent no words of his to show: only the answer
    return a.childNodes.length > 0 ? [u, a] : [u];
  }

  /**
   * Dedicated structured visual preview card mounted OUTSIDE `.answer` Markdown so safe-markdown.ts
   * DOMPurify never strips the sandboxed EvoUI iframe. Reuses the mounted container across streaming
   * text_delta updates whenever markup has not changed, updating title / insert button / note in place.
   */
  private buildVisualCard(t: Turn, vis: VisualCardState): HTMLElement {
    const key = `${t.id}|${vis.visualId}`;
    const markup = JSON.stringify(vis.block);
    const fallback = vis.fallback || vis.title;
    const targetPage = vis.pageId ?? this.ctx.activePage;
    const existing = this.ctx.visualMounts.get(key);
    const canReuse = existing !== undefined
      && existing.markup === markup
      && (existing.mounted || (existing.fallback === fallback && !this.ctx.hooks.mountVisual));
    if (canReuse) {
      if (existing.titleEl.textContent !== vis.title) existing.titleEl.textContent = vis.title;
      if (existing.insertBtn) {
        if (existing.status !== vis.status) {
          existing.status = vis.status;
          localizedText(existing.insertBtn, () => visualInsertLabel(vis.status));
        }
        existing.insertBtn.disabled = vis.status === "inserting" || vis.status === "inserted" || !targetPage;
      }
      this.syncVisualNote(existing, vis);
      return existing.card;
    }

    const card = el("div", "card visual-card");
    card.dataset.visualId = vis.visualId;
    const head = el("div", "visual-head");
    const titleEl = el("span", "visual-title", vis.title);
    head.append(titleEl);
    let insertBtn: HTMLButtonElement | null = null;
    if (this.ctx.actions.insertVisual) {
      insertBtn = btn(() => visualInsertLabel(vis.status), "visual-insert", () => {
        this.ctx.actions.insertVisual?.(t.id, vis.visualId);
      });
      insertBtn.disabled = vis.status === "inserting" || vis.status === "inserted" || !targetPage;
      head.append(insertBtn);
    }
    card.append(head);

    const mountHost = el("div", "visual-body");
    this.ctx.disposeVisual(key);
    let mounted = false;
    if (this.ctx.hooks.mountVisual) {
      try {
        const dispose = this.ctx.hooks.mountVisual(mountHost, markup);
        this.ctx.visualDisposers.set(key, dispose);
        mounted = true;
      } catch {
        mounted = false;
      }
    }
    if (!mounted) {
      mountHost.replaceChildren(el("div", "muted visual-fallback", fallback));
    }
    card.append(mountHost);

    const entry = {
      card,
      titleEl,
      insertBtn,
      mountHost,
      noteEl: null as HTMLElement | null,
      markup,
      mounted,
      fallback,
      status: vis.status,
    };
    this.syncVisualNote(entry, vis);
    this.ctx.visualMounts.set(key, entry);
    return card;
  }

  private syncVisualNote(entry: { card: HTMLElement; noteEl: HTMLElement | null }, vis: VisualCardState): void {
    if (!vis.note) {
      if (entry.noteEl) { entry.noteEl.remove(); entry.noteEl = null; }
      return;
    }
    const cls = vis.status === "error" ? "err visual-note" : "muted visual-note";
    if (!entry.noteEl) {
      entry.noteEl = el("div", cls);
      entry.card.append(entry.noteEl);
    } else {
      entry.noteEl.className = ewClass(cls);
    }
    if (vis.status === "inserted" && vis.note === tr("assistant.visual.inserted")) {
      localizedText(entry.noteEl, () => tr("assistant.visual.inserted"));
    } else {
      entry.noteEl.textContent = vis.note;
    }
  }

  /**
   * Below, a part of the answer (`start`: where it starts in the turn's text) is Markdown, rendered by the host, also
   * while it streams: one element per part, rendered again at most every STREAM_RENDER_MS. The plain paragraphs stay
   * until the first Markdown is ready, so the answer never blinks empty.
   */
  /**
   * A question the assistant asked, as the chat shows talk: its words as the assistant's own line and, while his next
   * message has not gone out, the options it gave (if any) as reply pills. His answer is his next message (its own bubble).
   * The question the finished turn ended on carries the turn's 👍 / 👎 at the end of its line (app.js `rateRow(m, lead)`).
   */
  private askBlock(q: AskState, t: Turn): HTMLElement[] {
    // 学点新的's diagnosis: the 摸底 grid, then 细问 cards (diag-cards.ts, the approved demo's)
    if (q.rough !== null) {
      const live = q.status === "waiting" && this.ctx.actions.markRough !== undefined;
      return [buildRoughCard(q.rough, { mark: (id, v) => this.ctx.actions.markRough?.(q.callId, id, v), submit: () => this.ctx.actions.submitRough?.(q.callId) }, live)];
    }
    if (q.kind === CHECK_KIND && q.block !== null) {
      const waiting = q.status === "waiting" && this.ctx.actions.answerAsk !== undefined;
      let rating: HTMLElement | null = null;
      if (askRated(t) && q === t.asks[t.asks.length - 1]) {
        let row = this.ctx.rows.get(t.id);
        if (!row) {
          // 👎 → 我说过不会 on the question still waiting: the block is 不会 (answered 不知道), the next question follows
          row = new RatingRow(() => q.question, (next) => {
            this.ctx.actions.rate(t.id, next);
            if (next.value === "down" && next.chips.includes(SAID_DONT) && q.status === "waiting") this.ctx.actions.answerAsk?.(q.callId, dontOption(q.options));
          }, el("span"));
          this.ctx.rows.set(t.id, row);
        }
        rating = row.root;
      }
      return [buildCheckCard({ blockName: q.block.name, question: q.question, options: q.options, waiting },
        (o) => this.ctx.actions.answerAsk?.(q.callId, o), rating)];
    }
    const out: HTMLElement[] = [];
    if (q.question !== "") {
      const line = inlineEl("p", "", q.question);
      if (askRated(t) && q === t.asks[t.asks.length - 1]) {
        let row = this.ctx.rows.get(t.id);
        if (!row) {
          row = new RatingRow(() => q.question, (next) => this.ctx.actions.rate(t.id, next), line);
          this.ctx.rows.set(t.id, row);
        }
        out.push(row.root);
      } else out.push(line);
    }
    if (q.status === "waiting" && q.options.length > 0 && this.ctx.actions.answerAsk) {
      const pills = el("div", "sugg");
      for (const o of q.options) {      // plain pills, as app.js askBlock (`.sugg button`, no .btn)
        const b = inlineEl("button", "", o); b.type = "button"; b.onclick = () => this.ctx.actions.answerAsk?.(q.callId, o);
        pills.append(b);
      }
      out.push(pills);
    }
    return out;
  }

  private answerBody(t: Turn, start: number, text: string): HTMLElement {
    const key = `${t.id}|${start}`;
    const live = this.ctx.liveAnswers.get(key);
    if (t.status !== "streaming" && live) {     // the same element: the end of the stream does not flash raw text
      window.clearTimeout(live.timer);
      this.ctx.liveAnswers.delete(key);
      // the full wait once more (the last streamed render may have cut a slow part short)
      void Promise.resolve(this.ctx.threadView.renderMarkdown(live.body, this.ctx.threadView.cited(text))).then(() => { this.ctx.threadView.pin(); }, () => undefined);
      if (t.status === "done") this.ctx.doneBodies.set(key, { text, body: live.body });
      return live.body;
    }
    const done = this.ctx.doneBodies.get(key);
    if (t.status === "done" && done?.text === text) return done.body;
    if (live) { live.text = text; this.ctx.threadView.renderLive(key, live); return live.body; }
    const body = el("div", "answer");
    body.addEventListener("click", (e) => { this.ctx.threadView.citationClick(e); });
    for (const line of plainCitations(text).split(/\n+/)) if (line.trim() !== "") body.append(el("p", null, line));
    if (t.status === "done") {
      this.ctx.doneBodies.set(key, { text, body });
      void Promise.resolve(this.ctx.threadView.renderMarkdown(body, this.ctx.threadView.cited(text))).then(() => { this.ctx.threadView.pin(); }, () => undefined);
    }
    if (t.status === "streaming") {
      const fresh: LiveAnswer = { body, text, rendered: "", at: 0, busy: false, timer: undefined };
      this.ctx.liveAnswers.set(key, fresh);
      this.ctx.threadView.renderLive(key, fresh);
    }
    return body;
  }
}

function visualInsertLabel(status: VisualCardState["status"]): string {
  if (status === "inserted") return tr("assistant.visual.inserted");
  if (status === "inserting") return tr("assistant.visual.inserting");
  return tr("assistant.visual.insert");
}
