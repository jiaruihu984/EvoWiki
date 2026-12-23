import { RenderContext } from "./render-context";
import type { AssistantState } from "./controller";
import { paintWrites } from "./action-card";
import { type GoalRun } from "./goal-run";
import { type Rating } from "./turn";
import { type ModelIn, type RoughMark, type Source } from "./types";


/** Property signatures (not methods) so callers and tests may pass the functions around unbound. */
export interface AssistantActions {
  send: () => void; sendEdit: (text: string) => void; setDraft: (text: string) => void; removeQuote: () => void; retry: (turnId: string) => void;
  decide: (turnId: string, proposalId: string, d: "accept" | "reject") => void;
  undoProposal: (turnId: string, proposalId: string) => void;
  /** Insert a chat visual preview into the active/target wiki page (G4.4b). */
  insertVisual?: (turnId: string, visualId: string) => void;
  newSession: () => void; reload: () => void;
  toggleHistory: () => void; searchHistory: (q: string) => void; reloadHistory: () => void; resume: (sessionId: string) => void;
  /** A source chip: opens that wiki page (page_id) or that web page (http(s) url). */
  openSource: (src: Source) => void;
  /** A citation in an answer: the original at its PDF page; "gone": the material is deleted (it told him). */
  openCitation?: (sourceId: string, page: number) => Promise<"opened" | "gone" | "failed">;
  /** A cited material deleted or cleaned up by now. */
  citationGone?: (sourceId: string) => boolean;
  /** Files picked, dropped or pasted into the composer. */
  addFiles: (files: File[]) => void;
  /** Pasted text that would make the message too long for one message: it goes along as a text attachment instead. */
  addPastedText?: (text: string) => void;
  /** Text dropped from Obsidian's file explorer (a library file's link or path); the host reads the file. */
  dropLibrary: (text: string) => void;
  removeAttachment: (localId: string) => void;
  /** The action card's controls (asst.js actCard): 确认 / 取消 / 撤销, the draft's edits, a page title, 在个性化里看. */
  confirmAction: (actionId: string) => void; cancelAction: (actionId: string) => void; undoAction: (actionId: string) => void;
  editRuleText?: (actionId: string, text: string) => void;
  showProposal?: (turnId: string, proposalId: string) => void;
  /** 重试 on an in-page draft that no longer fits its page (written again for the page as it is now); absent: no 重试. */
  redraftAction?: (actionId: string) => void;
  moveDraft: (actionId: string, from: number, to: number) => void; removeDraft: (actionId: string, k: number) => void;
  addDraft: (actionId: string, title: string) => void;
  showPage: (pageId: string) => void; showInParams: (actionId: string) => void;
  /** 查看详情: the action's result (card-state.ts cardResult); absent: showInParams. */
  showResult?: (actionId: string) => void;
  /** 草稿在页面里 ›: the page in review mode at its first mark (absent: showPage). */
  showRevise?: (pageId: string, actionId?: string) => void;
  /** The quiz card: an option (-1 = 不知道), 下一题 / 看结果. */
  answerQuiz: (quizId: string, choice: number) => void; nextQuiz: (quizId: string) => void;
  /** 「帮我复习」's card (absent, or null: not drawn). */
  reviewCard?: () => HTMLElement | null;
  /** The review round is running now. */
  reviewLive?: () => boolean;
  /** One of the options under the question the running turn waits on (ask_user), sent as his answer. Absent: no buttons. */
  answerAsk?: (callId: string, text: string) => void;
  /** The 摸底 grid (ask_rough): a tap, and 提交 (his line + its marks as reply_data). Absent: the grid is read-only. */
  markRough?: (callId: string, block: string, v: RoughMark) => void;
  submitRough?: (callId: string) => void;
  /** The chat diagnosis under a goal confirmed in the chat (goal-run.ts): its run, an option, 跳过, 重试. */
  goalRun?: (actionId: string) => GoalRun | undefined;
  pickGoal?: (actionId: string, option: number) => void; skipGoal?: (actionId: string) => void; retryGoal?: (actionId: string) => void;
  /** 重新写 and 停止 on the writing card of a first page (goal-run.ts). */
  restartGoal?: (actionId: string) => void; stopGoal?: (actionId: string) => void;
  /** The send slot while the answer runs: stops the answer. */
  stopTurn?: () => void;
  /** The rating row's 👍 / 👎 / reason chip / note: the answer's next rating. */
  rate: (turnId: string, next: Rating) => void;
  /** The composer's model picker: its menu open / closed (no argument: toggle), a model picked. Absent: no picker. */
  toggleModels?: (open?: boolean) => void;
  openSettings?: () => void;
  /** 设置 → 模型 → API Key 与模型厂商 (a provider without a key in the model picker). */
  openKeySetup?: () => void;
  /** 设置 → 模型 → 页面撰写: 切换模型 on a failed page write (goal / practice cards), which changes the page model, not the chat's. */
  openPageModel?: () => void;
  /** 设置 → 模型 → 图片查看: 打开模型设置 on a `needs_vision` error so the user can explicitly configure a vision model. */
  openVisionModel?: () => void;
  pickModel?: (pick: ModelIn) => void;
  /** 删除对话: a history row's ⋯ → 删除 opens the dialog; a checkbox; 取消; 删除对话. Absent: rows have no ⋯. */
  openForget?: (sessionId: string) => void;
  pickForget?: (kind: "rule" | "fact" | "source", id: string, on: boolean) => void;
  closeForget?: () => void; confirmForget?: () => void;
}
/** The Bot-settings fields the chips need (structural: the assistant package takes no wiki code, only the chip type). */
export interface ChipSettings { kinds: Partial<Record<string, boolean>>; page_cap: number }

