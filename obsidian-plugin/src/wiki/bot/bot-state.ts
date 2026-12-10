/** The Bot's slot of the wiki sidebar state (WikiState.bot). Pure data; BotController owns every transition. */
import type { ActionOut, ActivityOut, BotSettings, SuggestionOut, WhyOut } from "./bot-schema";
import type { WriteOut } from "../schema";
import type { Load } from "../state";

export interface BotSlot {
  /** placement=today, bot_failing filtered out. */
  today: Load<SuggestionOut[]>;
  /** By page id, kind chat only. */
  chips: Record<string, SuggestionOut[]>;
  /** Every status, newest first. */
  actions: Load<ActionOut[]>;
  recent: Load<ActivityOut[]>;
  /** By page id: where the writes of the 最近做了什么 rows are (GET /wiki/writes). A running write is painted in place; this object is replaced only when a write starts, ends or changes state. */
  writes: Record<string, WriteOut>;
  /** By trigger id (or "s:" + suggestion id); the open rows are `whyOpen`. */
  why: Record<string, Load<WhyOut>>;
  whyOpen: string[];
  settings: Load<BotSettings>;
  /** Cards hidden locally after 开始 / 不感兴趣 until the next list read drops them. */
  hidden: string[];
  /** The local review card is cooling down after 减少提醒 (the server's answer, GET /wiki/bot/review-reminder). */
  reviewHidden: boolean;
  /** The review_due suggestion linked to the local review card when 开始 was pressed (it is no longer listed once accepted); `done` goes to it. */
  reviewLinked: string | null;
  /** The review round just finished: the completion card (app.js TODAY.celebrate). null = none. */
  celebrate: { n: number; ok: number; at: number } | null;
  /** app.js BOT.allDoneSeen: the 学习任务全部完成 check has drawn once. */
  allDoneSeen: boolean;
  /** 更新这 N 页 batches by suggestion id: the card stays (the list drops an accepted one) until every draft is decided. */
  revise: Record<string, ReviseBatch>;
}
export interface ReviseBatch { suggestion: SuggestionOut; actionIds: string[]; loaded: boolean }
/**
 * After the first successful ledger read, only rows still present count towards progress.
 * Failed proposals stay open for retry or dismissal.
 */
export function reviseProgress(b: Pick<ReviseBatch, "actionIds" | "loaded">, acts: readonly ActionOut[]) {
  const rows = b.actionIds.flatMap((id) => acts.find((a) => a.action_id === id) ?? []);
  const pending = rows.filter((a) => a.status === "proposed");
  const writing = pending.filter((a) => a.revise?.state === "writing");
  const failed = pending.filter((a) => a.revise?.state === "failed");
  const waiting = pending.filter((a) => a.revise?.state === "ready");
  const total = b.loaded ? rows.length : b.actionIds.length;
  const done = b.loaded ? total - writing.length : 0;
  return { total, done, waits: waiting.length, writing, failed, open: !b.loaded || pending.length > 0, firstWait: waiting[0]?.action_id };
}

export function pendingBotDraft(a: ActionOut): boolean {
  return a.kind === "page_revise" && a.source === "bot" && a.status === "proposed" && a.revise != null;
}

/** The Bot's unresolved drafts no batch of this run knows (e.g. the plugin was reloaded). */
export function orphanRevises(acts: readonly ActionOut[], batches: Readonly<Record<string, ReviseBatch>>): ActionOut[] {
  const known = new Set(Object.values(batches).flatMap((b) => b.actionIds));
  return acts.filter((a) => pendingBotDraft(a) && !known.has(a.action_id));
}

export const INITIAL_BOT: BotSlot = {
  today: { kind: "idle" }, chips: {}, actions: { kind: "idle" }, recent: { kind: "idle" }, writes: {},
  why: {}, whyOpen: [], settings: { kind: "idle" }, hidden: [], reviewHidden: false, reviewLinked: null, celebrate: null, allDoneSeen: false, revise: {},
};
