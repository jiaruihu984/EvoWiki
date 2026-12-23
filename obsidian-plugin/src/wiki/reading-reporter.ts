/**
 * Reading time: counts the seconds a wiki page is actively read — its note is the active view, the
 * document is visible, the window has focus and the user did something (click, key, wheel, mouse move) in the last
 * IDLE_MS — and reports them in batches (FLUSH_MS, and on leaving the page / losing focus / closing), never per second.
 * Seconds are kept per page and local day; each entry is stamped with the last moment counted on that day, so the
 * server files it under the right day. A batch holds at most MAX_ENTRIES entries.
 * A batch that fails to send (network, 5xx, 408 / 429, or no answer within SEND_TIMEOUT_MS) is kept and resent with the
 * same batch id (the server counts a batch once); any other 4xx means the server will never take it: dropped. A batch
 * older than MAX_AGE_MS is dropped (the server would not count it). Nothing is sent while unconfigured, offline or in
 * the demo (the host's `canSend`).
 */
import { ApiError } from "../api/errors";
import type { ReadingEntry } from "./bot/bot-schema";
import { localDayKey } from "../ui/dates";

export const TICK_MS = 5_000;
export const FLUSH_MS = 60_000;
export const IDLE_MS = 90_000;
const MAX_ENTRY_S = 600;
export const MAX_ENTRIES = 200;
export const SEND_TIMEOUT_MS = 30_000;
const MAX_AGE_MS = 2 * 24 * 3600_000 - 3600_000;

interface ReadingEnv {
  now(): number;
  /** The wiki page whose note is the active view, or null. */
  currentPage(): string | null;
  /** Document visible and the window focused. */
  attentive(): boolean;
  canSend(): boolean;
  send(batchId: string, entries: ReadingEntry[]): Promise<unknown>;
  newBatchId(): string;
  /** Account scope key (server + user); null when unconfigured. Omit for single-account callers. */
  accountKey?(): string | null;
  /** Account generation bumped on every account switch (including A→B→A). Omit for single-account callers. */
  accountGen?(): string | number;
}

interface Batch { id: string; entries: ReadingEntry[]; madeAt: number }
interface Counted { page: string; ms: number; last: number }
interface AccountBucket {
  lastInput: number;
  lastTick: number | null;
  lastFlush: number;
  acc: Map<string, Counted>;     // `${page}|${local day}` -> ms not reported yet
  queue: Batch[];
  sending: boolean;
}

/** The counting key's day (in memory only: never stored or sent). */
const localDay = (t: number): string => localDayKey(new Date(t));
/** The server will never accept it: a 4xx other than 408 (timeout) / 429 (rate limit). */
const rejected = (e: unknown): boolean => e instanceof ApiError && e.status >= 400 && e.status < 500 && e.status !== 408 && e.status !== 429;

export class ReadingReporter {
  private readonly buckets = new Map<string, AccountBucket>();
  private activeKey: string | null = null;
  private activeGen: string | number | null = null;
  private switchGen = 0;

  constructor(private readonly env: ReadingEnv) {
    this.syncAccount(env.now());
  }

  private currentKey(): string | null {
    return this.env.accountKey ? this.env.accountKey() : "";
  }

  private currentGen(): string | number {
    return this.env.accountGen ? this.env.accountGen() : 0;
  }

  private bucket(key: string, now: number): AccountBucket {
    let b = this.buckets.get(key);
    if (b === undefined) {
      b = { lastInput: -Infinity, lastTick: null, lastFlush: now, acc: new Map(), queue: [], sending: false };
      this.buckets.set(key, b);
    }
    return b;
  }

  /** Detect account / generation transitions so pre-switch tick intervals are never credited to the new (or returning) account. */
  private syncAccount(now: number): AccountBucket | null {
    const key = this.currentKey();
    const gen = this.currentGen();
    const switched = key !== this.activeKey || gen !== this.activeGen;
    if (switched) {
      this.switchGen++;
      this.activeKey = key;
      this.activeGen = gen;
    }
    if (key === null) return null;
    const b = this.bucket(key, now);
    if (switched) {
      b.lastTick = null;
      b.lastInput = -Infinity;
    }
    return b;
  }

