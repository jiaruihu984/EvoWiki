/** b tests: structured visual preview cards in chat (outside safe-markdown), disposal, fallback & insert action. */
import { afterEach, describe, expect, it, vi } from "vitest";
import { setUiLanguage } from "../i18n/index";
import { parseEvent } from "./parse";
import { applyEvent, newTurn } from "./turn";
import { AssistantRenderer, type AssistantActions, type RenderHooks } from "./render";
import type { AssistantState, Conversation } from "./controller";

const SAMPLE_BLOCK = {
  type: "evoui",
  title: "波动演示",
  question: "看振幅变化",
  state: { a: 1 },
  derived: {},
  body: { kind: "box", children: [{ kind: "text", text: "{a}" }] },
  fallback: "振幅文字回退说明",
};

function stubActions(overrides: Partial<AssistantActions> = {}): AssistantActions {
  return {
    send: vi.fn(), sendEdit: vi.fn(), setDraft: vi.fn(), removeQuote: vi.fn(), retry: vi.fn(),
    decide: vi.fn(), undoProposal: vi.fn(), insertVisual: vi.fn(),
    newSession: vi.fn(), reload: vi.fn(), toggleHistory: vi.fn(), searchHistory: vi.fn(),
    reloadHistory: vi.fn(), resume: vi.fn(), openSource: vi.fn(), addFiles: vi.fn(),
    dropLibrary: vi.fn(), removeAttachment: vi.fn(), confirmAction: vi.fn(), cancelAction: vi.fn(),
    undoAction: vi.fn(), moveDraft: vi.fn(), removeDraft: vi.fn(), addDraft: vi.fn(),
    showPage: vi.fn(), showInParams: vi.fn(), answerQuiz: vi.fn(), nextQuiz: vi.fn(),
    rate: vi.fn(),
    ...overrides,
  };
}

function makeState(conv: Conversation, activePageId: string | null = "p1"): AssistantState {
  return {
    configured: true,
    active: activePageId ? { kind: "page", pageId: activePageId, title: "页面" } : { kind: "none" },
    conv,
    focusTick: 0,
    history: { open: false, q: "", status: "ready", items: [], error: "", notice: "", deleting: [] },
    reviewTick: 0,
    writes: new Map(),
    written: new Set(),
    canAttach: true,
    models: null,
    canStop: false,
    forget: null,
  };
}

