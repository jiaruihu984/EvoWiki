import { ApiError } from "../api/errors";
import { describe, expect, it, vi } from "vitest";
import {
  MemoryLimitExceededError,
  MemoryVersionConflictError,
  type MemoryApi,
  type MemoryFileOut,
  type MemoryFilePutIn,
  type MemoryFilesOut,
  type MemoryMergeDiff,
} from "./memory-files";
import {
  MEMORY_SAVE_MS,
  MemoryVaultSync,
  legacyProfilePaths,
  memoryFilePath,
  slugFromMemoryPath,
  type MemoryBaseline,
  type MemoryConflictInfo,
  type MemoryLimitInfo,
  type MemoryVault,
} from "./memory-sync";

function makeVault(initial: Record<string, string> = {}) {
  const files = new Map<string, string>(Object.entries(initial));
  const created: string[] = [];
  const replaced: string[] = [];
  const port: MemoryVault = {
    read: (path) => Promise.resolve(files.get(path) ?? null),
    create: (path, text) => {
      created.push(path);
      files.set(path, text);
      return Promise.resolve();
    },
    replace: (path, expected, text) => {
      if (files.get(path) !== expected) return Promise.resolve(false);
      replaced.push(path);
      files.set(path, text);
      return Promise.resolve(true);
    },
  };
  return { files, created, replaced, port };
}

const CORE: MemoryFileOut = {
  slug: "MEMORY", kind: "index", title: "MEMORY.md", version: 1, sha256: "sha1",
  updated_by: "user", updated_at: "2026-12-22T08:00:00Z", content: "# Memory\n- Initial\n",
};
const TOPIC: MemoryFileOut = {
  slug: "stats", kind: "topic", title: "统计学", version: 1, sha256: "sha2",
  updated_by: "autodream", updated_at: "2026-12-22T08:05:00Z", content: "# 统计学\n",
};

function makeApi(over: Partial<MemoryApi> = {}) {
  const listFiles = vi.fn((): Promise<MemoryFilesOut> => Promise.resolve({
    migrated: true,
    autodream: { last_run_at: null, watermark_seq: 0, watermark_at: null, watermark_session_id: "", last_status: "idle", running: false },
    files: [CORE, TOPIC],
  }));
  const getFile = vi.fn((slug: string) => Promise.resolve(slug === "MEMORY" ? CORE : TOPIC));
  const putFile = vi.fn((slug: string, body: MemoryFilePutIn) => Promise.resolve({
    ...(slug === "MEMORY" ? CORE : TOPIC),
    version: (body.expected_version ?? 0) + 1,
    content: body.content,
  }));
  const api: MemoryApi = {
    listFiles,
    getFile,
    putFile,
    getMigration: vi.fn(),
    executeMigration: vi.fn(),
    ...over,
  };
  return { api, listFiles, getFile, putFile };
}

describe("memory path helpers", () => {
  it("maps MEMORY and topic slugs cleanly and rejects nested or unrelated paths", () => {
    expect(memoryFilePath("EvoWiki", "MEMORY")).toBe("EvoWiki/memory/MEMORY.md");
    expect(memoryFilePath("EvoWiki/", "linear-algebra")).toBe("EvoWiki/memory/topics/linear-algebra.md");
    expect(slugFromMemoryPath("EvoWiki", "EvoWiki/memory/MEMORY.md")).toBe("MEMORY");
    expect(slugFromMemoryPath("EvoWiki", "EvoWiki/memory/topics/stats.md")).toBe("stats");
    expect(slugFromMemoryPath("EvoWiki", "EvoWiki/memory/topics/nested/a.md")).toBeNull();
    expect(slugFromMemoryPath("EvoWiki", "EvoWiki/我的背景.md")).toBeNull();
    expect(legacyProfilePaths("EvoWiki")).toEqual(["EvoWiki/我的背景.md", "EvoWiki/My background.md"]);
  });
});

