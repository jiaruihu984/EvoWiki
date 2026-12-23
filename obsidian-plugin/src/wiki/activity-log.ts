/**
 * 个性化 · 活动记录: every shown change (bot/change-rows.ts, waits left out: they wait on their page) and the Bot's
 * activity, newest first, by local day (今天 / 昨天 / 更早); a code change waiting for review goes first.
 */
import { BOT_KIND } from "./bot/bot-copy";
import type { ActionOut, ActivityOut } from "./bot/bot-schema";
import { changeRows } from "./bot/change-rows";
import type { RsiCard } from "./rsi-changes";
import type { WikiState } from "./state";
import { dayDiff, parseWhen } from "../ui/dates";

export type Day = "today" | "yesterday" | "older";
export type ActivityItem =
  | { type: "change"; key: string; card: RsiCard; action: ActionOut | null; at: string }
  | { type: "wait"; key: string; action: ActionOut; at: string }
  | { type: "run"; key: string; run: ActivityOut; at: string };

const RSI_KINDS = new Set(["rsi_method", "rsi_patch"]);

export function dayOf(at: string, now: Date): Day {
  const d = parseWhen(at);
  if (d === null) return "older";
  const n = dayDiff(d, now);
  return n === 0 ? "today" : n === 1 ? "yesterday" : "older";
}

/** The Bot's rows 活动记录 lists (the kinds it has words for; a skipped run never). */
function shownRuns(s: WikiState): ActivityOut[] {
  return s.bot.recent.kind === "ready" ? s.bot.recent.value.filter((r) => BOT_KIND[r.kind] !== undefined && r.result !== "skipped") : [];
}

export const runKey = (r: ActivityOut): string => `run:${r.trigger_id ?? r.run_id ?? r.write?.page_id ?? r.at}`;

/**
 * `review`: code changes waiting for the learner's review (采用 / 不要), newest first. `items`: everything else, newest first.
 * A page written by the Bot is its activity row (the ledger's change row of the same write is not listed twice).
 */
export function activityItems(s: WikiState): { review: ActivityItem[]; items: ActivityItem[] } {
  const runs = shownRuns(s);
  const writes = new Set(runs.flatMap((r) => (r.write?.action_id != null ? [r.write.action_id] : [])));
  const review: ActivityItem[] = [];
  const items: ActivityItem[] = [];
  for (const row of changeRows(s)) {
    if (row.type === "wait") {
      if (RSI_KINDS.has(row.action.kind)) review.push({ type: "wait", key: row.key, action: row.action, at: row.action.created_at });
      continue;
    }
    if (writes.has(row.card.change.patch_id)) continue;
    const it: ActivityItem = { type: "change", key: row.key, card: row.card, action: row.action, at: row.card.change.at };
    (row.card.state === "review" ? review : items).push(it);
  }
  for (const run of runs) items.push({ type: "run", key: runKey(run), run, at: run.at });
  const t = (x: ActivityItem): number => parseWhen(x.at)?.getTime() ?? 0;
  items.sort((a, b) => t(b) - t(a));
  return { review, items };
}

/** The local day of the row a key names (null: not listed), so 查看 can open 更早 first when it is there. */
export function dayOfKey(s: WikiState, key: string, now: Date): Day | null {
  const { review, items } = activityItems(s);
  if (review.some((x) => x.key === key)) return "today";
  const it = items.find((x) => x.key === key);
  return it === undefined ? null : dayOf(it.at, now);
}
