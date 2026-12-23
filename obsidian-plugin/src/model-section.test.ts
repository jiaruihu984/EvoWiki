import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { clearEwNotices, ewNotices } from "../test/ew-notices";
import { ApiError } from "./api/errors";
import { onModelsRefreshed } from "./bootstrap/shared";
import type { ModelIn, ModelsOut } from "./generated/assistant";
import type { ModelPort } from "./assistant/client";
import { renderModelSection } from "./model-section";
import type { ProviderKeyOut } from "./setup-service";

const LEVELS = [{ reasoning: "low", name: "低" }, { reasoning: "high", name: "高" }];
const CATALOG: ModelsOut["models"] = [
  { id: "deepseek/deepseek-v4-pro", name: "deepseek-v4-pro", label: "deepseek-v4-pro", provider: "deepseek", provider_name: "DeepSeek", vision: false, supports_vision: false, priced: true, configured: true, available: true, reason: "", disabled_reason: null, levels: LEVELS, reasoning_levels: ["low", "high"] },
  { id: "openai/gpt-5.2", name: "gpt-5.2", label: "gpt-5.2", provider: "openai", provider_name: "OpenAI", vision: true, supports_vision: true, priced: true, configured: true, available: true, reason: "", disabled_reason: null, levels: LEVELS, reasoning_levels: ["low", "high"] },
  { id: "gemini/gemini-4-argon", name: "gemini-4-argon", label: "gemini-4-argon", provider: "gemini", provider_name: "Gemini", vision: true, supports_vision: true, priced: true, configured: true, available: true, reason: "", disabled_reason: null, levels: [{ reasoning: "default", name: "默认" }], reasoning_levels: ["default"] },
];
const BY_PROVIDER = { deepseek: [CATALOG[0]!], openai: [CATALOG[1]!], gemini: [CATALOG[2]!] };
const AREA = ["assistant", "planner", "page", "vision", "background", "rsi"] as const;

/** A tiny server: one pick per area, as /assistant/models and /assistant/model keep them. */
function fakeServer() {
  const picks = new Map<string, [string | null, string | null]>(
    AREA.map((a) => [a, a === "vision" ? [null, null] : ["deepseek/deepseek-v4-pro", "low"]]),
  );
  const sent: ModelIn[] = [];
  let refuse = false;
  const out = (): ModelsOut => ({ models: CATALOG, by_provider: BY_PROVIDER, current: picks.get("assistant")![0], reasoning: picks.get("assistant")![1],
    areas: AREA.map((area) => ({ area, current: picks.get(area)![0], reasoning: picks.get(area)![1] })) });
  const client: ModelPort = {
    listModels: () => Promise.resolve(out()),
    pickModel: (pick) => {
      sent.push(pick);
      if (refuse) return Promise.reject(new ApiError(409, "该模型当前不可用"));
      const area = pick.area ?? "assistant";
      const [model, reasoning] = picks.get(area === "all" ? "assistant" : area)!;
      const targets = area === "all" ? ["page", "assistant", "background", "rsi"] : [area];
      if (area === "vision" && "model" in pick && pick.model === null) {
        picks.set("vision", [null, null]);
        return Promise.resolve(out());
      }
      for (const a of targets) picks.set(a, [pick.model ?? model, pick.reasoning ?? reasoning]);
      return Promise.resolve(out());
    },
  };
  return { client, sent, picks, refuse: () => { refuse = true; } };
}

let sec: HTMLElement;
beforeEach(() => { sec = document.createElement("section"); document.body.append(sec); clearEwNotices(); });
afterEach(() => { sec.remove(); });

const trigger = (area: string) => sec.querySelector<HTMLButtonElement>(`[data-area="${area}"]`)!;
const open = (area: string) => trigger(area).click();
const items = () => [...sec.querySelectorAll<HTMLButtonElement>(".ew-mmenu .ew-mitem")];
const item = (text: string) => items().find((x) => x.textContent === text)!;

