import { describe, expect, it, vi } from "vitest";
import type { ActionOut, SuggestionOut } from "./bot/bot-schema";
import { taskCards } from "./bot/render-tasks";
import { setup } from "./controller-test-kit";
import { MemoryLimitExceededError } from "./memory-files";
import type { MemoryApi, MemoryFileOut, MemoryFilesOut, MemoryMigrationPreviewOut, MemoryMigrationResultOut } from "./memory-files";
import { pinnedEntries } from "./memory-doc";
import { MEMORY_COPY } from "./personal-copy";
import { createBar } from "./revise/overlay";
import { pageWaitActions, waitBars } from "./page-waits";

const CORE_FILE: MemoryFileOut = {
  slug: "MEMORY", kind: "index", title: "MEMORY.md", version: 2, sha256: "sha-core",
  updated_by: "user", updated_at: "2026-10-10T08:00:00Z", content: "<!-- user_pinned:start -->\n- 喜欢类比\n<!-- user_pinned:end -->\n",
};
const TOPIC_FILE: MemoryFileOut = {
  slug: "linear-algebra", kind: "topic", title: "线性代数", version: 1, sha256: "sha-la",
  updated_by: "autodream", updated_at: "2026-10-10T09:00:00Z", content: "# 线性代数\n",
};
const MEM_OUT: MemoryFilesOut = {
  migrated: false,
  autodream: { last_run_at: "2026-10-10T09:00:00Z", watermark_seq: 4, watermark_at: "2026-10-10T09:00:00Z", watermark_session_id: "s1", last_status: "completed", running: false },
  files: [CORE_FILE, TOPIC_FILE],
};
const PREVIEW: MemoryMigrationPreviewOut = {
  user_id: "u1", vault_id: "default", migrated: false, migration_status: "pending", has_legacy_data: false, uses_autodream: false,
  source_version: "1", target_baseline_sha: "base-sha-1", mapped_pinned_lines: ["- 我是工程师"], unknown_sections: [], skipped_derived_sections: [],
  conflicts: [], candidate_content: "", candidate_sha256: "cand-sha", parity_ok: true,
};
const MIG_RES: MemoryMigrationResultOut = {
  status: "completed", user_id: "u1", vault_id: "default", migrated: true, memory_sha256: "new-sha", conflicts: [], unknown_sections: [],
};

function fakeMemoryApi(over: Partial<MemoryApi> = {}) {
  const listFiles = vi.fn(() => Promise.resolve(structuredClone(MEM_OUT)));
  const getFile = vi.fn(() => Promise.resolve(structuredClone(CORE_FILE)));
  const putFile = vi.fn(() => Promise.resolve(structuredClone(CORE_FILE)));
  const getMigration = vi.fn(() => Promise.resolve(structuredClone(PREVIEW)));
  const executeMigration = vi.fn(() => Promise.resolve(structuredClone(MIG_RES)));
  const api: MemoryApi = {
    listFiles, getFile, putFile, getMigration, executeMigration,
    ...over,
  };
  return { api, listFiles, getFile, putFile, getMigration, executeMigration };
}

