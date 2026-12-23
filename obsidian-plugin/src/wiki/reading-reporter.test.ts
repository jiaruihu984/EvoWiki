import { afterEach, describe, expect, it, vi } from "vitest";
import { ApiError } from "../api/errors";
import { WorkspaceEvents } from "../bootstrap/events";
import { HttpWikiClient } from "./api";
import type { ReadingEntry } from "./bot/bot-schema";
import { Blocks } from "./controller/blocks";
import { FLUSH_MS, IDLE_MS, MAX_ENTRIES, ReadingReporter, SEND_TIMEOUT_MS, TICK_MS } from "./reading-reporter";

afterEach(() => { vi.restoreAllMocks(); vi.unstubAllGlobals(); vi.useRealTimers(); });

function make(o: { page?: string | null; attentive?: boolean; canSend?: boolean; start?: number } = {}) {
  let t = o.start ?? new Date(2026, 9, 15, 12, 0).getTime();
  const env = {
    page: o.page === undefined ? "pg_1" : o.page, attentive: o.attentive ?? true, canSend: o.canSend ?? true,
    fail: null as Error | null, hang: false, sent: [] as { id: string; entries: ReadingEntry[] }[], n: 0,
  };
  const r = new ReadingReporter({
    now: () => t, currentPage: () => env.page, attentive: () => env.attentive, canSend: () => env.canSend,
    send: (id, entries) => {
      if (env.hang) return new Promise(() => undefined);
      if (env.fail) return Promise.reject(env.fail);
      env.sent.push({ id, entries }); return Promise.resolve();
    },
    newBatchId: () => `b-${++env.n}`,
  });
  const advance = (ms: number, act = true): void => {
    for (let k = 0; k < ms / TICK_MS; k++) { t += TICK_MS; if (act) r.activity(); r.tick(); }
  };
  return { r, env, advance, at: () => t };
}
const flush = async (): Promise<void> => { for (let i = 0; i < 5; i++) await Promise.resolve(); };
const total = (sent: { entries: ReadingEntry[] }[]): number => sent.flatMap((b) => b.entries).reduce((s, e) => s + e.seconds, 0);

describe("ReadingReporter", () => {
  it("counts only while a wiki page is active, attentive and recently used; batches every minute", async () => {
    const m = make();
    m.r.tick();
    m.advance(FLUSH_MS);
    await flush();
    expect(m.env.sent).toHaveLength(1);
    expect(m.env.sent[0]!.entries.map((e) => [e.page_id, e.seconds])).toEqual([["pg_1", 60]]);
  });

  it("stops counting after the idle cutoff, without focus, or off a wiki page", async () => {
    const m = make();
    m.r.tick(); m.r.activity();
    m.advance(IDLE_MS + FLUSH_MS, false);               // no input: only the first 90 s count
    await flush();
    await m.r.flush();
    expect(total(m.env.sent)).toBe(IDLE_MS / 1000);
    const n = make({ attentive: false });
    n.r.tick(); n.advance(FLUSH_MS); await n.r.flush();
    expect(n.env.sent).toEqual([]);
    const p = make({ page: null });
    p.r.tick(); p.advance(FLUSH_MS); await p.r.flush();
    expect(p.env.sent).toEqual([]);
  });

  it("a failed batch (network, 5xx, 408, 429) is resent with the same id; nothing is sent while it cannot be", async () => {
    for (const fail of [new Error("offline"), new ApiError(503, "busy"), new ApiError(429, "slow"), new ApiError(408, "t")]) {
      const m = make();
      m.r.tick();
      m.env.fail = fail;
      m.advance(FLUSH_MS);
      await flush();
      expect(m.env.sent).toEqual([]);
      expect(m.r.unsent.queue.map((b) => b.id)).toEqual(["b-1"]);
      m.env.fail = null;
      await m.r.flush();
      expect(m.env.sent.map((b) => b.id)).toEqual(["b-1"]);
    }
    const off = make({ canSend: false });
    off.r.tick(); off.advance(FLUSH_MS); await off.r.flush();
    expect(off.env.sent).toEqual([]);
    expect(off.r.unsent.counted.get("pg_1")).toBe(FLUSH_MS);   // kept for when it can send
  });

  it("any other 4xx: the batch is dropped, the next ones still go", async () => {
    const m = make();
    m.r.tick();
    m.env.fail = new ApiError(422, "bad entries");
    m.advance(FLUSH_MS);
    await flush();
    expect(m.r.unsent.queue).toEqual([]);
    m.env.fail = null;
    m.advance(FLUSH_MS);
    await flush();
    expect(m.env.sent.map((b) => b.id)).toEqual(["b-2"]);
  });

  it("long stretches are split into entries of at most 600 s; at most 200 entries a batch", async () => {
    const m = make({ canSend: false });
    m.r.tick();
    m.advance(15 * 60_000);
    m.env.canSend = true;
    await m.r.flush();
    expect(m.env.sent[0]!.entries.map((e) => e.seconds)).toEqual([600, 300]);
    const many = make({ canSend: false });
    many.r.tick();
    for (let i = 0; i < MAX_ENTRIES + 5; i++) { many.env.page = `pg_${i}`; many.advance(TICK_MS); }
    many.env.canSend = true;
    await many.r.flush();
    expect(many.env.sent.map((b) => b.entries.length)).toEqual([MAX_ENTRIES, 5]);
  });

  it("entries are stamped per local day: reading across midnight gives one entry for each day", async () => {
    const m = make({ canSend: false, start: new Date(2026, 9, 15, 23, 59, 0).getTime() });
    m.r.tick();
    m.advance(120_000);
    m.env.canSend = true;
    await m.r.flush();
    const days = m.env.sent[0]!.entries.map((e) => new Date(e.at).getDate());
    expect(days).toEqual([15, 16]);
    expect(total(m.env.sent)).toBe(120);
  });

  it("a send that never answers times out, so later flushes are not blocked", async () => {
    vi.useFakeTimers();
    const m = make();
    m.r.tick();
    m.env.hang = true;
    m.advance(FLUSH_MS);
    await vi.advanceTimersByTimeAsync(SEND_TIMEOUT_MS + 1);
    expect(m.r.unsent.queue.map((b) => b.id)).toEqual(["b-1"]);
    m.env.hang = false;
    await m.r.flush();
    expect(m.env.sent.map((b) => b.id)).toEqual(["b-1"]);
  });
});

