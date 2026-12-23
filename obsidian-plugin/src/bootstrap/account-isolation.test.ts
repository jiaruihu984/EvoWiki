import { describe, expect, it, vi } from "vitest";
import { NoteBlocks } from "./blocks";
import { WikiHost } from "./wiki";
import { accountSeenStore } from "./register-views";
import type { PluginHost } from "./host";
import { DEFAULT_SETTINGS, loadPluginData, type PluginData } from "../settings";
import { freshItemUi } from "../wiki/exam/exam-model";
import { DotTracker } from "../wiki/dots";
import type { SuggestionOut } from "../wiki/bot/bot-schema";
import { INITIAL_WIKI_STATE, type WikiState } from "../wiki/state";

function makeAccountHost() {
  let gen = 1;
  const data: PluginData = loadPluginData({
    settings: { ...DEFAULT_SETTINGS, serverUrl: "http://127.0.0.1:8002", userId: "alice" },
  });
  const saveData = vi.fn().mockResolvedValue(undefined);
  const blockEvent = vi.fn();
  const saveBlockProgress = vi.fn();
  let resolveProgress!: (v: { revision: number } | null) => void;
  const blockProgress = vi.fn(() => new Promise<{ revision: number } | null>((r) => { resolveProgress = r; }));
  let resolveRetrieve!: (v: "written" | "present" | "failed") => void;
  const retrieve = vi.fn(() => new Promise<"written" | "present" | "failed">((r) => { resolveRetrieve = r; }));
  const checkHubSet = vi.fn();
  const wikiDispose = vi.fn();
  const writesUse = vi.fn();

  const host = {
    data,
    saveData,
    wikiDemo: false,
    fixture: null,
    conn: { state: "online" },
    wiki: { dispose: wikiDispose },
    lastActivePath: "a.md",
    pendingFollow: "b.md",
    leaveTimers: new Map<string, number>(),
    editWatch: { path: "a.md" },
    checkHub: { current: null, set: checkHubSet, subscribe: () => () => undefined },
    writesRelay: { use: writesUse },
    app: {
      vault: {
        getAbstractFileByPath: vi.fn(() => null),
        getRoot: vi.fn(() => ({ children: [] })),
        cachedRead: vi.fn(),
        readBinary: vi.fn(),
      },
      workspace: {
        getLeavesOfType: vi.fn(() => []),
      },
    },
    assets: {
      pathFor: vi.fn((id: string) => `EvoWiki/assets/${id}.json`),
      retrieve,
      isGenerated: vi.fn(() => Promise.resolve(true)),
    },
    settingsSide: {
      currentAccountGen: () => gen,
    },
    wikiHost: {
      wikiController: () => ({ blockEvent, blockProgress, saveBlockProgress }),
    },
  } as unknown as PluginHost;

  const blocks = new NoteBlocks(host);
  (host as unknown as { noteBlocks: NoteBlocks }).noteBlocks = blocks;
  const wikiHost = new WikiHost(host);

  const switchAccount = (userId: string, serverUrl = data.settings.serverUrl): void => {
    gen++;
    data.settings = { ...data.settings, serverUrl, userId };
    wikiHost.resetWiki();
  };

  return {
    host,
    blocks,
    wikiHost,
    data,
    saveData,
    blockEvent,
    blockProgress,
    saveBlockProgress,
    retrieve,
    switchAccount,
    resolveProgress: (v: { revision: number } | null) => resolveProgress(v),
    resolveRetrieve: (v: "written" | "present" | "failed") => resolveRetrieve(v),
  };
}