/** renderMarkdown replaces el's children with the rendered Markdown (possibly later: el keeps its placeholder until then). */
export interface RenderHooks {
  /** waitMs: a streamed answer's re-render waits less for slow parts (an image) than a finished one. */
  renderMarkdown(el: HTMLElement, md: string, waitMs?: number): void | Promise<void>; conceptName(id: string): string;
  /** Mounts an interactive EvoUI visual card OUTSIDE answer Markdown (returns dispose cleanup). */
  mountVisual?: (el: HTMLElement, blockJson: string) => () => void;
  /** The clock for the history list's times and groups (tests inject one). */
  now?: () => Date;
}
/** Per-renderer input ids, unique even if two panels are open. */
let inputSeq = 0;
export { elapsedText, SEARCH_DEBOUNCE_MS, visible } from "./render-shared";

/** The 助手 panel's DOM: a head, the thread and the composer, each drawn by its view (render-*.ts) over one RenderContext. */
export class AssistantRenderer {
  readonly root: HTMLElement;
  private readonly ctx: RenderContext;

  constructor(actions: AssistantActions, hooks: RenderHooks) {
    this.ctx = new RenderContext(actions, hooks, `ew-asst-input-${++inputSeq}`);
    this.root = this.ctx.root;
    this.root.append(this.ctx.headView.head, this.ctx.thread, this.ctx.composer);
    // an entrance plays once: a node moved later (re-inserted) must not play it again
    this.root.addEventListener("animationend", (e) => { (e.target as Element).classList.remove("ew-enter", "ew-fade"); });   // an animation's target is an element
    this.ctx.composerView.dropTarget(this.root);
  }

  /** The actions it was given (the panel's, or a test's). */
  get actions(): AssistantActions { return this.ctx.actions; }

  update(s: AssistantState): void {
    const c = s.conv;
    this.ctx.activePage = s.active.kind === "page" ? s.active.pageId : null;
    this.ctx.headView.renderHead(s, c);
    this.ctx.threadView.renderStatus(s, c);
    this.ctx.threadView.renderSummary(c);
    this.ctx.lastState = s;
    this.ctx.reviewTick = s.reviewTick ?? 0;
    this.ctx.threadView.renderThread(c);
    paintWrites(this.ctx.thread, s.writes, s.written);
    this.ctx.cardView.applyFocus();
    this.ctx.composerView.renderComposer(s, c);
    this.ctx.headView.renderForget(s);
  }

  languageChanged(): void {
    this.ctx.composerView.languageChanged(); this.ctx.headView.languageChanged(); this.ctx.threadView.languageChanged();
  }

  /**
   * The panel left the screen (the sidebar switched view, or Obsidian closed it): everything this renderer put outside its
   * own root (the delete dialog and its Esc handler on the document, the ⋯ and model menus) is taken down, so none of them is
   * left over the workspace, and none can lock the window.
   */
  dispose(): void {
    this.ctx.disposeVisuals();
    this.ctx.headView.dispose();
    this.ctx.composerView.dispose();
  }
}