describe("G4.4b chat visual preview card", () => {
  it("parses visual SSE events strictly and folds into turn.visuals", () => {
    const ev = parseEvent("visual", {
      type: "visual",
      visual_id: "vis_1",
      title: "波动演示",
      block: SAMPLE_BLOCK,
      fallback: "振幅文字回退说明",
      page_id: "p1",
      section_id: "s1",
    });
    expect(ev?.type).toBe("visual");
    const t = newTurn("t1", "画个波动图", null);
    applyEvent(t, ev!);
    // Deduplicates duplicate visual_id
    applyEvent(t, ev!);
    expect(t.visuals).toHaveLength(1);
    expect(t.visuals[0]!.visualId).toBe("vis_1");
    expect(t.visuals[0]!.status).toBe("idle");
  });

  it("mounts visual card OUTSIDE .answer markdown, wires insert button, and disposes cleanly", () => {
    const disposeSpy = vi.fn();
    const mountVisual = vi.fn((el: HTMLElement, _json: string) => {
      const iframe = document.createElement("iframe");
      iframe.className = "evoui-sandbox-frame";
      el.append(iframe);
      return disposeSpy;
    });
    const acts = stubActions();
    const hooks: RenderHooks = {
      renderMarkdown: (el, md) => { el.textContent = md; },
      conceptName: (id) => id,
      mountVisual,
    };
    const renderer = new AssistantRenderer(acts, hooks);
    const t = newTurn("t1", "画图", null);
    applyEvent(t, { type: "text_delta", text: "这是互动说明。", at: null });
    applyEvent(t, {
      type: "visual",
      visual_id: "vis_1",
      title: "波动演示",
      block: SAMPLE_BLOCK,
      fallback: "振幅文字回退说明",
      page_id: "p1",
      section_id: "s1",
    });
    applyEvent(t, { type: "done", message_id: "m1", tool_calls: 1, llm_calls: 1, cost_usd: null, attachments: [], session_attachments: [], stopped: false, confirmed: false });

    const conv: Conversation = {
      key: "k1", target: { kind: "page", pageId: "p1", title: "页面" }, sessionId: "ses_1",
      turns: [t], draft: "", quote: null, busy: false, attachments: [], restore: "none", recap: null,
    };
    renderer.update(makeState(conv, "p1"));

    // Card is mounted as a sibling outside `.answer` so safe-markdown DOMPurify never strips its iframe
    const card = renderer.root.querySelector(".ew-visual-card");
    expect(card).not.toBeNull();
    expect(card?.closest(".answer")).toBeNull();
    expect(card?.querySelector("iframe.evoui-sandbox-frame")).not.toBeNull();
    expect(mountVisual).toHaveBeenCalledTimes(1);

    // Clicking 「插入当前页面」 triggers actions.insertVisual
    const btn = card?.querySelector<HTMLButtonElement>(".ew-visual-insert");
    expect(btn?.disabled).toBe(false);
    btn?.click();
    expect(acts.insertVisual).toHaveBeenCalledWith("t1", "vis_1");

    // Renderer disposal cleans up active sandboxed visual mounts
    renderer.dispose();
    expect(disposeSpy).toHaveBeenCalledTimes(1);
  });

  it("falls back to static fallback text when mountVisual is absent or throws", () => {
    const renderer = new AssistantRenderer(stubActions(), {
      renderMarkdown: (el, md) => { el.textContent = md; },
      conceptName: (id) => id,
      mountVisual: () => { throw new Error("frame failed"); },
    });
    const t = newTurn("t1", "画图", null);
    applyEvent(t, {
      type: "visual",
      visual_id: "vis_fb",
      title: "波动演示",
      block: SAMPLE_BLOCK,
      fallback: "振幅文字回退说明",
      page_id: "p1",
      section_id: null,
    });
    t.status = "done";
    const conv: Conversation = {
      key: "k1", target: { kind: "page", pageId: "p1", title: "页面" }, sessionId: "ses_1",
      turns: [t], draft: "", quote: null, busy: false, attachments: [], restore: "none", recap: null,
    };
    renderer.update(makeState(conv, "p1"));

    const fb = renderer.root.querySelector(".ew-visual-fallback");
    expect(fb?.textContent).toBe("振幅文字回退说明");
  });

  afterEach(() => {
    setUiLanguage("zh");
  });

  it("keeps the EvoUI iframe mounted across 10 streaming text_delta updates without calling disposeVisual, and updates insert button in place (i18n)", () => {
    const disposeSpy = vi.fn();
    const mountVisual = vi.fn((el: HTMLElement, _json: string) => {
      const iframe = document.createElement("iframe");
      iframe.className = "evoui-sandbox-frame";
      el.append(iframe);
      return disposeSpy;
    });
    const acts = stubActions();
    const hooks: RenderHooks = {
      renderMarkdown: (el, md) => { el.textContent = md; },
      conceptName: (id) => id,
      mountVisual,
    };
    const renderer = new AssistantRenderer(acts, hooks);
    const t = newTurn("t1", "画图并解释", null);
    applyEvent(t, { type: "text_delta", text: "开场白：", at: null });
    applyEvent(t, {
      type: "visual",
      visual_id: "vis_stream",
      title: "波动演示",
      block: SAMPLE_BLOCK,
      fallback: "振幅文字回退说明",
      page_id: "p1",
      section_id: "s1",
    });

    const conv: Conversation = {
      key: "k1", target: { kind: "page", pageId: "p1", title: "页面" }, sessionId: "ses_1",
      turns: [t], draft: "", quote: null, busy: true, attachments: [], restore: "none", recap: null,
    };
    renderer.update(makeState(conv, "p1"));

    const initialIframe = renderer.root.querySelector("iframe.evoui-sandbox-frame");
    expect(initialIframe).not.toBeNull();
    expect(mountVisual).toHaveBeenCalledTimes(1);
    expect(disposeSpy).toHaveBeenCalledTimes(0);

    // Simulate 10 streaming text_delta tokens arriving while the visual card is already mounted
    for (let i = 1; i <= 10; i++) {
      applyEvent(t, { type: "text_delta", text: ` 第${i}段`, at: null });
      renderer.update(makeState(conv, "p1"));
    }

    expect(mountVisual).toHaveBeenCalledTimes(1);
    expect(disposeSpy).toHaveBeenCalledTimes(0);
    expect(renderer.root.querySelector("iframe.evoui-sandbox-frame")).toBe(initialIframe);

    // Transitioning to done and updating visual insert status must also reuse the iframe in place
    applyEvent(t, {
      type: "done", message_id: "m1", tool_calls: 1, llm_calls: 1, cost_usd: null,
      attachments: [], session_attachments: [], stopped: false, confirmed: false,
    });
    conv.busy = false;
    renderer.update(makeState(conv, "p1"));
    expect(mountVisual).toHaveBeenCalledTimes(1);
    expect(disposeSpy).toHaveBeenCalledTimes(0);

    const btn = renderer.root.querySelector<HTMLButtonElement>(".ew-visual-insert")!;
    expect(btn.textContent).toBe("插入当前页面");
    setUiLanguage("en");
    expect(btn.textContent).toBe("Insert into current page");

    t.visuals[0]!.status = "inserting";
    t.rev++;
    renderer.update(makeState(conv, "p1"));
    expect(btn.textContent).toBe("Inserting…");
    expect(btn.disabled).toBe(true);
    expect(mountVisual).toHaveBeenCalledTimes(1);
    expect(disposeSpy).toHaveBeenCalledTimes(0);

    t.visuals[0]!.status = "inserted";
    t.visuals[0]!.note = "Inserted into page";
    t.rev++;
    renderer.update(makeState(conv, "p1"));
    expect(btn.textContent).toBe("Inserted into page");
    expect(btn.disabled).toBe(true);
    expect(mountVisual).toHaveBeenCalledTimes(1);
    expect(disposeSpy).toHaveBeenCalledTimes(0);
    expect(renderer.root.querySelector("iframe.evoui-sandbox-frame")).toBe(initialIframe);

    // Only disposes once when the renderer is disposed
    renderer.dispose();
    expect(disposeSpy).toHaveBeenCalledTimes(1);
  });
});
