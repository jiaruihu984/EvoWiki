/** The assistant controller's public types: a conversation, the state the panels draw, the ports it is given. */
import type { AssistantApi } from "../client";
import type { ForgetPendingOut, ModelOut, SessionRecapOut, SessionSummaryOut } from "../types";
import type { ForgetDialog } from "../forget";
import type { ActiveNote, AssistantSessionStore, ConvTarget, Identity } from "../session-store";
import type { Quote, Turn } from "../turn";
import type { AttachmentPort, DraftAttachment } from "../attachments";
import type { DraftDecisions } from "../../wiki/revise/decisions";
import type { FirstPage } from "../goal-run";
import type { GoalApi } from "../../wiki/learn/goal-api";
import type { WriteOut } from "../../wiki/schema";
import type { WritesFeed } from "../../wiki/writes-watcher";

export interface Conversation {
  key: string; target: ConvTarget; sessionId: string | null; turns: Turn[];
  draft: string; quote: Quote | null; busy: boolean;
  /** The quote is his selection in the note right now (follows it, goes when it goes); not set for one he asked for from the menu. */
  quoteLive?: boolean;
  /** 标记为不会 left this in the composer; sent as it is, it is sent as intent reteach_section. */
  reteachDraft?: string;
  /** Settles when the running turn ends (`busy`). */
  running?: Promise<void>;
  /** He stopped the turn and the server has not ended it yet: the composer is free (`busy` false), a message sent now waits for this. */
  ending?: Promise<void> | null;
  /** The composer's attachments (they go with the next message; a new conversation keeps them, as the draft). */
  attachments: DraftAttachment[];
  restore: "none" | "loading" | "failed" | "gone"; recap: SessionRecapOut | null;
}
/**
 * The 历史对话 list (shared by every panel). `status` is loading until the first answer for the current `q`; an error is
 * shown as an error (never as an empty list). `notice` is a failed resume: the current conversation is kept.
 */
export interface HistoryState {
  open: boolean; q: string; status: "loading" | "ready" | "error"; items: SessionSummaryOut[]; error: string; notice: string;
  /** The conversations being deleted (client.ts forgetRequests; they are not in `items`): 「删除中」 rows, never opened.
   *  `title` / `at`: the row's title and last activity when it was last listed here ("" / the request time since a reload). */
  deleting: (ForgetPendingOut & { title: string; at: string })[];
}
export interface AssistantState {
  configured: boolean; active: ActiveNote; conv: Conversation | null; focusTick: number; history: HistoryState;
  /** Moves with 今天's review round: the chat's review card is drawn again. */
  reviewTick?: number;
  /** The composer takes files (an attachments port is wired). */
  canAttach: boolean;
  /** Where the pages of the shown cards are being written (GET /wiki/writes); the renderer paints the status in place. */
  writes: ReadonlyMap<string, WriteOut>;
  /** The pages whose writing status was read and need no further asking: one in it with no entry in `writes` has no run (finished earlier). */
  written?: ReadonlySet<string>;
  /** The composer's model picker: the server's models and the current one; `open` = its menu shows. Absent / null: no picker. */
  models?: ModelsView | null;
  /** The composer offers 停止: a first page this chat asked for is being written (and can be stopped). */
  canStop?: boolean;
  /** 删除对话's dialog (one at a time); null: closed. */
  forget?: ForgetDialog | null;
}
export interface ModelsView {
  list: readonly ModelOut[]; current: string | null; reasoning: string | null; open: boolean; pending?: boolean;
  error?: "offline" | "failed";
}