describe("C29 multi-account isolation (A → B → A)", () => {
  it("clears examUi on account switch via WikiHost.resetWiki() across A → B → A", () => {
    const h = makeAccountHost();
    const portA1 = h.blocks.examPort();
    portA1.ui.set("q1", { ...freshItemUi(), shown: true, pick: "right" });
    expect(portA1.ui.size).toBe(1);
    expect(portA1.accountGen?.()).toBe(1);

    h.switchAccount("bob");
    expect(portA1.ui.size).toBe(0);
    expect(portA1.accountGen?.()).toBe(2);

    h.blocks.examPort().ui.set("q2", { ...freshItemUi(), shown: true });
    expect(h.blocks.examPort().ui.has("q2")).toBe(true);

    h.switchAccount("alice");
    expect(h.blocks.examPort().ui.size).toBe(0);
    expect(h.blocks.examPort().accountGen?.()).toBe(3);
  });

  it("evouiPort checks accountGen() across A → B → A and drops stale async responses and callbacks", async () => {
    const h = makeAccountHost();
    const portA1 = h.blocks.evouiPort();
    expect(portA1.canFetch()).toBe(true);
    expect(portA1.assetPath("a1")).toBe("EvoWiki/assets/a1.json");

    // Start async operations on account A (gen 1)
    const pendingProgress = portA1.progress?.("a1");
    const pendingRetrieve = portA1.retrieve("a1");

    // Switch A → B → A: same (serverUrl, userId), but accountGen is now 3!
    h.switchAccount("bob");
    h.switchAccount("alice");

    // Resolve stale in-flight promises from gen 1
    h.resolveProgress({ revision: 9 });
    h.resolveRetrieve("written");
    expect(await pendingProgress).toBeNull();
    expect(await pendingRetrieve).toBe(false);

    // Subsequent sync/async calls on stale portA1 are rejected even though userId is back to "alice"
    expect(portA1.canFetch()).toBe(false);
    expect(portA1.assetPath("a1")).toBeNull();
    expect(await portA1.isGenerated?.("{}", "evoui")).toBe(false);
    portA1.onEvent?.("a1", { type: "item", node: "n", revision: 1 });
    portA1.onProgress?.("a1", { revision: 2 });
    expect(h.blockEvent).not.toHaveBeenCalled();
    expect(h.saveBlockProgress).not.toHaveBeenCalled();

    // A fresh port created on gen 3 works normally
    const portA2 = h.blocks.evouiPort();
    expect(portA2.canFetch()).toBe(true);
    portA2.onEvent?.("a1", { type: "item", node: "n", revision: 1 });
    expect(h.blockEvent).toHaveBeenCalledOnce();
  });

  it("isolates seenDots per (serverUrl, userId) across A → B → A and survives loadPluginData()", () => {
    const h = makeAccountHost();
    const stateWithCard = (key: string): WikiState => ({
      ...INITIAL_WIKI_STATE,
      tab: "today",
      bot: {
        ...INITIAL_WIKI_STATE.bot,
        today: {
          kind: "ready",
          value: [{ suggestion_id: key, kind: "goal_idle", title: `Card ${key}`, why: "w", placement: "today", status: "open" } as unknown as SuggestionOut],
        },
      },
    });

    // Account A (gen 1) opens Today and marks card:s1 as seen
    const storeA1 = accountSeenStore(h.host);
    const trackerA1 = new DotTracker(storeA1);
    trackerA1.update(stateWithCard("s1"), "today");
    expect(storeA1.load()).toContain("today|card:s1");

    // Switch to Account B (gen 2): B must NOT inherit A's seen dot
    h.switchAccount("bob");
    const storeB = accountSeenStore(h.host);
    expect(storeB.load()).toEqual([]);
    const trackerB = new DotTracker(storeB);
    expect(trackerB.update(stateWithCard("s1"), "engine").today).toBe(1);

    // Stale storeA1 must NOT be allowed to write after account switch
    storeA1.save(["today|card:stale"]);
    expect(storeB.load()).toEqual([]);

    // B marks card:s2 seen
    trackerB.update(stateWithCard("s2"), "today");
    expect(storeB.load()).toContain("today|card:s2");

    // Switch back to Account A (gen 3): A remembers s1, does NOT see B's s2
    h.switchAccount("alice");
    const storeA2 = accountSeenStore(h.host);
    expect(storeA2.load()).toContain("today|card:s1");
    expect(storeA2.load()).not.toContain("today|card:s2");
    // Stale storeA1 (gen 1) still cannot overwrite gen 3
    storeA1.save(["today|card:from-old-gen"]);
    expect(storeA2.load()).not.toContain("today|card:from-old-gen");

    // Persisted seenDots survives loadPluginData() round-trip
    const reloaded = loadPluginData(JSON.parse(JSON.stringify(h.data)));
    h.host.data.seenDots = reloaded.seenDots;
    expect(accountSeenStore(h.host).load()).toContain("today|card:s1");
  });
});
