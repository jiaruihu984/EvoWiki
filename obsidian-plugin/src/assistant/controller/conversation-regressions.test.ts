/** regression tests: C28 reading attachment detach, C29 multi-account leaks (session/goals/goal-keep), C32 omit turns / reattach backoff / refreshModels, C33 dead summary branch, C34 i18n. */
import { afterEach, describe, expect, it, vi } from "vitest";
import { OfflineError } from "../../api/errors";
import { setUiLanguage } from "../../i18n/index";
import type { GoalApi } from "../../wiki/learn/goal-api";
import type { ProgressOut } from "../../wiki/schema";
import { canSend, type AttachProgress, type AttachmentPort } from "../attachments";
import { parseModelsOut } from "../client";
import { FakeAssistantApi } from "../fake-api";
import { ContractError, parseSessionOut } from "../parse";
import { AssistantRenderer, type AssistantActions, type RenderHooks } from "../render";
import { recordStore, sessionKey, type ActiveNote, type Identity } from "../session-store";
import type { AssistantEvent, ModelsOut, SessionOut } from "../types";
import { AssistantController, RESUME_WAITS_MS } from "./index";

function deferred<T>() {
  let resolve!: (value: T) => void;
  let reject!: (reason?: unknown) => void;
  const promise = new Promise<T>((res, rej) => { resolve = res; reject = rej; });
  return { promise, resolve, reject };
}

const ALICE: Identity = { server: "https://a.invalid", user: "alice" };
const BOB: Identity = { server: "https://b.invalid", user: "bob" };
const PAGE_A: ActiveNote = { kind: "page", pageId: "p1", title: "Page A" };
const PAGE_B: ActiveNote = { kind: "page", pageId: "p2", title: "Page B" };

const DONE_EVENT = {
  type: "done" as const,
  message_id: "m_done",
  tool_calls: 0,
  llm_calls: 1,
  cost_usd: null,
  attachments: [],
  session_attachments: [],
  stopped: false,
  confirmed: false,
};

afterEach(() => {
  setUiLanguage("zh");
});

describe("+ new chat mid-conversation does not freeze reading attachments or leave fresh in unread", () => {
  it("rebinds reading attachment followDraft to fresh session, unlocks send when ready, and removes fresh from unread", async () => {
    const api = new FakeAssistantApi();
    const mem: Record<string, string> = {};
    const store = recordStore(() => mem, () => Promise.resolve());
    const turnGate = deferred<void>();
    const followGate = deferred<void>();
    let emitProgress: ((p: AttachProgress) => void) | null = null;
    let followSignal: AbortSignal | undefined;

    api.sendMessage = vi.fn((_sid: string, _body: unknown, onEvent: (e: AssistantEvent) => void) => {
      onEvent({ type: "text_delta", text: "正在回答…", at: 0 });
      return turnGate.promise.then(() => { onEvent(DONE_EVENT); });
    });

    const attachments: AttachmentPort = {
      upload: vi.fn(() => Promise.resolve({
        id: "src_1",
        title: "notes.pdf",
        kind: "pdf" as const,
        pages: 5,
        status: "reading" as const,
        error: null,
        error_code: null,
        unreadable_pages: [],
        progress: { stage: "parse" as const, done: 1, total: 5, message: "reading" },
        note: null,
        origin: null,
        created_at: "2026-12-22T00:00:00Z",
        deleted: false,
        uses: [],
        can_retry: false,
      })),
      follow: vi.fn((_sourceId, onProgress, signal) => {
        emitProgress = onProgress;
        followSignal = signal;
        return followGate.promise;
      }),
    };

    let seq = 0;
    const ctl = new AssistantController({
      api,
      store,
      identity: () => ALICE,
      newId: () => `id_${++seq}`,
      attachments,
    });

    ctl.show(PAGE_A);
    ctl.setDraft("先问个问题");
    const firstTurn = ctl.send();
    await vi.waitFor(() => expect(ctl.state.conv?.sessionId).toBe("ses_fake_1"));
    expect(ctl.state.conv?.busy).toBe(true);
    // Stored session id exists in store when + is clicked
    expect(store.get(ctl.state.conv!.key)).toBe("ses_fake_1");

    // Add a file while the first turn is busy; it uploads and enters "reading"
    const file = new File([new Uint8Array([1, 2, 3])], "notes.pdf", { type: "application/pdf" });
    const addWork = ctl.addFiles([file]);
    await vi.waitFor(() => expect(emitProgress).not.toBeNull());
    expect(ctl.state.conv!.attachments[0]!.status).toBe("reading");

    // Click + mid-conversation -> detaches busy conversation and creates fresh
    await ctl.newSession();
    const fresh = ctl.state.conv!;
    expect(fresh.sessionId).toBeNull();
    expect(fresh.attachments).toHaveLength(1);
    expect(fresh.attachments[0]!.status).toBe("reading");
    expect(canSend(fresh)).toBe(false);
    expect(followSignal?.aborted).toBe(false);

    // Progress arrives AFTER detach: must NOT abort, must complete to "ready" in fresh
    emitProgress!({ kind: "progress", done: 3, total: 5 });
    expect(followSignal?.aborted).toBe(false);
    expect(fresh.attachments[0]!.progress).toEqual({ done: 3, total: 5 });

    emitProgress!({ kind: "done", status: "ready" });
    followGate.resolve();
    await addWork;

    expect(fresh.attachments[0]!.status).toBe("ready");
    expect(canSend(fresh)).toBe(true);

    // fresh must NOT be in ctx.unread: switching away and back must NOT trigger getSession
    ctl.show(PAGE_B);
    ctl.show(PAGE_A);
    expect(ctl.state.conv).toBe(fresh);
    expect(api.calls.getSession).toHaveLength(0);

    turnGate.resolve();
    await firstTurn;
  });
});