describe("ReadingReporter account isolation (/ R-17)", () => {
  const switches = [
    { name: "different server & user", next: { serverUrl: "https://b.invalid", userId: "B" } },
    { name: "same server, different user", next: { serverUrl: "https://a.invalid", userId: "B" } },
    { name: "different server, same user", next: { serverUrl: "https://b.invalid", userId: "A" } },
  ];

  for (const sc of switches) {
    it(`isolates offline accumulation and failed retry batches on ${sc.name}, and resumes A with original batch_id after A → B → A`, async () => {
      vi.useFakeTimers();
      vi.stubGlobal("activeDocument", { visibilityState: "visible", hasFocus: () => true });
      const calls: { url: string; user: string; body: { batch_id: string; entries: ReadingEntry[] } }[] = [];
      let failFirst = true;
      let gen = 1;
      const host: {
        wikiDemo: boolean;
        wiki: { canReportReading(): boolean; reportReading(id: string, entries: ReadingEntry[]): Promise<void> };
        data: { settings: { serverUrl: string; userId: string } };
        settingsSide: { currentAccountGen(): number };
      } = {
        wikiDemo: false,
        data: { settings: { serverUrl: "https://a.invalid", userId: "A" } },
        settingsSide: { currentAccountGen: () => gen },
        wiki: { canReportReading: () => true, reportReading: () => Promise.reject(new Error("init")) },
      };

      const wireWiki = (): void => {
        const snap = { baseUrl: host.data.settings.serverUrl, userId: host.data.settings.userId };
        const api = new HttpWikiClient(() => snap, {
          request: (req) => {
            const bodyText = typeof req.body === "string" ? req.body : "{}";
            calls.push({ url: req.url, user: req.headers["X-EvoWiki-User"] ?? "", body: JSON.parse(bodyText) as { batch_id: string; entries: ReadingEntry[] } });
            if (failFirst) { failFirst = false; return Promise.resolve({ status: 503, text: "offline" }); }
            return Promise.resolve({ status: 200, text: '{"accepted":1,"dropped":0,"duplicate":false}' });
          },
        }, {} as never);
        const blocks = new Blocks({ disposed: false, deps: { api, demo: false, configured: () => true, conn: { state: "online" } }, call: <T>(f: () => Promise<T>) => f() } as never, {} as never);
        host.wiki = { canReportReading: () => blocks.canReportReading(), reportReading: blocks.reportReading.bind(blocks) };
      };

      wireWiki();
      const events = new WorkspaceEvents(host as never);
      vi.spyOn(events, "activeWikiPageId").mockReturnValue("page-of-A");

      events.reading.activity();
      events.reading.tick();
      vi.advanceTimersByTime(5_000);
      events.reading.tick();
      await events.reading.flush(); // fails with 503 -> kept in A's retry queue

      expect(calls).toHaveLength(1);
      const originalBatchId = calls[0]!.body.batch_id;
      expect(events.reading.unsent.queue.map((b) => b.id)).toEqual([originalBatchId]);

      // Switch A -> B: flushing on B must never send A's batch
      host.data.settings = { ...sc.next };
      gen++;
      wireWiki();
      await events.reading.flush();
      expect(calls).toHaveLength(1);
      expect(events.reading.unsent.queue).toEqual([]);

      // Time spent on B must not be credited to A when returning
      vi.advanceTimersByTime(30_000);
      events.reading.tick();

      // Switch B -> A: flush resumes A's pending batch with the exact original batch_id
      host.data.settings = { serverUrl: "https://a.invalid", userId: "A" };
      gen++;
      wireWiki();
      await events.reading.flush();
      expect(calls).toHaveLength(2);
      expect(calls[1]!.url).toBe("https://a.invalid/wiki/reading");
      expect(calls[1]!.user).toBe("A");
      expect(calls[1]!.body.batch_id).toBe(originalBatchId);
      expect(calls[1]!.body.entries.map((e) => [e.page_id, e.seconds])).toEqual([["page-of-A", 5]]);
    });
  }

  it("stops sending subsequent batches inside a single flush when account switches mid-flight, then resumes on A", async () => {
    let t = new Date(2026, 9, 15, 12, 0).getTime();
    let account = "A";
    let gen = 1;
    let canSend = false;
    let page: string | null = "pg_0";
    let n = 0;
    let releaseFirst!: () => void;
    const sent: { account: string; gen: number; id: string; count: number }[] = [];

    const r = new ReadingReporter({
      now: () => t,
      currentPage: () => page,
      attentive: () => true,
      canSend: () => canSend,
      accountKey: () => account,
      accountGen: () => gen,
      newBatchId: () => `batch-${++n}`,
      send: (id, entries) => {
        sent.push({ account, gen, id, count: entries.length });
        if (sent.length === 1) return new Promise<void>((res) => { releaseFirst = res; });
        return Promise.resolve();
      },
    });

    r.tick();
    for (let i = 0; i < MAX_ENTRIES + 5; i++) {
      page = `pg_${i}`;
      t += TICK_MS;
      r.activity();
      r.tick();
    }
    canSend = true;
    const flushing = r.flush();
    expect(sent).toEqual([{ account: "A", gen: 1, id: "batch-1", count: MAX_ENTRIES }]);

    // Switch A -> B while batch-1 is in flight
    account = "B";
    gen = 2;
    releaseFirst();
    await flushing;

    // batch-2 must NOT have been sent to B
    expect(sent).toHaveLength(1);
    expect(r.unsent.queue).toEqual([]);

    // Switch B -> A: batch-2 is still queued under A with its original batch_id
    account = "A";
    gen = 3;
    expect(r.unsent.queue.map((b) => b.id)).toEqual(["batch-2"]);
    await r.flush();
    expect(sent).toEqual([
      { account: "A", gen: 1, id: "batch-1", count: MAX_ENTRIES },
      { account: "A", gen: 3, id: "batch-2", count: 5 },
    ]);
  });

  it("refuses reading send when Blocks controller is disposed or stale", async () => {
    const postReading = vi.fn(() => Promise.resolve({ accepted: 1, dropped: 0, duplicate: false }));
    let same = true;
    const core = {
      disposed: false,
      deps: { api: { postReading }, demo: false, configured: () => true, conn: { state: "online" }, sameIdentity: () => same },
      call: <T>(f: () => Promise<T>) => f(),
    };
    const blocks = new Blocks(core as never, {} as never);
    expect(blocks.canReportReading()).toBe(true);

    same = false;
    expect(blocks.canReportReading()).toBe(false);
    await expect(blocks.reportReading("b-1", [])).rejects.toThrow();
    expect(postReading).not.toHaveBeenCalled();

    same = true;
    core.disposed = true;
    expect(blocks.canReportReading()).toBe(false);
    await expect(blocks.reportReading("b-1", [])).rejects.toThrow();
    expect(postReading).not.toHaveBeenCalled();
  });
});
