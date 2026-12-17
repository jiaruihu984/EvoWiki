import { afterEach, beforeEach, expect, it } from "vitest";
import { clearEwNotices, ewNotices } from "../test/ew-notices";
import { ApiError } from "./api/errors";
import type { ModelIn, ModelsOut } from "./generated/assistant";
import type { ModelPort } from "./assistant/client";
import { renderModelSection } from "./model-section";

const LEVELS = [{ reasoning: "low", name: "低" }, { reasoning: "high", name: "高" }];
const CATALOG = [
  { id: "deepseek/deepseek-v4-pro", name: "deepseek-v4-pro", provider: "deepseek", provider_name: "DeepSeek", vision: false, priced: true, available: true, reason: "", levels: LEVELS },
  { id: "openai/gpt-5.2", name: "gpt-5.2", provider: "openai", provider_name: "OpenAI", vision: true, priced: true, available: true, reason: "", levels: LEVELS },
  { id: "gemini/gemini-4-argon", name: "gemini-4-argon", provider: "gemini", provider_name: "Gemini", vision: true, priced: true, available: true, reason: "", levels: [{ reasoning: "default", name: "默认" }] },
];
const AREA = ["page", "assistant", "background", "rsi"] as const;

/** A tiny server: one pick per area, as /assistant/models and /assistant/model keep them. */
function fakeServer() {
  const picks = new Map<string, [string, string]>(AREA.map((a) => [a, ["deepseek/deepseek-v4-pro", "low"]]));
  const sent: ModelIn[] = [];
  let refuse = false;
  const out = (): ModelsOut => ({ models: CATALOG, current: picks.get("assistant")![0], reasoning: picks.get("assistant")![1],
    areas: AREA.map((area) => ({ area, current: picks.get(area)![0], reasoning: picks.get(area)![1] })) });
  const client: ModelPort = {
    listModels: () => Promise.resolve(out()),
    pickModel: (pick) => {
      sent.push(pick);
      if (refuse) return Promise.reject(new ApiError(409, "该模型当前不可用"));
      const area = pick.area ?? "assistant";
      const [model, reasoning] = picks.get(area === "all" ? "assistant" : area)!;
      for (const a of area === "all" ? AREA : [area]) picks.set(a, [pick.model ?? model, pick.reasoning ?? reasoning]);
      return Promise.resolve(out());
    },
  };
  return { client, sent, picks, refuse: () => { refuse = true; } };
}

let sec: HTMLElement;
beforeEach(() => { sec = document.createElement("section"); document.body.append(sec); clearEwNotices(); });
afterEach(() => { sec.remove(); });

it("shows one row per area and saves a change for that area only", async () => {
  const s = fakeServer();
  s.picks.set("page", ["deepseek/deepseek-v4-pro", "high"]);
  const h = renderModelSection(sec, { client: s.client, configured: () => true });
  await h.settled();
  expect([...sec.querySelectorAll(".ew-srow .ew-n")].map((n) => n.textContent)).toEqual(["页面撰写", "助手回答", "后台处理", "RSI 自我改进"]);
  const page = sec.querySelector<HTMLSelectElement>('[data-area="page"]')!;
  page.value = "openai/gpt-5.2"; page.dispatchEvent(new Event("change"));
  await h.settled();
  expect(s.sent).toEqual([{ area: "page", model: "openai/gpt-5.2", reasoning: "high" }]);
  expect(s.picks.get("page")![0]).toBe("openai/gpt-5.2");
  expect(s.picks.get("assistant")![0]).toBe("deepseek/deepseek-v4-pro");
  expect(sec.querySelector<HTMLSelectElement>('[data-area="page"]')!.value).toBe("openai/gpt-5.2");
  const rsi = sec.querySelector<HTMLSelectElement>('[data-area-reasoning="rsi"]')!;
  rsi.value = "high"; rsi.dispatchEvent(new Event("change"));
  await h.settled();
  expect(s.sent[s.sent.length - 1]).toEqual({ area: "rsi", reasoning: "high" });
});

