/**
 * The 助手's controller: one facade over its parts (this folder, one concern each), composed by ControllerContext. The panels,
 * the plugin and 学点新的 call it; the parts reach each other only through the context.
 */
import { ControllerContext } from "./context";
import type { AssistantDeps, AssistantState, Conversation } from "./types";
import type { Decision, ModelPort } from "../client";
import type { ModelIn, ModelsOut } from "../types";
import type { ActiveNote, Target } from "../session-store";
import type { LearnGoal, Quote, Rating } from "../turn";
import type { GoalChatRow, PendingGoal } from "../goal-chat";
import type { GoalRun } from "../goal-run";
import type { ActionOut } from "../../wiki/bot/bot-schema";
import type { LearnDiag, RoughMark } from "../../wiki/learn/learn-view";
import type { GoalMaterial } from "./shared";
export type { AssistantDeps, AssistantState, Conversation, HistoryState, ModelsView } from "./types";
export { GOAL_SKIP_WORDS, isGoalSkip, WRITES_POLL_MS, RESUME_WAITS_MS, MAX_FILE_BYTES, MAX_TOTAL_BYTES, type GoalMaterial } from "./shared";

export class AssistantController {
  private readonly ctx: ControllerContext;

  constructor(deps: AssistantDeps) {
    this.ctx = new ControllerContext(deps);
    deps.decisions?.subscribe((id) => { this.ctx.cards.followDecision(id); });
  }

  get state(): AssistantState {
    const catalog = this.ctx.models;
    return { configured: this.ctx.sessions.configured(), active: this.ctx.active, conv: this.ctx.sessions.conv(), focusTick: this.ctx.focusTick, history: this.ctx.history, reviewTick: this.ctx.reviewTick, writes: this.ctx.writes, written: new Set([...this.ctx.written].filter((id) => !this.ctx.writesPoll.pending(id))), canAttach: this.ctx.deps.attachments !== undefined,
      models: (catalog || this.ctx.modelsError) && this.ctx.sessions.configured() ? {
        list: catalog?.models ?? [], current: catalog?.current ?? null, reasoning: catalog?.reasoning ?? null,
        open: !!catalog && this.ctx.modelsOpen, pending: this.ctx.modelPicking || (!catalog && this.ctx.modelsLoading),
        error: catalog ? undefined : this.ctx.modelsError,
      } : null,
      canStop: this.ctx.streamer.canStop(), forget: this.ctx.forgetDialog };
  }

  subscribe(fn: () => void): () => void { return this.ctx.subscribe(fn); }

  dispose(): void { this.ctx.dispose(); }

  /** The ports it was given (the plugin and tests read and rewire them). */
  get deps(): AssistantDeps { return this.ctx.deps; }

