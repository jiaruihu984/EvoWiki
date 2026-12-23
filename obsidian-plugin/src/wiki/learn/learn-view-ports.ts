/** What LearnView reads and calls (main.ts binds these), and its shared types. */
import type { RoughMark } from "../../generated/assistant";
import { type GraphSource } from "../graph/store";
import type { ProgressOut, SectionEditIn, SourceDetail, SourceOut } from "../schema";
import { type SourceUpdate } from "../sources/sources-controller";
import { LEARN_COPY } from "./copy";
import { type StreamProgress } from "./page-progress";
import type { GoalApi } from "./goal-api";
import type { GoalChatRow, PendingGoal } from "../../assistant/goal-chat";
import type { GoalRun } from "../../assistant/goal-run";
import { type ChatStart } from "./learn-flow";


export type { RoughMark };

/** A block row's state (its dot and word): 掌握 / 熟悉 / 不会 / 正在问 / 还没问. */
export type BlockState = keyof typeof LEARN_COPY.stateWord;

export interface LearnHost {
  /** The goal API a fresh flow runs on (read per flow). */
  api(): GoalApi;
  /** Obsidian's `css-change` (theme switched): returns the unsubscribe. */
  onCssChange(fn: () => void): () => void;
  /** 生成第一页 on the live API: the wiki controller writes the page (POST paths/{id}/next + organize) and opens it. */
  writeFirstPage?(t: { pathId: string | null; pageId: string | null; title: string; goal: string; key?: string }, onPage?: (pageId: string) => void): Promise<void>;
  /** Opens a written wiki page (读懂这一篇: a unit read already, a 先补 chip's page). Absent: writeFirstPage opens it. */
  openPage?(pageId: string): void;
  /**
   * The wiki controller's page writes as they stream (outline, each section done, the end): the page cards fill with them.
   * Returns the remover. Absent: only GET /wiki/writes (runs written in the background) fills them.
   */
  writeProgress?(fn: (p: StreamProgress) => void): () => void;
  /** The page about to open comes from this goal (its note on the page). */
  pageFromGoal?(pageId: string, mapId: string): void;
  /** Opens a page (a page card's title once something of it is written). Absent: the titles are plain text. */
  openPage?(pageId: string): void;
  /**
   * GET /wiki/progress as the wiki last read it (null before it lands): the 学习路径 rows mark the blocks begun (学习中 ·
   * a / n 页, 评估中) and done (已学完). `onProgress`: told when a new read lands. Absent: no marks.
   */
  progress?(): ProgressOut | null;
  onProgress?(fn: () => void): () => void;
  /** Why nothing can be sent now (offline, not set up), or null: 开始 says it at once. */
  blocked?(): string | null;
  /** The node graph (GET /wiki/graph, as 知识图谱 reads it): the existing map the goal grows out of. Absent: none. */
  graph?(): GraphSource;
  /** Whether the wiki is set up (an unset plugin reads nothing). Absent: yes. */
  configured?(): boolean;
  /** A page got a new title: its note follows. Absent: no note here (the fixture). */
  pageRenamed?(pageId: string): void;
  /** 上传附件: 参数 · 资料's upload and its source routes. Absent: no 上传附件 on the goal card. */
  sources?: LearnSources;
  /**
   * The 助手 (chat-first blocks): 开始 sends the goal there in a new conversation (the 助手 tab opens) and the view follows
   * that conversation's goal_new rows. Absent: 开始 says 未连接到助手 (a goal is made only in the chat).
   */
  assistant?: LearnAssistant;
}

/** What 开始 needs from the assistant (main.ts: the AssistantController). */
export interface LearnAssistant {
  /**
   * Opens the 助手 tab and sends `text` as the first message of a new conversation, carrying `learn` (the server runs
   * new_goal with it; null: it could not).
   */
  start(text: string, learn: { goal: string; background: string },
    materials?: readonly { sourceId: string; title: string; kind: string; pages: number | null }[]): ChatStart | null;
  /** Every goal_new row the chat shows or changes; returns the unsubscribe. */
  onGoalRow(fn: (row: GoalChatRow) => void): () => void;
  /**
   * The goal the chat drives (one flow: its diagnosis, the blocks entered, the pages written are all in the 助手): the run of
   * the goal_new row `actionId`, else the current one (the last started here, or restored after a reload). Null: none.
   */
  run(actionId?: string): LearnRun | null;
  /** After a reload (no current run): the goal GET /wiki/progress says the learner is on, restored there. Null: none. */
  resume?(): Promise<LearnRun | null>;
  /** Restore a specific saved goal from the server, without starting a new goal or writing a page. */
  openGoal?(mapId: string): Promise<LearnRun | null>;
  /** The saved goal conversation's unconfirmed proposal, before a GoalRun exists. */
  pending?(): Promise<PendingGoal | null>;
  showGoal?(actionId: string): void;
  /**
   * The waiting goal_new draft's rows, edited from 学点新的's list (the same calls the chat card made: each edit kept on
   * the row with POST …/draft), and its 确认 / 取消. Absent: the list is read-only and has no 确认.
   */
  draft?: LearnDraftOps;
  /** Where the chat's diagnosis is (the 摸底 grid's taps, the block being asked), or null; `onDiag` tells of changes. */
  diag?(): LearnDiag | null;
  onDiag?(fn: () => void): () => void;
}

/** A goal_new draft's rows, by its row id (AssistantController's moveDraft / removeDraft / addDraft / renameDraft / …). */
export interface LearnDraftOps {
  move(actionId: string, from: number, to: number): void;
  remove(actionId: string, k: number): void;
  add(actionId: string, title: string): void;
  rename(actionId: string, k: number, title: string): void;
  confirm(actionId: string): Promise<void>;
  cancel(actionId: string): Promise<void>;
}

/** The chat's diagnosis as 学点新的 shows it: the block whose question is open (正在问), the 摸底 grid's taps not yet sent. */
/** `open`: the grid still takes taps (they show over the map); sent, a mark shows only where the map has no band yet. */
export interface LearnDiag { asking: string | null; marks: Readonly<Record<string, RoughMark>>; open?: boolean }

/** A goal driven in the chat (assistant goal-run.ts): 学点新的 shows its flow and asks it to enter a block. */
export type LearnRun = Pick<GoalRun, "actionId" | "flow" | "enterBlock" | "view">;

/** What the goal card's material needs (main.ts: the wiki controller's SourcesController; one upload path for both). */
export interface LearnSources {
  /**
   * Uploads one file from the computer and saves its original under `<notes>/资料/`. Rejects with SourceRefused (the file
   * itself) or SourceBlocked (the plugin's line for a state: offline, not set up, busy …).
   */
  upload(file: File): Promise<SourceOut>;
  /** Follows the source being read; returns stop. */
  follow(id: string, onUpdate: (u: SourceUpdate) => void): () => void;
  /** The source with its sections (the 目录). */
  detail(id: string): Promise<SourceDetail>;
  /** PATCH …/sections: rename / relevel; answers the source with its sections. */
  editSections(id: string, edits: SectionEditIn[]): Promise<SourceDetail>;
}