it("a model with one level (默认) gets no level box; saved with that level", async () => {
  const s = fakeServer();
  const h = renderModelSection(sec, { client: s.client, configured: () => true });
  await h.settled();
  const model = sec.querySelector<HTMLSelectElement>('[data-area="assistant"]')!;
  model.value = "gemini/gemini-4-argon"; model.dispatchEvent(new Event("change"));
  expect(sec.querySelector('[data-area-reasoning="assistant"]')).toBeNull();
  await h.settled();
  expect(s.sent).toEqual([{ area: "assistant", model: "gemini/gemini-4-argon", reasoning: "default" }]);
  model.value = "openai/gpt-5.2"; model.dispatchEvent(new Event("change"));
  expect(sec.querySelector('[data-area-reasoning="assistant"]')).not.toBeNull();
});

it("allows repairing a stored unsupported level even when the model has only one option", async () => {
  const s = fakeServer();
  s.picks.set("assistant", ["gemini/gemini-4-argon", "low"]);
  const out = await s.client.listModels();
  const assistant = out.areas.find((a) => a.area === "assistant")!;
  assistant.reasoning = null;
  const h = renderModelSection(sec, { client: { ...s.client, listModels: () => Promise.resolve(out) }, configured: () => true });
  await h.settled();
  const level = sec.querySelector<HTMLSelectElement>('[data-area-reasoning="assistant"]')!;
  expect(level.selectedIndex).toBe(-1);
  level.value = "default"; level.dispatchEvent(new Event("change"));
  await h.settled();
  expect(s.sent).toEqual([{ area: "assistant", reasoning: "default" }]);
  expect(s.picks.get("assistant")).toEqual(["gemini/gemini-4-argon", "default"]);
});

it("a refused pick says why and keeps what the server has", async () => {
  const s = fakeServer();
  const h = renderModelSection(sec, { client: s.client, configured: () => true });
  await h.settled();
  s.refuse();
  const bg = sec.querySelector<HTMLSelectElement>('[data-area="background"]')!;
  bg.value = "openai/gpt-5.2"; bg.dispatchEvent(new Event("change"));
  await h.settled();
  expect(ewNotices()).toContain("该模型当前不可用");
  expect(sec.querySelector<HTMLSelectElement>('[data-area="background"]')!.value).toBe("deepseek/deepseek-v4-pro");
});

it("shows image capability and why a model cannot be selected", async () => {
  const s = fakeServer();
  const out = await s.client.listModels();
  out.models = out.models.map((model, index) => index === 1 ? { ...model, vision: true, available: false, reason: "未配置密钥" } : model);
  const h = renderModelSection(sec, { client: { ...s.client, listModels: () => Promise.resolve(out) }, configured: () => true });
  await h.settled();
  const option = sec.querySelector<HTMLOptionElement>('[data-area="page"] option[value="openai/gpt-5.2"]')!;
  expect(option.disabled).toBe(true);
  expect(option.textContent).toBe("OpenAI · gpt-5.2 🖼");
  expect(sec.textContent).not.toContain("未配置密钥");
});

it("keeps a removed model visible instead of displaying an unrelated first model", async () => {
  const s = fakeServer();
  const out = await s.client.listModels();
  out.areas[0] = { area: "page", current: "removed/model", reasoning: null };
  const h = renderModelSection(sec, { client: { ...s.client, listModels: () => Promise.resolve(out) }, configured: () => true });
  await h.settled();
  const model = sec.querySelector<HTMLSelectElement>('[data-area="page"]')!;
  expect(model.value).toBe("removed/model");
  expect(model.selectedOptions[0]!.disabled).toBe(true);
  expect(sec.textContent).toContain("当前型号已移除");  // behind the ? icon, in the tooltip box
  expect(sec.querySelector('[data-area-reasoning="page"]')).toBeNull();
});