  /** A click / key / wheel / mouse move. */
  activity(): void {
    const now = this.env.now();
    const b = this.syncAccount(now);
    if (b !== null) b.lastInput = now;
  }

  /** Every TICK_MS: count the time since the last tick for the page being read (at most two ticks' worth). */
  tick(): void {
    const now = this.env.now();
    const b = this.syncAccount(now);
    if (b === null) return;
    const prev = b.lastTick;
    b.lastTick = now;
    if (prev !== null) {
      const page = this.env.currentPage();
      if (page !== null && this.env.attentive() && now - b.lastInput <= IDLE_MS) {
        const dt = Math.min(now - prev, 2 * TICK_MS);
        if (dt > 0) {
          const key = `${page}|${localDay(now)}`;
          const c = b.acc.get(key) ?? { page, ms: 0, last: now };
          b.acc.set(key, { page, ms: c.ms + dt, last: now });
        }
      }
    }
    if (now - b.lastFlush >= FLUSH_MS) void this.flush();
  }

  /** Turns what was counted into batches (whole seconds; the rest stays counted). */
  private batch(b: AccountBucket, now: number): void {
    const entries: ReadingEntry[] = [];
    for (const [key, c] of b.acc) {
      let s = Math.floor(c.ms / 1000);
      const at = new Date(c.last).toISOString();
      while (s > 0) { const part = Math.min(s, MAX_ENTRY_S); entries.push({ page_id: c.page, seconds: part, at }); s -= part; }
      const rest = c.ms % 1000;
      if (rest > 0) b.acc.set(key, { ...c, ms: rest }); else b.acc.delete(key);
    }
    for (let i = 0; i < entries.length; i += MAX_ENTRIES) {
      b.queue.push({ id: this.env.newBatchId(), entries: entries.slice(i, i + MAX_ENTRIES), madeAt: now });
    }
  }

  /** Sends what was counted (the batches that failed first). Safe to call any time; one send at a time per account. */
  async flush(): Promise<void> {
    const now = this.env.now();
    const b = this.syncAccount(now);
    const key = this.activeKey;
    const gen = this.activeGen;
    const sw = this.switchGen;
    if (b === null || key === null) return;
    b.lastFlush = now;
    if (b.sending || !this.env.canSend()) return;
    b.queue = b.queue.filter((item) => now - item.madeAt <= MAX_AGE_MS);
    this.batch(b, now);
    if (b.queue.length === 0) return;
    b.sending = true;
    try {
      while (b.queue.length > 0) {
        this.syncAccount(this.env.now());
        if (this.activeKey !== key || this.activeGen !== gen || this.switchGen !== sw || !this.env.canSend()) return;
        const item = b.queue[0]!;
        try {
          await this.sendOnce(item);
        } catch (e) {
          if (!rejected(e)) return;           // kept: the next flush resends the same batch id
        }
        b.queue.shift();                      // sent, or refused for good
      }
    } finally {
      b.sending = false;
    }
  }

  private sendOnce(b: Batch): Promise<unknown> {
    let timer: number | undefined;
    const timeout = new Promise<never>((_, reject) => { timer = window.setTimeout(() => reject(new Error("timeout")), SEND_TIMEOUT_MS); });
    return Promise.race([this.env.send(b.id, b.entries), timeout]).finally(() => window.clearTimeout(timer));
  }

  /** For tests: what waits to be sent for the currently active account. */
  get unsent(): { queue: Batch[]; counted: Map<string, number> } {
    const key = this.currentKey();
    const b = key === null ? undefined : this.buckets.get(key);
    const counted = new Map<string, number>();
    if (b) for (const c of b.acc.values()) counted.set(c.page, (counted.get(c.page) ?? 0) + c.ms);
    return { queue: b ? b.queue.map((x) => ({ ...x })) : [], counted };
  }
}