describe("个性化: 我的记忆 (controller/personal.ts)", () => {
  it("loadEngine loads MEMORY.md, topics/*.md, AutoDream state, and migration preview (elevating local legacy profile)", async () => {
    const m = fakeMemoryApi();
    const readLegacyProfile = vi.fn(() => Promise.resolve("## 我是谁\n我是工程师\n"));
    const s = setup({ memory: m.api, readLegacyProfile });
    await s.c.loadEngine();
    expect(s.c.state.memory).toEqual({ kind: "ready", value: MEM_OUT });
    expect(s.c.state.memoryMigration).toEqual({ kind: "ready", value: { ...PREVIEW, has_legacy_data: true, localPreview: await readLegacyProfile.mock.results[0]!.value, vault_id: expect.stringMatching(/^local-md-/) } });
    expect(m.listFiles).toHaveBeenCalledWith({ includeContent: true });
    expect(m.getMigration).toHaveBeenCalledOnce();
    expect(readLegacyProfile).toHaveBeenCalledOnce();
  });

  it("loadEngine skips migration preview once migrated=true", async () => {
    const m = fakeMemoryApi({ listFiles: vi.fn(() => Promise.resolve({ ...MEM_OUT, migrated: true })) });
    const s = setup({ memory: m.api });
    await s.c.loadEngine();
    expect(s.c.state.memoryMigration).toEqual({ kind: "ready", value: null });
    expect(m.getMigration).not.toHaveBeenCalled();
  });

  it("offers an unimported profile after initialization and requires a fresh preview if edited", async () => {
    const getMigration = vi.fn().mockResolvedValue({ ...PREVIEW, migrated: true, migration_status: "not_started" });
    const m = fakeMemoryApi({ listFiles: vi.fn(() => Promise.resolve({ ...MEM_OUT, migrated: true })), getMigration });
    let markdown = "old local";
    const s = setup({ memory: m.api, readLegacyProfile: () => Promise.resolve(markdown) });
    await s.c.loadEngine();
    expect(s.c.state.memoryMigration).toMatchObject({ value: { localPreview: markdown } });
    expect(m.executeMigration).not.toHaveBeenCalled();
    markdown = "edited local";
    expect(await s.c.migrateMemory()).toBe(false);
    expect(m.executeMigration).not.toHaveBeenCalled();
    getMigration.mockResolvedValue({ ...PREVIEW, migrated: true, migration_status: "completed" });
    expect(await s.c.migrateMemory()).toBe(true);
    expect(s.c.state.memoryMigration).toEqual({ kind: "ready", value: null });
  });

  it("openMemoryFile delegates to deps.openMemoryFile with slug", async () => {
    const openMemoryFile = vi.fn(() => Promise.resolve());
    const s = setup({ openMemoryFile });
    await s.c.openMemoryFile("MEMORY");
    await s.c.openMemoryFile("linear-algebra");
    expect(openMemoryFile.mock.calls).toEqual([["MEMORY"], ["linear-algebra"]]);
  });

  const DOC = "# M\n\n<!-- user_pinned:start -->\n- 先举例\n- 早上学\n<!-- user_pinned:end -->\n";
  function editing(over: { fail?: Error } = {}) {
    let text = DOC;
    const m = fakeMemoryApi({ listFiles: vi.fn(() => Promise.resolve({ ...MEM_OUT, files: [{ ...CORE_FILE, content: text }, TOPIC_FILE] })) });
    const editMemory = vi.fn((edit: (t: string) => string | null) => {
      if (over.fail) return Promise.reject(over.fail);
      const next = edit(text);
      if (next === null) return Promise.resolve(null);
      text = next;
      return Promise.resolve({ ...CORE_FILE, content: text });
    });
    const s = setup({ memory: m.api, editMemory });
    const entries = () => { const x = s.c.state.memory; return x.kind === "ready" ? pinnedEntries(x.value.files.find((f) => f.slug === "MEMORY")?.content ?? "") : []; };
    return { s, editMemory, entries, server: (t: string) => { text = t; } };
  }

  it("adds, changes and deletes one entry; the list follows without a reload and the typed text is dropped once saved", async () => {
    const { s, entries } = editing();
    await s.c.loadEngine();
    s.c.memoryDraft("new", "回答简短");
    expect(await s.c.editMemory({ kind: "add", text: "回答简短" })).toBe(true);
    expect(s.c.state.personal.drafts).toEqual({});
    s.c.personalView({ edit: entries()[0]!.raw });
    expect(await s.c.editMemory({ kind: "change", entry: entries()[0]!, text: "先举两个例子" })).toBe(true);
    expect(s.c.state.personal.edit).toBeNull();
    expect(await s.c.editMemory({ kind: "delete", entry: entries()[1]! })).toBe(true);
    expect(entries().map((e) => e.text)).toEqual(["先举两个例子", "回答简短"]);
    expect(s.c.state.memory).toMatchObject({ value: { files: [{ slug: "MEMORY" }, { slug: TOPIC_FILE.slug }] } });
  });

  it("an entry changed elsewhere, an empty text, a full memory and offline: nothing is saved, what was typed stays, and he is told", async () => {
    const { s, entries, server, editMemory } = editing();
    await s.c.loadEngine();
    const old = entries()[0]!;
    server(DOC.replace("- 先举例\n", ""));
    expect(await s.c.editMemory({ kind: "delete", entry: old })).toBe(false);
    expect(entries().map((e) => e.text)).toEqual(["早上学"]);
    expect(await s.c.editMemory({ kind: "add", text: "  " })).toBe(false);
    s.conn.emit("offline");
    expect(await s.c.editMemory({ kind: "add", text: "x" })).toBe(false);
    expect(editMemory).toHaveBeenCalledOnce();
    expect(s.notices.slice(0, 2)).toEqual([MEMORY_COPY.gone, MEMORY_COPY.empty]);

    const full = editing({ fail: new MemoryLimitExceededError("limit", { proposed_content: "", diff: "", current_lines: 1, max_lines: 1, pinned_entries: 31, max_pinned_entries: 30, pinned_tokens: 1, max_pinned_tokens: 1 }) });
    await full.s.c.loadEngine();
    full.s.c.memoryDraft("new", "typed");
    expect(await full.s.c.editMemory({ kind: "add", text: "typed" })).toBe(false);
    expect(full.s.notices).toEqual([MEMORY_COPY.full]);
    expect(full.s.c.state.personal.drafts).toEqual({ new: "typed" });
    expect(full.s.c.state.busy).toBeNull();
  });

  it("migrateMemory passes local legacy markdown & expected_baseline_sha and refreshes state", async () => {
    const m = fakeMemoryApi();
    const readLegacyProfile = vi.fn(() => Promise.resolve("## 我是谁\n前端工程师\n"));
    const s = setup({ memory: m.api, readLegacyProfile });
    await s.c.loadEngine();
    expect(await s.c.migrateMemory()).toBe(true);
    expect(m.executeMigration).toHaveBeenCalledWith({
      legacy_markdown: "## 我是谁\n前端工程师\n",
      expected_baseline_sha: "base-sha-1",
      vault_id: expect.stringMatching(/^local-md-/),
      mode: "migrate",
    });
    expect(s.notices).toContain(MEMORY_COPY.migrationDone);
    expect(s.c.state.migratingMemory).toBe(false);
  });

  it("migrateMemory notices conflict and returns false when server reports conflict", async () => {
    const m = fakeMemoryApi({
      executeMigration: vi.fn(() => Promise.resolve({ ...MIG_RES, status: "conflict" as const, migrated: false })),
    });
    const s = setup({ memory: m.api });
    await s.c.loadEngine();
    expect(await s.c.migrateMemory()).toBe(false);
    expect(s.notices).toContain(MEMORY_COPY.migrationConflict);
  });

  it("offline: migrateMemory sends nothing and shows a notice", async () => {
    const m = fakeMemoryApi();
    const s = setup({ memory: m.api });
    await s.c.loadEngine();
    s.conn.emit("offline");
    expect(await s.c.migrateMemory()).toBe(false);
    expect(m.executeMigration).not.toHaveBeenCalled();
    expect(s.notices.length).toBe(1);
  });
});