it("shows one row per area; a pick in its menu saves for that area only", async () => {
  const s = fakeServer();
  s.picks.set("page", ["deepseek/deepseek-v4-pro", "high"]);
  const h = renderModelSection(sec, { client: s.client, configured: () => true });
  await h.settled();
  expect([...sec.querySelectorAll(".ew-srow .ew-n")].map((n) => n.textContent)).toEqual([
    "助手回答", "路径规划", "页面撰写", "图片查看", "后台处理", "RSI 自我改进",
  ]);
  expect(trigger("vision").textContent).toContain("未配置");
  expect(sec.querySelector("select")).toBeNull();
  open("page");
  expect(sec.querySelector(".ew-mfeature")!.textContent).toBe("当前更改：页面撰写");
  item("OpenAI").click();
  item("gpt-5.2[识图]").click();
  await h.settled();
  expect(s.sent).toEqual([{ area: "page", model: "openai/gpt-5.2", reasoning: "high" }]);
  expect(s.picks.get("assistant")![0]).toBe("deepseek/deepseek-v4-pro");
  expect(trigger("page").textContent).toContain("OpenAI · gpt-5.2");
  open("rsi");
  item("高").click();
  await h.settled();
  expect(s.sent[s.sent.length - 1]).toEqual({ area: "rsi", reasoning: "high" });
  open("vision");
  expect(items().map((x) => x.textContent)).not.toContain("DeepSeek");
  item("OpenAI").click();
  item("gpt-5.2[识图]").click();
  await h.settled();
  expect(s.sent[s.sent.length - 1]).toEqual({ area: "vision", model: "openai/gpt-5.2", reasoning: "low" });
  expect(trigger("vision").textContent).toContain("OpenAI · gpt-5.2");
  open("vision");
  item("未配置").click();
  await h.settled();
  expect(s.sent[s.sent.length - 1]).toEqual({ area: "vision", model: null });
  expect(trigger("vision").textContent).toContain("未配置");
});

it("a model with one level (默认) has no level section; saved with that level", async () => {
  const s = fakeServer();
  const h = renderModelSection(sec, { client: s.client, configured: () => true });
  await h.settled();
  open("assistant");
  item("Gemini").click();
  item("gemini-4-argon[识图]").click();
  await h.settled();
  expect(s.sent).toEqual([{ area: "assistant", model: "gemini/gemini-4-argon", reasoning: "default" }]);
  open("assistant");
  expect(items().map((x) => x.textContent)).toContain("默认");
  expect(items().filter((x) => x.getAttribute("role") === "menuitemradio" && ["低", "高"].includes(x.textContent))).toHaveLength(0);
});

it("a refused pick says why and keeps what the server has", async () => {
  const s = fakeServer();
  const h = renderModelSection(sec, { client: s.client, configured: () => true });
  await h.settled();
  s.refuse();
  open("background");
  item("OpenAI").click();
  item("gpt-5.2[识图]").click();
  await h.settled();
  expect(ewNotices()).toContain("该模型当前不可用");
  expect(trigger("background").textContent).toContain("DeepSeek · deepseek-v4-pro");
});

it("tags vision models with [识图] and folds providers without a key under a link to the key setup", async () => {
  const s = fakeServer();
  const out = await s.client.listModels();
  out.models = out.models.map((model, index) => index === 1 ? { ...model, configured: false, available: false, reason: "未配置密钥" } : model);
  const h = renderModelSection(sec, { client: { ...s.client, listModels: () => Promise.resolve(out) }, configured: () => true });
  await h.settled();
  open("page");
  expect(items().map((x) => x.textContent)).toEqual(["DeepSeek", "Gemini", "未配置的厂商（1）", "deepseek-v4-pro", "低", "高"]);
  expect(sec.textContent).not.toContain("🖼");
  item("Gemini").click();
  expect(item("gemini-4-argon[识图]")).toBeDefined();
  item("未配置的厂商（1）").click();
  const row = sec.querySelector<HTMLButtonElement>("[data-provider=openai]")!;
  expect(row.textContent).toBe("OpenAI配置 Key");
  expect(row.disabled).toBe(false);  // it leads to the key panel above, it is not a dead option
});

it("keeps a removed model visible instead of displaying an unrelated first model", async () => {
  const s = fakeServer();
  const out = await s.client.listModels();
  out.areas[0] = { area: "page", current: "removed/model", reasoning: null };
  const h = renderModelSection(sec, { client: { ...s.client, listModels: () => Promise.resolve(out) }, configured: () => true });
  await h.settled();
  expect(trigger("page").textContent).toContain("removed/model");
  expect(sec.textContent).toContain("当前型号已移除");  // behind the ? icon, in the tooltip box
});

function fakeKeys() {
  let providers: ProviderKeyOut[] = [{ id: "deepseek", provider_name: "DeepSeek", configured: true, key_tail: "sk-...x9K2", status: "ok" }];
  const sent: unknown[] = [];
  const port = {
    listProviders: vi.fn(() => Promise.resolve({ providers })),
    saveProvider: vi.fn((body: { provider: string; api_key?: string; remove?: boolean }) => {
      sent.push(body);
      providers = body.remove ? providers.filter((p) => p.id !== body.provider)
        : [...providers.filter((p) => p.id !== body.provider), { id: body.provider, provider_name: body.provider, configured: true, key_tail: "AIza...abcd", status: "unchecked" as const }];
      return Promise.resolve({ providers });
    }),
    refreshModels: vi.fn<(probe?: boolean) => Promise<ModelsOut>>(() => Promise.resolve({ models: [], by_provider: {}, current: null, reasoning: null, areas: [] })),
  };
  return { port, sent };
}