describe("multi-account state isolation across session.ts, goals.ts, and goal-keep.ts", () => {
  it("session.ts identityChanged clears heldPage, heldFrom, lastRun, savedLast, and selectionDone", () => {
    let id: Identity = ALICE;
    const api = new FakeAssistantApi();
    const mem: Record<string, string> = {};
    let seq = 0;
    const ctl = new AssistantController({
      api,
      store: recordStore(() => mem, () => Promise.resolve()),
      identity: () => id,
      newId: () => `id_${++seq}`,
    });

    ctl.show(PAGE_A);
    // Set heldFrom via attachQuote on PAGE_B while PAGE_A was active
    ctl.attachQuote(PAGE_B, { text: "摘录", heading: null });
    expect(ctl.state.active).toEqual(PAGE_B);
    // Clear the manual quote so live selection can attach and set selectionDone
    ctl.removeQuote();

    // Set selectionDone by dismissing a live selection
    ctl.selectionChanged({ text: "选中片段", heading: null });
    expect(ctl.state.conv?.quote?.text).toBe("选中片段");
    ctl.removeQuote();
    // Same selection on A is suppressed while selectionDone holds it
    ctl.selectionChanged({ text: "选中片段", heading: null });
    expect(ctl.state.conv?.quote).toBeNull();

    // Switch A -> B: heldFrom must be cleared so show(PAGE_B) runs for Bob, and selectionDone must be cleared
    id = BOB;
    ctl.identityChanged();
    expect(ctl.state.conv?.key).toBe(sessionKey(BOB, PAGE_B));

    // Selecting the same text on Bob works immediately (selectionDone was cleared)
    ctl.selectionChanged({ text: "选中片段", heading: null });
    expect(ctl.state.conv?.quote?.text).toBe("选中片段");

    // Switching back to PAGE_A on Bob works immediately (heldPage/heldFrom do not trap Bob)
    ctl.show(PAGE_A);
    expect(ctl.state.active).toEqual(PAGE_A);
    expect(ctl.state.conv?.key).toBe(sessionKey(BOB, PAGE_A));
  });

  it("goals.ts pendingGoal returns null after A -> B -> A switch during restore", async () => {
    let id: Identity = ALICE;
    let extGen = 1;
    const api = new FakeAssistantApi();
    const restoreGate = deferred<SessionOut>();
    const getSessionSpy = vi.fn(() => restoreGate.promise);
    api.getSession = getSessionSpy;

    const freeKeyA = sessionKey(ALICE, { kind: "free" });
    const mem: Record<string, string> = { [freeKeyA]: "ses_goal_a" };
    let seq = 0;
    const ctl = new AssistantController({
      api,
      store: recordStore(() => mem, () => Promise.resolve()),
      identity: () => id,
      accountGen: () => extGen,
      newId: () => `id_${++seq}`,
    });

    const pending = ctl.pendingGoal();
    await vi.waitFor(() => expect(getSessionSpy).toHaveBeenCalledTimes(1));

    // Switch A -> B -> A while restore is still pending
    id = BOB; extGen++; ctl.identityChanged();
    id = ALICE; extGen++; ctl.identityChanged();

    restoreGate.resolve({
      session_id: "ses_goal_a",
      page_id: null,
      recap: null,
      messages: [
        { message_id: "u1", role: "user", text: "学量子力学", sources: [], proposals: [], actions: [], selection: null, tools: [], attachments: [], rating: null, asks: [], draft_id: null, intent: "learn_goal", card_at: null, stopped: false },
        { message_id: "a1", role: "assistant", text: "好的", sources: [], proposals: [], actions: ["act_g1"], selection: null, tools: [], attachments: [], rating: null, asks: [], draft_id: null, intent: null, card_at: null, stopped: false },
      ],
      decisions: [],
      proposals: [],
      actions: [{
        action_id: "act_g1", content_hash: "h1", kind: "goal_new", title: "「量子力学」分成 2 块",
        goal_title: "量子力学", items: [{ key: "b1", title: "基础", page_id: null, covers: null, n: null, level: null }],
        status: "proposed", confirm: true, can_undo: false, detail: "", replaces: "", result: {}, page_id: null, section_id: null,
      }],
      visuals: [],
      gone_sources: [],
    });

    await expect(pending).resolves.toBeNull();
  });

  it("goals.ts followDiagnosis aborts after A -> B -> A switch during getDraft", async () => {
    let id: Identity = ALICE;
    let extGen = 1;
    const draftGate = deferred<{ map_id: string | null }>();
    const getDraftSpy = vi.fn(() => draftGate.promise);
    const goalApi = {
      getDraft: getDraftSpy,
      getMap: vi.fn(),
      getPath: vi.fn(),
    } as unknown as GoalApi;

    const api = new FakeAssistantApi();
    api.messageReplies.push({
      events: [
        { type: "ask", call_id: "ask_1", kind: "ask_check", payload: { question: "会吗？", options: ["会", "不会"], draft_id: "d_follow" } },
        DONE_EVENT,
      ],
    });

    const mem: Record<string, string> = {};
    let seq = 0;
    const ctl = new AssistantController({
      api,
      store: recordStore(() => mem, () => Promise.resolve()),
      identity: () => id,
      accountGen: () => extGen,
      newId: () => `id_${++seq}`,
      goals: {
        api: () => goalApi,
        writeFirstPage: vi.fn(() => Promise.resolve()),
      },
    });

    ctl.show(PAGE_A);
    ctl.setDraft("接着学这个目标");
    await ctl.send();
    await vi.waitFor(() => expect(getDraftSpy).toHaveBeenCalledWith("d_follow"));

    // Switch A -> B -> A while getDraft is in flight
    id = BOB; extGen++; ctl.identityChanged();
    id = ALICE; extGen++; ctl.identityChanged();

    draftGate.resolve({ map_id: "map_stale" });
    for (let i = 0; i < 4; i++) await Promise.resolve();

    expect(ctl.currentGoal()).toBeNull();
    expect(ctl.goalRun("map:map_stale")).toBeUndefined();
  });

  it("goal-keep.ts resumeGoal and openGoal ignore late responses across A -> B -> A switch", async () => {
    let id: Identity = ALICE;
    let extGen = 1;
    const progressGate = deferred<ProgressOut>();
    const mapGate = deferred<unknown>();
    const progressSpy = vi.fn(() => progressGate.promise);
    const getMapSpy = vi.fn(() => mapGate.promise);
    const goalApi = {
      progress: progressSpy,
      getMap: getMapSpy,
      getDraft: vi.fn(),
      getPath: vi.fn(),
    } as unknown as GoalApi;

    const mem: Record<string, string> = {};
    const savedLastCalls: string[] = [];
    let seq = 0;
    const ctl = new AssistantController({
      api: new FakeAssistantApi(),
      store: recordStore(() => mem, () => Promise.resolve()),
      identity: () => id,
      accountGen: () => extGen,
      newId: () => `id_${++seq}`,
      goals: {
        api: () => goalApi,
        writeFirstPage: vi.fn(() => Promise.resolve()),
        lastGoal: { load: () => null, save: (runId) => { savedLastCalls.push(runId); } },
      },
    });

    // 1. resumeGoal across A -> B -> A
    const resuming = ctl.resumeGoal();
    await vi.waitFor(() => expect(progressSpy).toHaveBeenCalledTimes(1));

    id = BOB; extGen++; ctl.identityChanged();
    id = ALICE; extGen++; ctl.identityChanged();

    progressGate.resolve({
      today: { kind: "writing", map_id: "map_alice_old", draft_id: "d_old", title: "Old Goal" },
    } as unknown as ProgressOut);
    await expect(resuming).resolves.toBeNull();
    expect(ctl.currentGoal()).toBeNull();
    expect(savedLastCalls).toEqual([]);

    // 2. openGoal across A -> B -> A
    const opening = ctl.openGoal("map_a2");
    await vi.waitFor(() => expect(getMapSpy).toHaveBeenCalledTimes(1));
    expect(ctl.currentGoal()).not.toBeNull();

    id = BOB; extGen++; ctl.identityChanged();
    // identityChanged must clear lastRun and savedLast!
    expect(ctl.currentGoal()).toBeNull();
    id = ALICE; extGen++; ctl.identityChanged();
    expect(ctl.currentGoal()).toBeNull();

    mapGate.resolve({ id: "map_a2", title: "Goal 2", regions: [] });
    await expect(opening).resolves.toBeNull();
    expect(ctl.currentGoal()).toBeNull();
  });
});