export interface AssistantDeps {
  api: AssistantApi; store: AssistantSessionStore; identity: () => Identity; newId: () => string;
  /** Current account generation (bumped on every identity switch / unload), rejecting stale async completions even after A→B→A. */
  accountGen?: () => number;
  /** Called once per accepted proposal with the edited page and the section ids written (E3b wires its note sync). */
  pageEdited?: (pageId: string, applied: string[]) => void;
  /** Before a card changes a page: what he typed in its note and the server has not seen goes up first (false: it could not). */
  handEditFirst?: (pageId: string) => Promise<boolean>;
  /** Synchronized page and section version fingerprints after hand-edit sync (sent as optimistic-concurrency guards on visual insert). */
  pageVersions?: (pageId: string, sectionId: string | null) =>
    Promise<{ pageVersion?: string | null; sectionVersion?: string | null } | null>
    | { pageVersion?: string | null; sectionVersion?: string | null }
    | null;
  /** Chat attachments (upload / progress); without it the composer takes no files. */
  attachments?: AttachmentPort;
  /** A citation in an answer: the original at its PDF page (main.ts: the wiki's 资料). */
  openCitation?: (sourceId: string, page: number) => Promise<"opened" | "gone" | "failed">;
  /** A card's 确认 / 取消 / 撤销 changed a ledger row: 个性化 re-reads it (main.ts wires the wiki controller's reload). */
  ledgerChanged?: () => void;
  /** A confirmed forget finished: reconcile queued evidence against current server visibility. */
  memoryForgotten?: () => void;
  /**
   * An in-page draft's 确认替换 / 取消 is one decision with the page's bar (wiki/revise/decisions.ts): the card claims it
   * there, and follows a decision the bar made (busy, 请重试, decided) at once.
   */
  decisions?: DraftDecisions;
  /** A turn ended: what it wrote about the learner shows in the profile note 「我」 (main.ts wires its sync). */
  turnDone?: () => void;
  /** The wait between resumes of a broken stream (tests); default setTimeout. */
  sleep?: (ms: number) => Promise<void>;
  /**
   * A goal confirmed in the chat goes on in the chat (goal-run.ts): the big-goal routes and 学点新的's 生成第一页. Absent: the
   * chat shows no diagnosis (a goal started from 学点新的's 开始 is driven there either way).
   */
  /**
   * 查看详情's destinations (main.ts): a page (at a section), a goal's run in 学点新的, 个性化 · 管理偏好. Absent: 查看详情 falls
   * back to the action's row in 个性化 · 活动记录.
   */
  results?: { openPage(pageId: string, sectionId: string | null, blockId?: string | null): void; openGoal(actionId: string, mapId: string | null): void; openRules(): void; openMemory?(slug: string): void; openReview(pageId: string | null): void };
  goals?: {
    api: () => GoalApi;
    /** 学点新的's 生成第一页; `onPage`: the page's id once known, before its note opens. */
    writeFirstPage: (target: FirstPage, onPage?: (pageId: string) => void) => Promise<void>;
    pageFromGoal?: (pageId: string, mapId: string) => void;
    /**
     * The goals run here (key: the goal_new row's id; value: its draft / map and title): a reloaded chat rebuilds only
     * these, where GET /wiki/progress has them. Absent: nothing comes back after a reload.
     */
    kept?: AssistantSessionStore;
    /** The goal 学点新的 showed last (its goal_new row): after a reload it comes back. */
    lastGoal?: { load(): string | null; save(actionId: string): void };
    /** A chat goal run changed (its goal made, a round, a block entered, a page started or written): 今天 reads GET /wiki/progress again. */
    changed?: () => void;
    /** A new goal was confirmed, with the original submitted topic before intake summarized it. */
    created?: (topic: string) => void;
    /** The page last stopped / 重新写 (main.ts). */
    stoppedWrite?: () => string | null; restartWrite?: (pageId: string) => Promise<void>;
    /** 停止 on the chat's writing card: page `pageId` stopped (the wiki controller's stream, else its server run). */
    stopPage?: (pageId: string) => Promise<boolean>;
    /** A block he asked for is diagnosed in the chat: the 助手 tab comes up; `other`: an earlier block's diagnosis comes first. */
    showDiagnosis?: (other: boolean) => void;
  };
  /**
   * The wiki's writes watcher: the cards' pages (and a goal run's writing card) are read on its clock, from its read of the
   * live writes while it holds them. Absent: their writing status is not followed.
   */
  writes?: WritesFeed;
}
