/** LearnView's constants and pure helpers (the view is learn-view.ts, its parts learn-view-*.ts). */
import { ApiError, OfflineError } from "../../api/errors";
import { type Scene } from "../graph/scene";
import { errorText } from "../format";
import type { BlockOut } from "../schema";
import { SourceBlocked, SourceRefused } from "../sources/sources-controller";
import { type Attached, type TocRow } from "./attach";
import { LEARN_COPY } from "./copy";
import { learnErrorText } from "./learn-flow";


/** The most one file may be (the sources page and the chat say the same). */
export const MAX_UPLOAD_BYTES = 50 * 1024 * 1024;

/** The material on the goal card: `id` is "" until the upload answers. Answers for a card no longer shown are dropped. */
export interface MatCard { a: Attached; stop: (() => void) | null; open: boolean; toc: TocRow[] | null; edit: number; editSeq: number }

/** 目录 rows are indented this much per level (the demo's r.lv * 16). */
export const TOC_INDENT_PX = 16;

export const NO_K: Scene = { order: [], nodes: new Map(), names: new Map(), l1: [], l2: [] };

/** The picture's least height stacked over the list, and what each group of it needs. */

/** How long after 开始学习 the path is read again for the page the run starts. */
export const ENTERED_WATCH_MS = 20_000;

/** A block's tag as GET /wiki/progress has it: 学习中 · a / n 页, 评估中, 已展开 (parts shown, none picked); "" otherwise. */
export function blockTag(b: BlockOut | undefined): string {
  if (b?.state === "learning") return LEARN_COPY.blockLearning(b.pages_done, b.pages_total);
  if (b?.state === "diagnosing") return LEARN_COPY.blockDiagnosing;
  if (b?.state === "choosing") return LEARN_COPY.blockChoosing;
  return "";
}

/** 「正在把「X」分成几大块…」: the goal without its 我要学 / 我想学 lead-in (app.js names the topic, not the sentence). */
export function goalTopic(goal: string): string {
  const t = goal.trim().replace(/^(我(要|想)学(习)?|想学|学)\s*/, "").trim();
  return t !== "" ? t : goal.trim();
}

/** A failed 目录 read / edit: the server's own line for 409 / 422, a blocked write's reason, else the shared wiki line. */
export function tocErrorText(e: unknown): string {
  if (e instanceof SourceBlocked) return e.message;
  if (e instanceof ApiError || e instanceof OfflineError) return learnErrorText(e, "edit");
  return errorText(e);
}

/**
 * A failed 上传附件: 「无法打开该文件」 only when the file itself was refused; a write that could not be tried now (not set
 * up, offline, a write running, the server busy) says the plugin's own line for that state; anything else the shared one.
 */
export function attachErrorText(e: unknown): string {
  if (e instanceof SourceRefused) return e.message !== "" ? e.message : LEARN_COPY.attachFailed;
  if (e instanceof SourceBlocked) return e.message;
  return errorText(e);
}