  // sessions
  citationGone(id: string): boolean { return this.ctx.sessions.citationGone(id); }
  openCitation(id: string, page: number): Promise<"opened" | "gone" | "failed"> { return this.ctx.sessions.openCitation(id, page); }
  followNotes(): void { return this.ctx.sessions.followNotes(); }
  show(active: ActiveNote): void { return this.ctx.sessions.show(active); }
  identityChanged(): void { return this.ctx.sessions.identityChanged(); }
  newSession(): Promise<void> { return this.ctx.sessions.newSession(); }
  resume(sessionId: string): Promise<"ok" | "gone" | "failed"> { return this.ctx.sessions.resume(sessionId); }
  reload(): Promise<void> { return this.ctx.sessions.reload(); }
  // historyList
  toggleHistory(): void { return this.ctx.historyList.toggleHistory(); }
  searchHistory(q: string): void { return this.ctx.historyList.searchHistory(q); }
  loadHistory(): Promise<void> { return this.ctx.historyList.loadHistory(); }
  openForget(sessionId: string): Promise<void> { return this.ctx.historyList.openForget(sessionId); }
  pickForget(kind: "rule" | "fact" | "source", id: string, on: boolean): void { return this.ctx.historyList.pickForget(kind, id, on); }
  closeForget(): void { return this.ctx.historyList.closeForget(); }
  confirmForget(): Promise<void> { return this.ctx.historyList.confirmForget(); }
  // composer
  attachQuote(target: Target, quote: Quote, reteach?: string): void { return this.ctx.composer.attachQuote(target, quote, reteach); }
  reviewChanged(): void { return this.ctx.composer.reviewChanged(); }
  quoteInReview(quote: Quote): boolean { return this.ctx.composer.quoteInReview(quote); }
  attachTextFile(target: Target, text: string, draft = ""): Promise<boolean> { return this.ctx.composer.attachTextFile(target, text, draft); }
  addPastedText(text: string): Promise<void> { return this.ctx.composer.addPastedText(text); }
  appendToDraft(text: string): void { return this.ctx.composer.appendToDraft(text); }
  removeQuote(): void { return this.ctx.composer.removeQuote(); }
  selectionChanged(quote: Quote | null): void { return this.ctx.composer.selectionChanged(quote); }
  sendEdit(text: string): void { return this.ctx.composer.sendEdit(text); }
  setDraft(text: string): void { return this.ctx.composer.setDraft(text); }
  addFiles(files: File[]): Promise<void> { return this.ctx.composer.addFiles(files); }
  removeAttachment(localId: string): void { return this.ctx.composer.removeAttachment(localId); }
  // streamer
  sendIn(target: Target, text: string): Promise<boolean> { return this.ctx.streamer.sendIn(target, text); }
  send(): Promise<void> { return this.ctx.streamer.send(); }
  sendText(text: string): Promise<boolean> { return this.ctx.streamer.sendText(text); }
  retry(turnId: string): Promise<void> { return this.ctx.streamer.retry(turnId); }
  resendOffline(): Promise<void> { return this.ctx.streamer.resendOffline(); }
  stopTurn(): Promise<void> { return this.ctx.streamer.stopTurn(); }
  // cards
  decide(turnId: string, proposalId: string, d: Decision): Promise<void> { return this.ctx.cards.decide(turnId, proposalId, d); }
  undoProposal(turnId: string, proposalId: string): Promise<void> { return this.ctx.cards.undoProposal(turnId, proposalId); }
  insertVisual(turnId: string, visualId: string): Promise<void> { return this.ctx.cards.insertVisual(turnId, visualId); }
  rate(turnId: string, next: Rating): Promise<void> { return this.ctx.cards.rate(turnId, next); }
  showResult(actionId: string): boolean { return this.ctx.cards.showResult(actionId); }
  showProposal(turnId: string, proposalId: string): void { return this.ctx.cards.showProposal(turnId, proposalId); }
  confirmAction(actionId: string): Promise<void> { return this.ctx.cards.confirmAction(actionId); }
  editRuleText(actionId: string, text: string): void { return this.ctx.cards.editRuleText(actionId, text); }
  cancelAction(actionId: string): Promise<void> { return this.ctx.cards.cancelAction(actionId); }
  redraftAction(actionId: string): Promise<void> { return this.ctx.cards.redraftAction(actionId); }
  undoAction(actionId: string): Promise<void> { return this.ctx.cards.undoAction(actionId); }
  syncLedger(rows: readonly ActionOut[], c?: Conversation | null): void { this.ctx.cards.syncLedger(rows, c); }
  // asks
  answerAsk(callId: string, text: string): Promise<void> { return this.ctx.asks.answerAsk(callId, text); }
  markRough(callId: string, block: string, v: RoughMark): void { return this.ctx.asks.markRough(callId, block, v); }
  submitRough(callId: string): Promise<void> { return this.ctx.asks.submitRough(callId); }
  diag(): LearnDiag | null { return this.ctx.asks.diag(); }
  answerQuiz(quizId: string, choice: number): Promise<void> { return this.ctx.asks.answerQuiz(quizId, choice); }
  nextQuiz(quizId: string): void { return this.ctx.asks.nextQuiz(quizId); }
  // writesPoll
  observeVisible(probe: () => boolean): () => void { return this.ctx.writesPoll.observeVisible(probe); }
  // goals
  onGoalRow(fn: (row: GoalChatRow) => void): () => void { return this.ctx.goals.onGoalRow(fn); }
  pendingGoal(): Promise<PendingGoal | null> { return this.ctx.goals.pendingGoal(); }
  showGoalChat(id: string): void { return this.ctx.goals.showGoalChat(id); }
  goalRun(actionId: string): GoalRun | undefined { return this.ctx.goals.goalRun(actionId); }
  pickGoal(actionId: string, option: number): void { return this.ctx.goals.pickGoal(actionId, option); }
  skipGoal(actionId: string): void { return this.ctx.goals.skipGoal(actionId); }
  retryGoal(actionId: string): void { return this.ctx.goals.retryGoal(actionId); }
  restartGoal(actionId: string): void { return this.ctx.goals.restartGoal(actionId); }
  stopGoal(actionId: string): void { return this.ctx.goals.stopGoal(actionId); }
  startGoalChat(text: string, learn: LearnGoal, materials: readonly GoalMaterial[] = []): { key: string; done: Promise<boolean> } | null { return this.ctx.goals.startGoalChat(text, learn, materials); }
  // keptGoals
  currentGoal(): GoalRun | null { return this.ctx.keptGoals.currentGoal(); }
  resumeGoal(): Promise<GoalRun | null> { return this.ctx.keptGoals.resumeGoal(); }
  openGoal(mapId: string): Promise<GoalRun | null> { return this.ctx.keptGoals.openGoal(mapId); }
  continueGoal(mapId: string, region: string | null = null): Promise<void> { return this.ctx.keptGoals.continueGoal(mapId, region); }
  // drafts
  moveDraft(actionId: string, from: number, to: number): void { return this.ctx.drafts.moveDraft(actionId, from, to); }
  removeDraft(actionId: string, k: number): void { return this.ctx.drafts.removeDraft(actionId, k); }
  addDraft(actionId: string, title: string): void { return this.ctx.drafts.addDraft(actionId, title); }
  renameDraft(actionId: string, k: number, title: string): void { return this.ctx.drafts.renameDraft(actionId, k, title); }
  // modelPicker
  loadModels(): Promise<void> { return this.ctx.modelPicker.loadModels(); }
  refreshModels(out?: ModelsOut): Promise<void> { return this.ctx.modelPicker.refreshModels(out); }
  toggleModels(open?: boolean): void { return this.ctx.modelPicker.toggleModels(open); }
  pickModel(pick: ModelIn): Promise<void> { return this.ctx.modelPicker.pickModel(pick); }
  modelClient(): ModelPort | null { return this.ctx.modelPicker.modelClient(); }
}
