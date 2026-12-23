import { describe, expect, it } from "vitest";
import { FakeConn } from "../controller-test-kit";
import { FakeWikiApi } from "../fake";
import type { KGridOut, ProgressOut, RsiChangeOut } from "../schema";
import { WikiCore } from "./core";
import { Notes } from "./notes";
import { Reads } from "./reads";

function deferred<T>() {
  let resolve!: (value: T) => void;
  let reject!: (error: Error) => void;
  const promise = new Promise<T>((yes, no) => { resolve = yes; reject = no; });
  return { promise, resolve, reject };
}

describe("learning progress request order", () => {
  it.each(["success", "error"])("drops an older %s after the newest progress lands", async (outcome) => {
    const api = new FakeWikiApi({ delayMs: 0 });
    const old = await api.progress();
    const current = { ...old, today: { ...old.today, goal: "current goal" } };
    const first = deferred<ProgressOut>();
    const second = deferred<ProgressOut>();
    const replies = [first, second];
    api.progress = () => replies.shift()!.promise;
    const core = new WikiCore({ blockEventStore: null, blockProgressStore: null, api, conn: new FakeConn(), sync: null, openNote: () => false, configured: () => true, demo: true });
    const reads = new Reads(core, new Notes(core));
    const a = reads.loadProgress();
    const b = reads.loadProgress();
    second.resolve(current);
    await b;
    if (outcome === "success") first.resolve(old);
    else first.reject(new Error("old request failed"));
    await a;
    expect(core.state.progress).toEqual({ kind: "ready", value: current });
  });

  it("does not hide the newest failure with an older successful response", async () => {
    const api = new FakeWikiApi({ delayMs: 0 });
    const old = await api.progress();
    const first = deferred<ProgressOut>();
    const second = deferred<ProgressOut>();
    const replies = [first, second];
    api.progress = () => replies.shift()!.promise;
    const core = new WikiCore({ blockEventStore: null, blockProgressStore: null, api, conn: new FakeConn(), sync: null, openNote: () => false, configured: () => true, demo: true });
    const reads = new Reads(core, new Notes(core));
    const a = reads.loadProgress();
    const b = reads.loadProgress();
    second.reject(new Error("new request failed"));
    await b;
    const latest = core.state.progress;
    expect(latest.kind).toBe("error");
    first.resolve(old);
    await a;
    expect(core.state.progress).toEqual(latest);
  });
});

describe("knowledge graph (loadK) and RSI changes (loadRsi) request order", () => {
  it.each(["success", "error"])("loadK drops stale initial GET1 (%s) arriving after post-answer refresh GET2", async (outcome) => {
    const api = new FakeWikiApi({ delayMs: 0 });
    const oldK = await api.kGrid();
    const freshK: KGridOut = {
      ...structuredClone(oldK),
      concepts: oldK.concepts.map((c, idx) => idx === 0 ? { ...c, name: "updated-after-answer" } : c),
    };
    const get1 = deferred<KGridOut>();
    const get2 = deferred<KGridOut>();
    const replies = [get1, get2];
    api.kGrid = () => replies.shift()!.promise;

    const core = new WikiCore({ blockEventStore: null, blockProgressStore: null, api, conn: new FakeConn(), sync: null, openNote: () => false, configured: () => true, demo: true });
    const reads = new Reads(core, new Notes(core));

    // Initial GET1 (onFail = null, as page.ts:95 calls it)
    const a = reads.loadK(null);
    // Post-answer refresh GET2 (onFail = fail callback)
    const b = reads.loadK(() => undefined);

    // GET2 arrives first
    get2.resolve(freshK);
    await b;
    expect(core.state.k).toEqual({ kind: "ready", value: freshK });

    // Stale GET1 arrives second (either success or error) -> MUST NOT overwrite or flip to error!
    if (outcome === "success") get1.resolve(oldK);
    else get1.reject(new Error("stale initial K failed"));
    await a;
    expect(core.state.k).toEqual({ kind: "ready", value: freshK });
  });

  it("loadK does not overwrite newest failure with older successful response", async () => {
    const api = new FakeWikiApi({ delayMs: 0 });
    const oldK = await api.kGrid();
    const get1 = deferred<KGridOut>();
    const get2 = deferred<KGridOut>();
    const replies = [get1, get2];
    api.kGrid = () => replies.shift()!.promise;

    const core = new WikiCore({ blockEventStore: null, blockProgressStore: null, api, conn: new FakeConn(), sync: null, openNote: () => false, configured: () => true, demo: true });
    const reads = new Reads(core, new Notes(core));

    const a = reads.loadK(null);
    const b = reads.loadK(null);

    get2.reject(new Error("new K error"));
    await b;
    const latest = core.state.k;
    expect(latest.kind).toBe("error");

    get1.resolve(oldK);
    await a;
    expect(core.state.k).toEqual(latest);
  });

  it("loadRsi drops stale GET1 arriving after GET2 without overwriting or flipping to error", async () => {
    const api = new FakeWikiApi({ delayMs: 0 });
    const oldRsi = await api.rsiChanges();
    const freshRsi: RsiChangeOut[] = [];
    const get1 = deferred<RsiChangeOut[]>();
    const get2 = deferred<RsiChangeOut[]>();
    const replies = [get1, get2];
    api.rsiChanges = () => replies.shift()!.promise;

    const core = new WikiCore({ blockEventStore: null, blockProgressStore: null, api, conn: new FakeConn(), sync: null, openNote: () => false, configured: () => true, demo: true });
    const reads = new Reads(core, new Notes(core));

    const a = reads.loadRsi(null);
    const b = reads.loadRsi(() => undefined);

    get2.resolve(freshRsi);
    await b;
    expect(core.state.rsi).toEqual({ kind: "ready", value: freshRsi });

    get1.resolve(oldRsi);
    await a;
    expect(core.state.rsi).toEqual({ kind: "ready", value: freshRsi });
  });

  it("per-page sequence is scoped per pageId so mutating page B does NOT cancel page A's GET", async () => {
    const api = new FakeWikiApi({ delayMs: 0 });
    const d = api.__goal("学会 z-score 标准化");
    const pageId = (await api.stopDraft(d.draft_id ?? "")).page_id ?? "";
    const pageA = await api.getPage(pageId);
    const getA = deferred<typeof pageA>();
    api.openPage = () => getA.promise;

    const core = new WikiCore({ blockEventStore: null, blockProgressStore: null, api, conn: new FakeConn(), sync: null, openNote: () => false, configured: () => true, demo: true });
    const reads = new Reads(core, new Notes(core));

    const token = ++core.pageToken;
    const loadA = reads.getAndLand(pageId, token, true);
    // Unrelated page B mutates / bumps its own sequence
    core.bumpPageSeq("unrelated-page-B");

    getA.resolve(pageA);
    const landed = await loadA;
    expect(landed).toEqual(pageA);
    expect(core.state.page.kind).toBe("open");
  });
});
