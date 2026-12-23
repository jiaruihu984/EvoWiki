/**
 * What the assistant controller's parts share: the ports it was given, the conversations and the state the panels draw,
 * and the parts themselves (each part reaches another one through here, never through the controller).
 */
import type { ForgetDialog } from "../forget";
import type { ModelsOut } from "../types";
import type { ActiveNote } from "../session-store";
import type { Turn } from "../turn";
import type { GoalRun } from "../goal-run";
import type { WriteOut } from "../../wiki/schema";
import type { AssistantDeps, Conversation, HistoryState, ModelsView } from "./types";
import { Sessions } from "./session";
import { HistoryList } from "./history";
import { Composer } from "./composer";
import { TurnStreamer } from "./streaming";
import { CardActions } from "./cards";
import { Asks } from "./asks";
import { WritesPoller } from "./writes";
import { GoalRunner } from "./goals";
import { KeptGoals } from "./goal-keep";
import { DraftSyncer } from "./draft-sync";
import { ModelPicker } from "./models";

export class ControllerContext {
  readonly convs = new Map<string, Conversation>();
  /**
   * Conversations whose turn was still running when the learner opened another one (＋, a history row, 开始): the turn goes
   * on in the background (ChatGPT-like) and lands in its own session; a history row for that session takes it back.
   */
  readonly background = new Set<Conversation>();
  /** The chat diagnoses of goals confirmed in the chat, by the goal_new row. */
  readonly goalRuns = new Map<string, GoalRun>();
  /** The goal run last started, restored or continued here (学点新的 shows it). */
  lastRun: string | null = null;
  /**
   * The first page a chat diagnosis is writing, while the 助手 shows its conversation: that page opening (and being re-reported)
   * keeps the 助手 on the goal's conversation, where the run's 「第一页写好了」 link is. Any other note shown afterwards is
   * followed as usual (and ends the hold).
   */
  /** The EvoWiki page whose note is open (the last show); null: none. Sent with every message (MessageIn.page_id). */
  viewing: string | null = null;
  heldPage: string | null = null;
  /**
   * Conversations made with a stored session id that was never read (conv() makes the conversation without a page before
   * any show, e.g. right after a plugin reload): the next show or its history row reads it (it used to stay empty, and
   * its history row did nothing).
   */
  readonly unread = new WeakSet<Conversation>();
  readonly subs = new Set<() => void>();
  readonly abort = new AbortController();
  active: ActiveNote = { kind: "none" };
  /** A goal's first turn is running (startGoalChat): its run has no id yet, nothing may bring back the goal before it. */
  goalStarting = 0;
  /** The selection whose live chip he took off or already sent. */
  selectionDone: string | null = null;
  reviewTick = 0;
  /** A quote asked about another page than the open note (反馈 on a review card): the panel keeps that conversation
   *  while it re-reports this same note; opening any other note follows it again. */
  heldFrom: ActiveNote | null = null;
  /** 学点新的 · 开始 before the panel had reported any note: its first report (the note still open behind the 学点新的 tab,
   *  read when the 助手 tab opens) is held too, like heldFrom; any later, different note is followed again. */
  holdFirst = false;
  focusTick = 0;
  history: HistoryState = { open: false, q: "", status: "loading", items: [], error: "", notice: "", deleting: [] };
  forgetDialog: ForgetDialog | null = null;
  /** Restored questions with no answer yet: their user message id (a still running durable turn is followed again by it). */
  readonly unanswered = new WeakMap<Turn, string>();
  readonly writes = new Map<string, WriteOut>();
  /** Page ids whose status was read at least once (one read even when nothing is writing). */
  readonly written = new Set<string>();
  /** Pages a card made in this session: asked for until they have a run, then until the run ends. */
  readonly fresh = new Set<string>();
  /** Per goal draft card: its kept edits in flight, one after another, and how many edits were made (the newest wins). */
  /** Per rule card: its typed text waiting out the pause before it is kept on the row (`run` keeps it now). */
  readonly ruleTimers = new Map<string, { timer: number; run: () => void }>();
  readonly keeping = new Map<string, { chain: Promise<boolean>; seq: number; hash: string }>();

  /** The last catalog read successfully for this identity. */
  models: ModelsOut | null = null;
  modelsError: ModelsView["error"];
  modelsOpen = false;
  /** Only the newest models read / pick is applied. */
  modelsSeq = 0;
  modelsLoading = false;
  modelPicking = false;
  savedLast: string | null = null;

  readonly sessions = new Sessions(this);
  readonly historyList = new HistoryList(this);
  readonly composer = new Composer(this);
  readonly streamer = new TurnStreamer(this);
  readonly cards = new CardActions(this);
  readonly asks = new Asks(this);
  readonly writesPoll = new WritesPoller(this);
  readonly goals = new GoalRunner(this);
  readonly keptGoals = new KeptGoals(this);
  readonly drafts = new DraftSyncer(this);
  readonly modelPicker = new ModelPicker(this);

  constructor(readonly deps: AssistantDeps) {}

  subscribe(fn: () => void): () => void {
    this.subs.add(fn);
    return () => { this.subs.delete(fn); };
  }

  notify(): void {
    for (const fn of [...this.subs]) fn();
    this.writesPoll.schedulePoll();
  }

  dispose(): void {
    this.modelsSeq++;
    for (const { timer } of this.ruleTimers.values()) window.clearTimeout(timer);
    this.ruleTimers.clear();
    this.writesPoll.dispose();
    this.abort.abort();
    this.streamer.dispose();
    this.composer.dispose();
    for (const run of this.goalRuns.values()) run.dispose();
    this.goalRuns.clear();
    // the thumbnails' object URLs (composer cards and sent messages) hold their image Blobs until revoked
    if (typeof URL.revokeObjectURL === "function") for (const c of this.convs.values()) {
      for (const a of c.attachments) if (a.thumb !== undefined) URL.revokeObjectURL(a.thumb);
      for (const t of c.turns) for (const a of t.attachments) if (a.thumb !== undefined) URL.revokeObjectURL(a.thumb);
    }
    this.subs.clear();
  }
}
