// AssistantRenderer.dispose(): the panel left the screen, so the dialogs and menus it put outside its own root go with it.
import { afterEach, describe, expect, it, vi } from "vitest";
import { cardActions } from "../../test/card-rig";
import type { AssistantState, Conversation, HistoryState } from "./controller";
import { type AssistantActions, AssistantRenderer } from "./render";
import type { ForgetPreviewOut, ModelsOut, SessionSummaryOut } from "./types";

const PREVIEW: ForgetPreviewOut = { rules: [], facts: [], tainted_sessions: [], memory_counts: { episodes: 0, items: 0, tainted_turns: 0 }, materials: [], note: "" };
const V4 = { id: "deepseek/v4", name: "V4", label: "V4", provider: "deepseek", provider_name: "DeepSeek", vision: false, supports_vision: false, priced: true, configured: true, available: true, reason: "", disabled_reason: null, levels: [{ reasoning: "high", name: "高" }], reasoning_levels: ["high"] };
const MODELS: ModelsOut = { current: "deepseek/v4", reasoning: "high", areas: [], models: [V4], by_provider: { deepseek: [V4] } };
const ROW: SessionSummaryOut = { session_id: "c1", title: "一个对话", page_id: null, page_title: "页", note_concept_id: null, created_at: "2026-10-28T10:05:00Z", last_activity_at: "2026-10-28T10:05:00Z", message_count: 2 };
const HIST: HistoryState = { open: true, q: "", status: "ready", items: [ROW], error: "", notice: "", deleting: [] };
const conv: Conversation = { key: "k", target: { kind: "free" }, sessionId: "s", turns: [], draft: "", quote: null, busy: false, attachments: [], restore: "none", recap: null };
const state = (over: Partial<AssistantState> = {}): AssistantState =>
  ({ configured: true, active: { kind: "none" }, conv, focusTick: 0, history: HIST, writes: new Map(), canAttach: true, ...over });
const actions = (): AssistantActions & Record<string, ReturnType<typeof vi.fn>> => ({
  send: vi.fn(), sendEdit: vi.fn(), setDraft: vi.fn(), removeQuote: vi.fn(), retry: vi.fn(), decide: vi.fn(), newSession: vi.fn(), reload: vi.fn(),
  toggleHistory: vi.fn(), searchHistory: vi.fn(), reloadHistory: vi.fn(), resume: vi.fn(), openSource: vi.fn(), addFiles: vi.fn(), dropLibrary: vi.fn(),
  removeAttachment: vi.fn(), openForget: vi.fn(), pickForget: vi.fn(), closeForget: vi.fn(), confirmForget: vi.fn(), toggleModels: vi.fn(), pickModel: vi.fn(),
  ...cardActions() }) as never;
const hooks = { renderMarkdown: vi.fn(), conceptName: (id: string) => id };
afterEach(() => { document.body.replaceChildren(); });

describe("AssistantRenderer.dispose()", () => {
  it("takes down the delete dialog on the document, its Esc handler, the ⋯ menu and the model menu's document listeners", () => {
    const act = actions();
    const r = new AssistantRenderer(act, hooks);
    document.body.append(r.root);
    r.update(state({ models: { list: MODELS.models, current: MODELS.current, reasoning: MODELS.reasoning, open: true },
      forget: { sessionId: "c1", title: "一个对话", preview: PREVIEW, picks: { revokeRuleIds: [], revokeFactKeys: [], deleteSourceIds: [] }, busy: false } }));
    r.root.querySelector<HTMLButtonElement>(".ew-more")!.click();
    expect(document.querySelector(".ew-layer .ew-modal")).not.toBeNull();
    expect(r.root.querySelector(".ew-menu")).not.toBeNull();
    // while it is up, Esc reaches the dialog and a click anywhere reaches the model menu
    document.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape" }));
    expect(act.closeForget).toHaveBeenCalledTimes(1);
    document.dispatchEvent(new MouseEvent("click", { bubbles: true }));
    expect(act.toggleModels).toHaveBeenCalledTimes(1);
    const seen = vi.mocked(act.toggleModels!).mock.calls.length;

    r.dispose();
    expect(document.querySelector(".ew-layer")).toBeNull();
    expect(r.root.querySelector(".ew-menu")).toBeNull();
    expect(r.root.querySelector(".ew-mmenu")).toBeNull();
    // nothing of the disposed panel answers the document any more
    document.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape" }));
    document.dispatchEvent(new MouseEvent("click", { bubbles: true }));
    expect(act.closeForget).toHaveBeenCalledTimes(1);
    expect(vi.mocked(act.toggleModels!).mock.calls.length).toBe(seen);
  });
});