it("lists configured providers with masked tail and connectivity; adding a key refreshes the model list", async () => {
  const s = fakeServer(), k = fakeKeys();
  const h = renderModelSection(sec, { client: s.client, configured: () => true, providers: k.port });
  await h.settled();
  const rows = () => [...sec.querySelectorAll<HTMLElement>(".ew-pkey")];
  expect(rows().map((r) => r.textContent)).toEqual(["DeepSeeksk-...x9K2已连通修改删除"]);
  sec.querySelector<HTMLButtonElement>('[data-action="add-provider"]')!.click();
  const dlg = sec.querySelector(".ew-pdialog")!;
  expect(dlg.getAttribute("role")).toBe("dialog");
  const save = dlg.querySelector<HTMLButtonElement>('[data-action="save-provider"]')!;
  save.click();
  expect(k.sent).toEqual([]);  // no key typed
  expect(dlg.textContent).toContain("请填写 API 密钥");
  (dlg.querySelector("[data-field=api-key]") as HTMLInputElement).value = " AIzaSECRET ";
  dlg.querySelector("select")!.value = "gemini"; dlg.querySelector("select")!.dispatchEvent(new Event("change"));
  save.click();
  await h.settled();
  expect(k.sent).toEqual([{ provider: "gemini", api_key: "AIzaSECRET" }]);
  expect(k.port.refreshModels).toHaveBeenCalledTimes(1);
  expect(sec.querySelector(".ew-pdialog")).toBeNull();
  expect(rows().map((r) => r.dataset.provider)).toEqual(["deepseek", "gemini"]);
  expect(sec.textContent).not.toContain("AIzaSECRET");
});

it("removes a provider only after a second click", async () => {
  const s = fakeServer(), k = fakeKeys();
  const h = renderModelSection(sec, { client: s.client, configured: () => true, providers: k.port });
  await h.settled();
  const remove = () => sec.querySelector<HTMLButtonElement>('[data-action="remove-provider"]')!;
  remove().click();
  expect(k.sent).toEqual([]);
  expect(remove().textContent).toBe("确认删除");
  remove().click();
  await h.settled();
  expect(k.sent).toEqual([{ provider: "deepseek", remove: true }]);
  expect(sec.querySelectorAll(".ew-pkey")).toHaveLength(0);
});

it("a refused key save says the server's reason and keeps the dialog", async () => {
  const s = fakeServer(), k = fakeKeys();
  k.port.saveProvider.mockRejectedValueOnce(new ApiError(422, "密钥格式不对"));
  const h = renderModelSection(sec, { client: s.client, configured: () => true, providers: k.port });
  await h.settled();
  sec.querySelector<HTMLButtonElement>('[data-action="edit-provider"]')!.click();
  (sec.querySelector("[data-field=api-key]") as HTMLInputElement).value = "bad";
  sec.querySelector<HTMLButtonElement>('[data-action="save-provider"]')!.click();
  await h.settled();
  await Promise.resolve();
  expect(ewNotices()).toContain("密钥格式不对");
  expect(sec.querySelector(".ew-pdialog")!.textContent).toContain("密钥格式不对");
});

it("displays distinct per-area defaults and reasoning-only updates keep the page area's own model", async () => {
  const s = fakeServer();
  s.picks.set("assistant", ["openai/gpt-5.2", "low"]);
  s.picks.set("page", ["deepseek/deepseek-v4-pro", "low"]);
  const h = renderModelSection(sec, { client: s.client, configured: () => true });
  await h.settled();
  expect(trigger("assistant").textContent).toContain("OpenAI · gpt-5.2");
  expect(trigger("page").textContent).toContain("DeepSeek · deepseek-v4-pro");
  open("page");
  item("高").click();
  await h.settled();
  expect(s.sent).toEqual([{ area: "page", reasoning: "high" }]);
  expect(trigger("page").textContent).toContain("DeepSeek · deepseek-v4-pro · 高");
  expect(trigger("assistant").textContent).toContain("OpenAI · gpt-5.2 · 低");
});