describe("查看 a change, 去确认", () => {
  it("botShowAction opens 个性化 with 活动记录 expanded and reveals the row", () => {
    const s = setup();
    s.c.botShowAction("act1");
    expect(s.c.state.tab).toBe("engine");
    expect(s.c.state.personal).toMatchObject({ log: true });
    expect(s.revealed).toEqual(["act:act1"]);
  });

  it("a row older than yesterday opens 更早 too", async () => {
    const s = setup();
    await s.c.init();
    const rsi = s.c.state.rsi;
    if (rsi.kind !== "ready") throw new Error(rsi.kind);
    const old = rsi.value.find((c) => c.status === "personal_accepted")!;
    s.c.showChange(`rsi:${old.patch_id}`);
    expect(s.c.state.personal.older).toBe(true);
  });

  it.each([false, true])("资料更新 · 去确认 opens the new draft after retry (response lost: %s)", async (lost) => {
    const s = setup();
    const card = { suggestion_id: "sg_rv", kind: "source_added", title: "t", why: "w", placement: "today", page_id: null, priority: 50, status: "pending",
      created_at: "2026-10-10T00:00:00Z", expires_at: "2099-01-01T00:00:00Z", trigger_id: null,
      action: { type: "revise_from_source", source_id: "src1", page_ids: ["p1"] } } as unknown as SuggestionOut;
    vi.spyOn(s.api, "botSuggestions").mockResolvedValue([card]);
    vi.spyOn(s.api, "botReact").mockResolvedValue({ ...card, status: "accepted" });
    await s.c.refreshToday(true);
    const revise = { state: "ready" as const, page_id: "p1", run_id: "r1", detail: "", sources: [], sections: [], unchanged: 0, rebuild: false,
      cite_issues: 0, stale: false, practice: null };
    const failed = ledger({ action_id: "fake-rv-src1-0", source: "bot", kind: "page_revise", scope: "page_body", revise: { ...revise, state: "failed" } });
    const actions = vi.spyOn(s.api, "botActions").mockResolvedValue([failed]);
    await s.c.botStart("sg_rv");
    const fresh = { ...failed, action_id: "new-draft", revise };
    actions.mockResolvedValue([fresh, { ...failed, status: "rejected" }]);
    vi.spyOn(s.api, "botRedraft").mockImplementation(() => {
      if (lost) { s.conn.emit("offline"); return Promise.reject(new Error("disconnected")); }
      return Promise.resolve(fresh);
    });
    await s.c.reviseRedraft(failed.action_id, failed.content_hash);
    if (lost) {
      s.conn.emit("online");
      await s.c.retryConnection();
      expect(s.c.state.bot.revise.sg_rv).toBeUndefined();
    } else expect(s.c.state.bot.revise.sg_rv?.actionIds).toEqual([fresh.action_id]);
    const waiting = taskCards(s.c.state).filter((v) => v.batch);
    expect(waiting.map((v) => v.batch!.firstWait)).toEqual([fresh.action_id]);
    const open = vi.spyOn(s.c, "openRevise").mockResolvedValue();
    s.c.botGoConfirm(waiting[0]!.key);
    expect(open).toHaveBeenCalledWith("p1", "new-draft");
    expect(s.c.state.tab).not.toBe("engine");
    s.c.dispose();
  });
});