describe("omit_* after failed user turn, reattach backoff retry, and refreshModels", () => {
  it("turnsFrom closes an unanswered user turn before rendering omit_* as a standalone notice", async () => {
    const api = new FakeAssistantApi();
    const mem: Record<string, string> = { [sessionKey(ALICE, PAGE_A)]: "ses_omit" };
    api.sessionOuts.set("ses_omit", {
      session_id: "ses_omit",
      page_id: "p1",
      recap: null,
      messages: [
        { message_id: "u_failed", role: "user", text: "失败的提问", sources: [], proposals: [], actions: [], selection: null, tools: [], attachments: [], rating: null, asks: [], draft_id: null, intent: null, card_at: null, stopped: false },
        { message_id: "omit_compacted_1", role: "assistant", text: "更早的 3 轮对话已省略", sources: [], proposals: [], actions: [], selection: null, tools: [], attachments: [], rating: null, asks: [], draft_id: null, intent: null, card_at: null, stopped: false },
        { message_id: "u2", role: "user", text: "后续问题", sources: [], proposals: [], actions: [], selection: null, tools: [], attachments: [], rating: null, asks: [], draft_id: null, intent: null, card_at: null, stopped: false },
        { message_id: "a2", role: "assistant", text: "正常回答", sources: [], proposals: [], actions: [], selection: null, tools: [], attachments: [], rating: null, asks: [], draft_id: null, intent: null, card_at: null, stopped: false },
      ],
      decisions: [],
      proposals: [],
      actions: [],
      visuals: [],
      gone_sources: [],
    });

    let seq = 0;
    const ctl = new AssistantController({
      api,
      store: recordStore(() => mem, () => Promise.resolve()),
      identity: () => ALICE,
      newId: () => `t_${++seq}`,
    });

    ctl.show(PAGE_A);
    await vi.waitFor(() => expect(ctl.state.conv?.restore).toBe("none"));

    const turns = ctl.state.conv!.turns;
    expect(turns).toHaveLength(3);
    expect(turns[0]).toMatchObject({ question: "失败的提问", answer: "", answerId: null });
    expect(turns[1]).toMatchObject({ question: "", answer: "更早的 3 轮对话已省略", answerId: null });
    expect(turns[2]).toMatchObject({ question: "后续问题", answer: "正常回答", answerId: "a2" });
  });

  it("reattach wires onId and retries with bounded exponential backoff on transient SSE drops", async () => {
    const api = new FakeAssistantApi();
    const waits: number[] = [];
    const mem: Record<string, string> = { [sessionKey(ALICE, PAGE_A)]: "ses_reattach" };
    api.sessionOuts.set("ses_reattach", {
      session_id: "ses_reattach",
      page_id: "p1",
      recap: null,
      messages: [
        { message_id: "u_live", role: "user", text: "还在生成的问题", sources: [], proposals: [], actions: [], selection: null, tools: [], attachments: [], rating: null, asks: [], draft_id: null, intent: null, card_at: null, stopped: false },
      ],
      decisions: [],
      proposals: [],
      actions: [],
      visuals: [],
      gone_sources: [],
    });

    api.resumeReplies.push(
      { eventsThenThrow: [{ type: "text_delta", text: "第一段", at: 0 }], error: new OfflineError(), lastId: "u_live:2" },
      { throws: new OfflineError() },
      { events: [{ type: "text_delta", text: "第一段和第二段", at: 0 }, DONE_EVENT], lastId: "u_live:3" },
    );

    let seq = 0;
    const ctl = new AssistantController({
      api,
      store: recordStore(() => mem, () => Promise.resolve()),
      identity: () => ALICE,
      newId: () => `t_${++seq}`,
      sleep: (ms) => { waits.push(ms); return Promise.resolve(); },
    });

    ctl.show(PAGE_A);
    await vi.waitFor(() => expect(ctl.state.conv?.turns[0]?.status).toBe("done"));

    expect(api.resumed).toEqual([
      { sessionId: "ses_reattach", lastEventId: "u_live:0" },
      { sessionId: "ses_reattach", lastEventId: "u_live:2" },
      { sessionId: "ses_reattach", lastEventId: "u_live:2" },
    ]);
    expect(waits).toEqual([RESUME_WAITS_MS[0], RESUME_WAITS_MS[1]]);
    expect(ctl.state.conv!.turns[0]).toMatchObject({ answer: "第一段和第二段", error: null, status: "done" });
    expect(ctl.state.conv!.busy).toBe(false);
  });

  it("AssistantController.refreshModels reloads catalog from server or applies pushed catalog directly", async () => {
    const catalog1: ModelsOut = { models: [], by_provider: {}, current: null, reasoning: null, areas: [] };
    const catalog2: ModelsOut = {
      models: [{
        id: "openai/gpt-5", name: "GPT-5", label: "GPT-5", provider: "openai", provider_name: "OpenAI",
        vision: true, supports_vision: true, priced: true, configured: true, available: true, reason: "",
        disabled_reason: null, levels: [{ reasoning: "low", name: "Low" }], reasoning_levels: ["low"],
      }],
      by_provider: {},
      current: "openai/gpt-5",
      reasoning: "low",
      areas: [],
    };
    const listModels = vi.fn().mockResolvedValueOnce(catalog1).mockResolvedValueOnce(catalog2);
    const api = Object.assign(new FakeAssistantApi(), { listModels });
    const mem: Record<string, string> = {};
    const ctl = new AssistantController({
      api,
      store: recordStore(() => mem, () => Promise.resolve()),
      identity: () => ALICE,
      newId: () => "id1",
    });

    await ctl.loadModels();
    expect(ctl.state.models?.current).toBeNull();

    await ctl.refreshModels();
    expect(ctl.state.models?.current).toBe("openai/gpt-5");
    expect(listModels).toHaveBeenCalledTimes(2);

    await ctl.refreshModels(catalog1);
    expect(ctl.state.models?.current).toBeNull();
    expect(listModels).toHaveBeenCalledTimes(2);
  });
});