it("separates configured vs catalog providers, requires model for openai_compatible, warns on delete and process-only save", async () => {
  const s = fakeServer();
  const sent: unknown[] = [];
  let providers: ProviderKeyOut[] = [
    { id: "deepseek", provider_name: "DeepSeek", configured: true, key_tail: "sk-...x9K2", status: "unchecked" },
    { id: "openai", provider_name: "OpenAI", configured: false, key_tail: null, status: "unchecked" },
    { id: "openai_compatible", provider_name: "OpenAI 兼容接口", configured: false, key_tail: null, status: "unchecked" },
  ];
  const port = {
    listProviders: vi.fn(() => Promise.resolve({ providers })),
    saveProvider: vi.fn((body: { provider: string; api_key?: string; base_url?: string; model?: string; remove?: boolean }) => {
      sent.push(body);
      if (body.remove) {
        providers = providers.map((p) => p.id === body.provider ? { ...p, configured: false, key_tail: null, base_url: null, model: null } : p);
      } else {
        providers = providers.map((p) => p.id === body.provider
          ? { ...p, configured: true, key_tail: "sk-...1234", base_url: body.base_url ?? null, model: body.model ?? null, status: "unchecked" as const }
          : p);
      }
      return Promise.resolve({ providers, persisted: false, persist_warning: "process_only_no_env_file" });
    }),
    refreshModels: vi.fn(() => s.client.listModels()),
  };
  const h = renderModelSection(sec, { client: s.client, configured: () => true, providers: port });
  await h.settled();

  // Only configured providers appear in the active list; unconfigured providers remain selectable in Add dialog.
  expect([...sec.querySelectorAll<HTMLElement>(".ew-pkey")].map((r) => r.dataset.provider)).toEqual(["deepseek"]);
  sec.querySelector<HTMLButtonElement>('[data-action="add-provider"]')!.click();
  const dlg = sec.querySelector(".ew-pdialog")!;
  const sel = dlg.querySelector("select")!;
  expect([...sel.options].map((o) => o.value)).toContain("openai_compatible");
  sel.value = "openai_compatible";
  sel.dispatchEvent(new Event("change"));
  (dlg.querySelector("[data-field=api-key]") as HTMLInputElement).value = "sk-compat";
  const saveBtn = dlg.querySelector<HTMLButtonElement>('[data-action="save-provider"]')!;
  saveBtn.click();
  expect(sent).toEqual([]); // missing base_url & model
  expect(dlg.textContent).toContain("接口地址和默认模型");
  (dlg.querySelector("[data-field=base-url]") as HTMLInputElement).value = "https://compat.example/v1";
  (dlg.querySelector("[data-field=model]") as HTMLInputElement).value = "qwen-max";
  saveBtn.click();
  await h.settled();
  expect(sent[0]).toEqual({ provider: "openai_compatible", api_key: "sk-compat", base_url: "https://compat.example/v1", model: "qwen-max" });
  expect(ewNotices()).toContain("当前配置仅在本次进程生效，重启后会失效（未能写入环境文件）。");

  // Removing openai_compatible warns that endpoint & model will also be cleared
  const compRow = sec.querySelector<HTMLElement>('.ew-pkey[data-provider="openai_compatible"]')!;
  compRow.querySelector<HTMLButtonElement>('[data-action="remove-provider"]')!.click();
  expect(sec.textContent).toContain("清除已保存的接口地址与模型名");
});

it("saving or deleting a provider key broadcasts refreshed models to listeners (open AssistantController)", async () => {
  const s = fakeServer(), k = fakeKeys();
  const refreshedCatalog: ModelsOut = { ...await s.client.listModels(), current: "gemini/gemini-4-argon" };
  k.port.refreshModels.mockResolvedValue(refreshedCatalog);
  const broadcastListener = vi.fn();
  const off = onModelsRefreshed(broadcastListener);
  try {
    const h = renderModelSection(sec, { client: s.client, configured: () => true, providers: k.port });
    await h.settled();

    // Save a new provider key -> broadcasts
    sec.querySelector<HTMLButtonElement>('[data-action="add-provider"]')!.click();
    const dlg = sec.querySelector(".ew-pdialog")!;
    (dlg.querySelector("[data-field=api-key]") as HTMLInputElement).value = "AIzaNEWKEY";
    dlg.querySelector("select")!.value = "gemini";
    dlg.querySelector("select")!.dispatchEvent(new Event("change"));
    dlg.querySelector<HTMLButtonElement>('[data-action="save-provider"]')!.click();
    await h.settled();
    expect(broadcastListener).toHaveBeenCalledTimes(1);
    expect(broadcastListener).toHaveBeenLastCalledWith(refreshedCatalog);

    // Delete a provider key -> broadcasts again
    sec.querySelector<HTMLButtonElement>('[data-action="remove-provider"]')!.click();
    sec.querySelector<HTMLButtonElement>('[data-action="remove-provider"]')!.click();
    await h.settled();
    expect(broadcastListener).toHaveBeenCalledTimes(2);
    h.dispose();
  } finally {
    off();
  }
});