describe("MemoryVaultSync", () => {
  it.each(["B", "A"])("rejects stale conflict and merge actions after switching to %s", async (account) => {
    const v = makeVault({ "B/memory/MEMORY.md": "B private" });
    const m = makeApi();
    const conflicts: MemoryConflictInfo[] = [];
    const limits: MemoryLimitInfo[] = [];
    let folder = "A";
    const sync = new MemoryVaultSync(m.api, v.port, () => folder, {
      onConflict: (info) => conflicts.push(info),
      onLimitExceeded: (info) => limits.push(info),
    });
    await sync.pullAll();
    v.files.set("A/memory/MEMORY.md", "A private");
    v.files.set("A/memory/topics/stats.md", "A topic");
    m.putFile.mockRejectedValueOnce(new MemoryVersionConflictError("stale", CORE))
      .mockRejectedValueOnce(new MemoryLimitExceededError("limit", {
        proposed_content: "A secret", diff: "", current_lines: 201, max_lines: 200,
        pinned_entries: 0, max_pinned_entries: 30, pinned_tokens: 0, max_pinned_tokens: 800,
      }));
    await sync.pushFile("MEMORY");
    await sync.pushFile("stats");
    const before = new Map(v.files);
    sync.reset();
    folder = "B";
    if (account === "A") { sync.reset(); folder = "A"; }
    expect(await limits[0]!.applyMerge()).toBeNull();
    expect(await conflicts[0]!.reloadServer()).toBeNull();
    expect(await conflicts[0]!.forceSave()).toBeNull();
    expect(m.putFile).toHaveBeenCalledTimes(2);
    expect(v.files).toEqual(before);
  });

  it("pullAll writes MEMORY.md and topics/*.md and NEVER generates 我的背景.md", async () => {
    const v = makeVault();
    const m = makeApi();
    const sync = new MemoryVaultSync(m.api, v.port, () => "EvoWiki");
    await sync.pullAll();
    expect(v.files.get("EvoWiki/memory/MEMORY.md")).toBe(CORE.content);
    expect(v.files.get("EvoWiki/memory/topics/stats.md")).toBe(TOPIC.content);
    expect(v.files.has("EvoWiki/我的背景.md")).toBe(false);
    expect(v.files.has("EvoWiki/My background.md")).toBe(false);
  });

  describe("after a restart of Obsidian", () => {
    const path = "EvoWiki/memory/MEMORY.md";
    const newer: MemoryFileOut = { ...CORE, version: 2, content: "# Memory\n- Tidied on the server\n" };
    async function restarted(edit: string | null, remote: MemoryFileOut) {
      const kept = new Map<string, MemoryBaseline>();
      const store = { load: (slug: string) => kept.get(slug), save: (slug: string, b: MemoryBaseline) => { kept.set(slug, b); } };
      const v = makeVault(), m = makeApi(), onConflict = vi.fn();
      await new MemoryVaultSync(m.api, v.port, () => "EvoWiki", {}, store).pullAll();
      expect(JSON.stringify([...kept])).not.toContain("Initial");   // never the text itself
      if (edit !== null) v.files.set(path, edit);
      m.getFile.mockResolvedValue(remote);
      await new MemoryVaultSync(m.api, v.port, () => "EvoWiki", { onConflict }, store).pullFile("MEMORY");
      return { v, m, onConflict };
    }
    it("a file he did not touch takes the server's newer text, no question asked", async () => {
      const { v, onConflict } = await restarted(null, newer);
      expect(v.files.get(path)).toBe(newer.content);
      expect(onConflict).not.toHaveBeenCalled();
    });
    it("his edit against a newer server text is still a conflict", async () => {
      const { v, onConflict } = await restarted("mine", newer);
      expect(v.files.get(path)).toBe("mine");
      expect(onConflict).toHaveBeenCalledOnce();
    });
    it("his edit made while the plugin was off is sent", async () => {
      vi.useFakeTimers();
      try {
        const { m, onConflict } = await restarted("mine", CORE);
        await vi.advanceTimersByTimeAsync(MEMORY_SAVE_MS);
        expect(m.putFile).toHaveBeenCalledWith("MEMORY", { content: "mine", expected_version: 1, title: "MEMORY.md" });
        expect(onConflict).not.toHaveBeenCalled();
      } finally { vi.useRealTimers(); }
    });
  });

  it("update() edits the server's newest text and the Vault copy, and waits while a conflict is open", async () => {
    const path = "EvoWiki/memory/MEMORY.md";
    const v = makeVault(), m = makeApi(), onConflict = vi.fn();
    const sync = new MemoryVaultSync(m.api, v.port, () => "EvoWiki", { onConflict });
    await sync.pullAll();
    m.getFile.mockResolvedValue({ ...CORE, version: 3, content: "newest\n" });
    expect((await sync.update("MEMORY", (t) => `${t}added\n`))?.version).toBe(4);
    expect(m.putFile).toHaveBeenCalledWith("MEMORY", { content: "newest\nadded\n", expected_version: 3, title: "MEMORY.md" });
    expect(v.files.get(path)).toBe("newest\nadded\n");
    m.getFile.mockResolvedValue({ ...CORE, version: 4, content: "newest\nadded\n" });
    expect(await sync.update("MEMORY", () => null)).toBeNull();
    expect(m.putFile).toHaveBeenCalledTimes(1);
    // His own unsent edit against a newer server text: the question comes first, nothing is overwritten.
    v.files.set(path, "mine");
    m.putFile.mockRejectedValueOnce(new MemoryVersionConflictError("stale", { ...CORE, version: 9, content: "theirs" }));
    expect(await sync.update("MEMORY", (t) => `${t}!`)).toBeNull();
    expect(onConflict).toHaveBeenCalledOnce();
    expect(v.files.get(path)).toBe("mine");
  });

  it("debounces edited() and pushes with expected_version; suppresses echo of its own write", async () => {
    vi.useFakeTimers();
    try {
      const v = makeVault();
      const m = makeApi();
      const onSaved = vi.fn();
      const sync = new MemoryVaultSync(m.api, v.port, () => "EvoWiki", { onSaved });
      await sync.pullAll();

      // Echo from our own write does NOT trigger PUT
      sync.edited("EvoWiki/memory/MEMORY.md");
      await vi.advanceTimersByTimeAsync(MEMORY_SAVE_MS);
      expect(m.putFile).not.toHaveBeenCalled();

      // Hand edit triggers a single debounced PUT with expected_version: 1
      v.files.set("EvoWiki/memory/MEMORY.md", "# Memory\n- User edited\n");
      sync.edited("EvoWiki/memory/MEMORY.md");
      sync.edited("EvoWiki/memory/MEMORY.md");
      await vi.advanceTimersByTimeAsync(MEMORY_SAVE_MS);
      expect(m.putFile).toHaveBeenCalledTimes(1);
      expect(m.putFile).toHaveBeenCalledWith("MEMORY", {
        content: "# Memory\n- User edited\n",
        expected_version: 1,
        title: "MEMORY.md",
      });
      expect(onSaved).toHaveBeenCalledWith(expect.objectContaining({ slug: "MEMORY", version: 2 }));
    } finally {
      vi.useRealTimers();
    }
  });

  it.each(["reload", "force"])("handles 409 version_conflict via %s", async (action) => {
    const v = makeVault();
    const serverCurrent: MemoryFileOut = { ...CORE, version: 5, content: "# Memory\n- Server v5\n" };
    const conflicts: MemoryConflictInfo[] = [];
    const putFile = vi.fn()
      .mockRejectedValueOnce(new MemoryVersionConflictError("stale", serverCurrent))
      .mockResolvedValueOnce({ ...serverCurrent, version: 6, content: "# Memory\n- Mine\n" });
    const m = makeApi({ putFile });
    const sync = new MemoryVaultSync(m.api, v.port, () => "EvoWiki", {
      onConflict: (info) => { conflicts.push(info); },
    });
    await sync.pullAll();
    v.files.set("EvoWiki/memory/MEMORY.md", "# Memory\n- Mine\n");
    expect(await sync.pushFile("MEMORY")).toBeNull();
    expect(conflicts).toHaveLength(1);
    const conflict = conflicts[0]!;

    // Option A: reload server version overwrites local file
    if (action === "reload") {
      m.getFile.mockResolvedValueOnce(serverCurrent);
      await conflict.reloadServer();
      expect(v.files.get("EvoWiki/memory/MEMORY.md")).toBe(serverCurrent.content);
      expect(await conflict.forceSave()).toBeNull();
      expect(putFile).toHaveBeenCalledTimes(1);
      return;
    }

    // Option B: forceSave sends force: true with server's latest expected_version
    const forced = await conflict.forceSave();
    expect(forced?.version).toBe(6);
    expect(putFile).toHaveBeenLastCalledWith("MEMORY", {
      content: "# Memory\n- Mine\n",
      expected_version: 5,
      force: true,
    });
  });

  it.each(["cold", "dirty pull", "409"])("never advances the edit baseline after %s", async (mode) => {
    const path = "EvoWiki/memory/MEMORY.md";
    const v = makeVault();
    const m = makeApi();
    const conflicts: MemoryConflictInfo[] = [];
    const sync = new MemoryVaultSync(m.api, v.port, () => "EvoWiki", { onConflict: (info) => conflicts.push(info) });
    if (mode !== "cold") await sync.pullAll();
    const remote = { ...CORE, version: 2, content: "after erasure" };
    m.getFile.mockResolvedValue(remote);
    v.files.set(path, "private v1");
    if (mode === "dirty pull") await sync.pullFile("MEMORY");
    if (mode === "409") m.putFile.mockRejectedValueOnce(new MemoryVersionConflictError("stale", remote));
    await sync.pushFile("MEMORY");
    const first = conflicts[conflicts.length - 1]!;
    v.files.set(path, "new draft");
    expect(await first.reloadServer()).toBeNull();
    expect(await first.forceSave()).toBeNull();
    await sync.pushFile("MEMORY");
    expect(m.putFile).toHaveBeenCalledTimes(mode === "409" ? 1 : 0);
    expect(v.files.get(path)).toBe("new draft");
    await conflicts[conflicts.length - 1]!.forceSave();
    expect(m.putFile).toHaveBeenLastCalledWith("MEMORY", {
      content: "new draft", expected_version: 2, force: true,
    });
  });

  it("requires confirmation to recreate an offline file missing on the server", async () => {
    const v = makeVault({ "EvoWiki/memory/MEMORY.md": "offline" });
    const m = makeApi();
    m.getFile.mockRejectedValue(new ApiError(404, "missing"));
    const conflicts: MemoryConflictInfo[] = [];
    const sync = new MemoryVaultSync(m.api, v.port, () => "EvoWiki", { onConflict: (info) => conflicts.push(info) });
    await sync.pushFile("MEMORY");
    expect(m.putFile).not.toHaveBeenCalled();
    await conflicts[0]!.forceSave();
    expect(m.putFile).toHaveBeenCalledWith("MEMORY", { content: "offline", expected_version: 0, force: true });
  });

  it.each([false, true])("applies proposed merge_diff only to the confirmed draft (changed=%s)", async (changed) => {
    const v = makeVault();
    const mergeDiff: MemoryMergeDiff = {
      proposed_content: "# Memory\n- Compacted\n",
      diff: "- bloated\n+ compacted",
      current_lines: 210, max_lines: 200, pinned_entries: 42, max_pinned_entries: 40, pinned_tokens: 1700, max_pinned_tokens: 1600,
    };
    const limits: MemoryLimitInfo[] = [];
    const putFile = vi.fn()
      .mockRejectedValueOnce(new MemoryLimitExceededError("limit exceeded", mergeDiff, "max_lines"))
      .mockResolvedValueOnce({ ...CORE, version: 2, content: mergeDiff.proposed_content });
    const m = makeApi({ putFile });
    const sync = new MemoryVaultSync(m.api, v.port, () => "EvoWiki", {
      onLimitExceeded: (info) => { limits.push(info); },
    });
    await sync.pullAll();
    v.files.set("EvoWiki/memory/MEMORY.md", "# Memory\n- Too long\n");
    expect(await sync.pushFile("MEMORY")).toBeNull();
    expect(limits).toHaveLength(1);
    expect(limits[0]!.mergeDiff).toEqual(mergeDiff);

    if (changed) {
      v.files.set("EvoWiki/memory/MEMORY.md", "newer draft");
      expect(await limits[0]!.applyMerge()).toBeNull();
      expect(v.files.get("EvoWiki/memory/MEMORY.md")).toBe("newer draft");
      expect(putFile).toHaveBeenCalledTimes(1);
      return;
    }
    const saved = await limits[0]!.applyMerge();
    expect(saved?.version).toBe(2);
    expect(v.files.get("EvoWiki/memory/MEMORY.md")).toBe(mergeDiff.proposed_content);
  });

  it("readLegacyProfileMarkdown reads existing legacy file without ever writing it, and reset() cancels pending saves", async () => {
    vi.useFakeTimers();
    try {
      const v = makeVault({ "EvoWiki/我的背景.md": "## 我是谁\n设计师\n" });
      const m = makeApi();
      const sync = new MemoryVaultSync(m.api, v.port, () => "EvoWiki");
      expect(await sync.readLegacyProfileMarkdown()).toBe("## 我是谁\n设计师\n");
      expect(v.created).toEqual([]);
      expect(v.replaced).toEqual([]);

      v.files.set("EvoWiki/memory/MEMORY.md", "# Changed\n");
      sync.edited("EvoWiki/memory/MEMORY.md");
      sync.reset();
      await vi.advanceTimersByTimeAsync(MEMORY_SAVE_MS * 2);
      expect(m.putFile).not.toHaveBeenCalled();
    } finally {
      vi.useRealTimers();
    }
  });
});
