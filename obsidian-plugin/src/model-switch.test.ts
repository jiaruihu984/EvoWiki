import { expect, it, vi } from "vitest";
import { parseModelsOut } from "./assistant/client";
import { buildGoalRunCard } from "./assistant/goal-run-card";
import { ERROR_TEXT, isModelFailure, writeFailureText } from "./wiki/format";
import type { GoalRun } from "./assistant/goal-run";
import { cardActions } from "../test/card-rig";
import { AssistantRenderer } from "./assistant/render";
import { failTurn, newTurn } from "./assistant/turn";
import type { AssistantState } from "./assistant/controller";

it("contract C3 model names (label / supports_vision / reasoning_levels / disabled_reason) read as the plugin's own", () => {
  const out = parseModelsOut({ current: null, reasoning: null, areas: [], models: [
    { id: "gemini/g", provider: "gemini", label: "Gemini G", supports_vision: true, priced: true, reasoning_levels: ["low", "high"], disabled_reason: null },
    { id: "openai/o", provider: "openai", label: "O", supports_vision: false, priced: true, reasoning_levels: [], disabled_reason: "未配置 API key" }] });
  expect(out.models[0]).toMatchObject({ name: "Gemini G", vision: true, available: true, reason: "", levels: [{ reasoning: "low", name: "低" }, { reasoning: "high", name: "高" }] });
  expect(out.models[1]).toMatchObject({ available: false, reason: "未配置 API key", provider_name: "openai" });
});

it("a write that failed for a rate limit, a retired model or used-up quota says so", () => {
  expect(writeFailureText("rate_limited")).toContain("429");
  expect(writeFailureText("model_unavailable")).toContain("404");
  expect(writeFailureText("quota_exhausted")).toContain("额度");
  expect(writeFailureText("llm_failed")).toBe(ERROR_TEXT.llm_failed);
  expect(isModelFailure("rate_limited")).toBe(true);
});

it("a failed goal write from a model failure offers 切换模型 for the page model; other failures do not", () => {
  const run = (text: string) => ({ view: () => ({ kind: "failed", text }), actionId: "g1" }) as unknown as GoalRun;
  const hooks = { pick: vi.fn(), skip: vi.fn(), retry: vi.fn(), showPage: vi.fn(), switchModel: vi.fn() };
  const card = buildGoalRunCard(run(ERROR_TEXT.llm_failed), hooks)!;
  card.querySelector<HTMLButtonElement>("[data-action=switch-model]")!.click();
  expect(hooks.switchModel).toHaveBeenCalledTimes(1);
  expect(buildGoalRunCard(run("没找到"), hooks)!.querySelector("[data-action=switch-model]")).toBeNull();
});

it("a text-only model given an image (needs_vision) offers 切换模型, 打开模型设置 and 重试", () => {
  const t = newTurn("t1", "这张图", null, []);
  failTurn(t, { kind: "event", code: "needs_vision", retryable: false, detail: "x" });
  const actions = { ...Object.fromEntries(["send", "sendEdit", "setDraft", "removeQuote", "retry", "decide", "newSession", "reload", "toggleHistory", "searchHistory", "reloadHistory", "resume", "openSource", "addFiles", "dropLibrary", "removeAttachment", "pickModel"].map((k) => [k, vi.fn()])), toggleModels: vi.fn(), openVisionModel: vi.fn(), ...cardActions() };
  const r = new AssistantRenderer(actions as never, { renderMarkdown: vi.fn(), conceptName: (id: string) => id });
  const conv = { key: "k", target: { kind: "free" }, sessionId: "s", turns: [t], draft: "", quote: null, busy: false, attachments: [], restore: "none", recap: null };
  r.update({ configured: true, active: { kind: "none" }, conv, focusTick: 0, history: { open: false, q: "", status: "loading", items: [], error: "", notice: "", deleting: [] }, writes: new Map(), canAttach: true } as unknown as AssistantState);
  r.root.querySelector<HTMLButtonElement>("[data-action=switch-model]")!.click();
  expect(actions.toggleModels).toHaveBeenCalledWith(true);
  r.root.querySelector<HTMLButtonElement>("[data-action=open-model-settings]")!.click();
  expect(actions.openVisionModel).toHaveBeenCalledTimes(1);
  expect(r.root.querySelector(".ew-amsg > .ew-muted .ew-btn.ew-link")!.textContent).toBe("重试");
});