describe("parseSessionOut dead summary removal and assistant i18n reactivity", () => {
  it("parseSessionOut rejects unknown legacy summary field", () => {
    expect(() => parseSessionOut({ session_id: "s1", page_id: null, summary: "legacy", messages: [] })).toThrow(ContractError);
  });

  it("parseModelsOut normalizes reasoning_levels dynamically by UI language", () => {
    const raw = {
      models: [{
        id: "openai/gpt-5",
        label: "GPT-5",
        provider: "openai",
        provider_name: "OpenAI",
        supports_vision: true,
        disabled_reason: null,
        reasoning_levels: ["none", "low", "medium", "high", "xhigh"],
      }],
      current: "openai/gpt-5",
      reasoning: "low",
      areas: [],
    };
    setUiLanguage("zh");
    const parsed = parseModelsOut(raw);
    expect(parsed.models[0]!.levels.map((l) => l.name)).toEqual(["关闭", "低", "中", "高", "很高"]);
    setUiLanguage("en");
    expect(parsed.models[0]!.levels.map((l) => l.name)).toEqual(["Off", "Low", "Medium", "High", "Very high"]);
  });

  it("ThreadView summary and ComposerView data-drop update reactively on language change", () => {
    const acts: AssistantActions = {
      send: vi.fn(), sendEdit: vi.fn(), setDraft: vi.fn(), removeQuote: vi.fn(), retry: vi.fn(),
      decide: vi.fn(), undoProposal: vi.fn(), newSession: vi.fn(), reload: vi.fn(),
      toggleHistory: vi.fn(), searchHistory: vi.fn(), reloadHistory: vi.fn(), resume: vi.fn(),
      openSource: vi.fn(), addFiles: vi.fn(), dropLibrary: vi.fn(), removeAttachment: vi.fn(),
      confirmAction: vi.fn(), cancelAction: vi.fn(), undoAction: vi.fn(), moveDraft: vi.fn(),
      removeDraft: vi.fn(), addDraft: vi.fn(), showPage: vi.fn(), showInParams: vi.fn(),
      answerQuiz: vi.fn(), nextQuiz: vi.fn(), rate: vi.fn(),
    };
    const hooks: RenderHooks = { renderMarkdown: (el, md) => { el.textContent = md; }, conceptName: (id) => id };
    const r = new AssistantRenderer(acts, hooks);
    const conv = {
      key: "k1",
      target: { kind: "free" as const },
      sessionId: "s1",
      turns: [],
      draft: "",
      quote: null,
      busy: false,
      attachments: [],
      restore: "none" as const,
      recap: { understood: ["方差"], unclear: [], edits: [] },
    };
    const state = {
      configured: true,
      active: { kind: "none" as const },
      conv,
      focusTick: 0,
      history: { open: false, q: "", status: "ready" as const, items: [], error: "", notice: "", deleting: [] },
      reviewTick: 0,
      writes: new Map(),
      written: new Set<string>(),
      canAttach: true,
      models: null,
      canStop: false,
      forget: null,
    };

    setUiLanguage("zh");
    r.update(state);
    expect(r.root.dataset.drop).toBe("拖放到此处");
    expect(r.root.querySelector("details")?.textContent).toContain("已理解的");

    setUiLanguage("en");
    r.languageChanged();
    r.update(state);
    expect(r.root.dataset.drop).toBe("Drop here");
    expect(r.root.querySelector("details")?.textContent).toContain("Understood");
  });
});
