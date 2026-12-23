/** The assistant controller's constants and pure helpers (the class is in index.ts, its methods in this folder). */
import { ApiError } from "../../api/errors";
import { type ActiveNote, type ConvTarget } from "../session-store";
import { classifyError, type Quote, type Turn } from "../turn";
import { FORGET_COPY } from "../copy";
import { type MessageIn } from "../types";


export interface KeptRun { draftId: string | null; mapId: string | null; sessionId?: string | null; target?: ConvTarget }

/** A material read in 学点新的, sent with its goal to the chat. */
export interface GoalMaterial { sourceId: string; title: string; kind: string; pages: number | null }

/** 待确认的记忆 · 处理's message (its text is the chat's title; the chat shows no bubble for it). */
/** Typed in the chat while its diagnosis waits for an answer, these skip it as the card's 「跳过，直接开始」 does. */
export const GOAL_SKIP_WORDS = ["跳过", "直接开始", "跳过，直接开始", "跳过,直接开始", "跳过直接开始", "skip", "start now", "skip and start", "skip, start now"];
/** The typed message, as GOAL_SKIP_WORDS lists it: trimmed, one trailing 。/！/!/. dropped. */
export const isGoalSkip = (text: string): boolean => GOAL_SKIP_WORDS.includes(text.trim().replace(/[。！!.]$/, "").trim().toLowerCase());
/** While a visible card's page is queued / writing, its write is read this often (ms). */
export const WRITES_POLL_MS = 1100;
export const UNWRITTEN_POLL_MS = 10_000;
/** After a failed read of /wiki/writes the next try comes this late (ms). */
export const WRITES_RETRY_MS = 5000;
export const STOP_RETRY_MS = 300;
/** A stop the server answers 404 (its turn has not started, or is already over there) is asked this many times more. */
export const STOP_404_RETRIES = 5;
/** A broken stream is resumed again after each of these waits (ms; about 60 s in all: a backend restart takes that long to be back). */
export const RESUME_WAITS_MS: readonly number[] = [1000, 2000, 4000, 8000, 15000, 15000, 15000];
/** A page a card just made may have no run for a moment (the request is queued after the commit): it is asked for this many times. */
export const WRITES_MISSES = 10;

/**
 * The MessageIn for a turn: the question, plus the quote only if the user attached one to this send, plus its attachments,
 * plus `pageId` (the EvoWiki page whose note is open as he sends, in any conversation: 「这页」 is that page).
 */
function selectionOf(q: Quote): NonNullable<MessageIn["selection"]> {
  return { kind: q.kind ?? "text", text: q.text, ...(q.heading ? { heading: q.heading } : {}), ...(q.artifactId ? { artifact_id: q.artifactId } : {}) };
}

export function messageBody(turn: Turn, pageId: string | null): MessageIn {
  const quote = turn.quote;
  const body: MessageIn = !quote ? { message_id: turn.messageId, text: turn.question }
    : { message_id: turn.messageId, text: turn.question, selection: selectionOf(quote) };
  if (pageId !== null) body.page_id = pageId;
  if (turn.attachments.length > 0) body.attachments = turn.attachments.map((a) => a.sourceId);
  // 开始's goal: the server runs new_goal with it itself (no model decides whether to)
  if (turn.learn) { body.intent = "learn_goal"; body.goal = turn.learn.goal; }
  if (turn.diagnose) { body.intent = "diagnose"; body.draft_id = turn.diagnose; }
  if (turn.reteach) body.intent = "reteach_section";
  // the 摸底 grid: his marks answer the waiting ask_rough (the text is his readable line)
  if (turn.replyData) body.reply_data = turn.replyData;
  return body;
}

/** A file's bytes (Blob.arrayBuffer where there is one; FileReader otherwise, e.g. older DOM shims). */
export function bytesOf(f: Blob): Promise<ArrayBuffer> {
  if (typeof f.arrayBuffer === "function") return f.arrayBuffer();
  return new Promise((ok, fail) => {
    const r = new FileReader();
    r.onload = () => { ok(r.result as ArrayBuffer); };
    r.onerror = () => { fail(r.error ?? new Error("could not read the file")); };
    r.readAsArrayBuffer(f);
  });
}

/** One attachment, and all of a message's, may not be bigger than this (the vault copy and the providers' request limits). */
export const MAX_FILE_BYTES = 50 * 1024 * 1024;
export const MAX_TOTAL_BYTES = 50 * 1024 * 1024;
/** An object URL for an image's thumbnail (none where the environment has no object URLs). */
export const thumbOf = (f: File): string | undefined =>
  (f.type.startsWith("image/") && typeof URL.createObjectURL === "function" ? URL.createObjectURL(f) : undefined);

/** Text that does not fit in one message, as a plain-text attachment (the server reads .txt whole). */
export const textFile = (text: string, name: string): File => new File([text], name, { type: "text/plain" });

/** The ledger kind of 「这个我早会了」, and the quiz id prefix of its one confirm question (not a chat quiz). */
export const KNOWN_KIND = "node_known";
export const KNOWN_QUIZ = "known:";

/** The id prefix of the server's 「更早的 N 轮对话已省略」 notice (conversation/session.py fold): a notice, not an answer. */
export const OMIT_PREFIX = "omit_";

export const FREE: ConvTarget = { kind: "free" };
/** How far back a goal kept without its session is looked for (once: then it is kept). */
export const RUN_SEARCH_SESSIONS = 30;
/** The id of a run of a goal started elsewhere (another vault, an earlier install), by its map: it has no chat card. */
export const ELSEWHERE_RUN = "map:";
/**
 * The conversation an active note has: its own (note / page), else the one without a page (no note, or a plain note that
 * is linked to no concept: chat always works).
 */
export const targetOf = (a: ActiveNote): ConvTarget => (a.kind === "page" || a.kind === "note" ? a : FREE);
export const sameActive = (a: ActiveNote, b: ActiveNote): boolean => JSON.stringify(a) === JSON.stringify(b);

/** The note's typed text could not go up, so a card must not touch its page. */
export class HandEditBlocked extends Error {}

/** How long a rule's text rests before it is kept on its row. */
export const DRAFT_DEBOUNCE_MS = 600;

/** Why a forget call failed, as what to do: the server's own sentence on a 503 (「未能完成删除，请重试」), else
 *  `fallback` (offline: check the connection). */
export function forgetReason(e: unknown, fallback: string): string {
  if (e instanceof ApiError && e.status === 503 && e.detail.trim() !== "") return e.detail.trim();
  if (classifyError(e, "restore").kind === "offline") return FORGET_COPY.offline;
  return fallback;
}