// ---- a ledger action waiting for a yes / no: on its page, else on 知识图谱 (page-waits.ts) ----
const ledger = (o: Partial<ActionOut> & Pick<ActionOut, "action_id">): ActionOut => ({ draft_hash: "v1", content_hash: "v1",
  kind: "page_merge", scope: "delete_merge", level: "ask", status: "proposed", source: "assistant", summary: "把「方差（旧）」并进这一页", why: "两页内容重复",
  content: {}, page_id: "p1", detail: "", created_at: "2026-10-10T08:00:00Z", decided_at: null, expires_at: null, can_undo: false, diff: [], confirm: false,
  cost_usd: null, made: [], revise: null, result: {}, section_id: null, ...o });

describe("a wait on its page", () => {
  it("the page's bar: summary, ? (why), 确认合并 / 取消 → botDecide; another page's wait and one with no page are not there", async () => {
    const s = setup();
    vi.spyOn(s.api, "botActions").mockResolvedValue([ledger({ action_id: "w1" }), ledger({ action_id: "w2", page_id: "p2" }),
      ledger({ action_id: "w3", page_id: null, kind: "node_split", summary: "把「统计」拆成两个点" })]);
    await s.c.refreshToday(true);
    const decide = vi.spyOn(s.c, "botDecide").mockResolvedValue();
    const hub = { current: s.c, subscribe: (fn: () => void) => s.c.subscribe(fn) };
    const bar = createBar(() => "p1", hub, () => null);
    const bars = [...bar.el.querySelectorAll<HTMLElement>(".ew-revbar")];
    expect(bars.map((b) => b.dataset.wait)).toEqual(["w1"]);
    const b = bars[0]!;
    expect(b.getAttribute("aria-label")).toBe("待确认的建议");
    expect(b.querySelector(".ew-rb-t")?.textContent).toBe("把「方差（旧）」并进这一页");
    expect(b.querySelector(".ew-qtip")).not.toBeNull();
    expect([...b.querySelectorAll(".ew-rb-acts > button")].map((x) => x.textContent)).toEqual(["确认合并", "取消"]);
    b.querySelector<HTMLButtonElement>("[data-action=bot-approve]")!.click();
    b.querySelector<HTMLButtonElement>("[data-action=bot-reject]")!.click();
    expect(decide.mock.calls).toEqual([["w1", "approve", "v1"], ["w1", "reject", "v1"]]);
    // 知识图谱: the wait with no page
    expect(waitBars(s.c.state, null, { botDecide: vi.fn() }).map((x) => x.dataset.wait)).toEqual(["w3"]);
    expect(pageWaitActions(s.c.state, "p2").map((x) => x.action_id)).toEqual(["w2"]);
    s.c.dispose();
  });

  it("decided, the bar goes (an approved row offers only 确认)", async () => {
    const s = setup();
    const spy = vi.spyOn(s.api, "botActions").mockResolvedValue([ledger({ action_id: "w1", status: "approved" })]);
    await s.c.refreshToday(true);
    const hub = { current: s.c, subscribe: (fn: () => void) => s.c.subscribe(fn) };
    const bar = createBar(() => "p1", hub, () => null);
    expect([...bar.el.querySelectorAll(".ew-rb-acts > button")].map((x) => x.textContent)).toEqual(["确认合并"]);
    spy.mockResolvedValue([ledger({ action_id: "w1", status: "executed" })]);
    await s.c.refreshToday(true);
    bar.update();
    expect(bar.el.querySelector(".ew-revbar")).toBeNull();
    s.c.dispose();
  });
});
