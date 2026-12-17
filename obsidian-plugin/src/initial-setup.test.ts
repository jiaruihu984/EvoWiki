import type { App } from "obsidian";
import type { LocalSetupRequest, LocalSetupResult } from "./local-setup";
import type { ModelOut, ModelsOut } from "./generated/assistant";
import { afterEach, expect, it, vi } from "vitest";
import { InitialSetupModal, type SetupDeps } from "./initial-setup";
import { setUiLanguage } from "./i18n";
import { DEFAULT_SETTINGS } from "./settings";
import { SetupService, type SetupSnapshot } from "./setup-service";
import { ProfileClient, type WikiHttp } from "./wiki/api";
import { FakeWikiApi } from "./wiki/fake";
import { UsageClient, USAGE_FIXTURE } from "./wiki/usage";
import type { UsageSettingsIn, UsageSettingsOut } from "./generated/service";

const mounted: InitialSetupModal[] = [];
afterEach(() => { for (const modal of mounted.splice(0)) modal.onClose(); document.body.replaceChildren(); setUiLanguage("zh"); });
const currentModel: ModelOut = { id: "fake/Synthetic model", name: "Synthetic model", provider: "fake", provider_name: "Fake", vision: false, priced: true, available: true, reason: "", levels: [{ reasoning: "low", name: "低" }, { reasoning: "high", name: "高" }] };
function setup(required = true, step = 0, forgeAllowed = false, models: ModelsOut = { current: currentModel.id, reasoning: "low", areas: [], models: [currentModel] }) {
  const api = new FakeWikiApi({ delayMs: 0 });
  let budget: UsageSettingsOut = { budget_confirmed: !required, daily_limit_usd: 5, monthly_limit_usd: 30 };
  const patches: UsageSettingsIn[] = [];
  const snapshot: SetupSnapshot = { model_configured: true, rsi: { on: false, available: false, blockers: ["judge_model_missing"] },
    forge: { tool: false, patch: false, requested_tool: false, requested_patch: false, global_allowed: forgeAllowed, blockers: forgeAllowed ? ["patch_globally_disabled"] : ["forge_globally_disabled"] },
    background: { paused: false, includes_memory: true, idle_write: true }, backup: { enabled: true, directory: "D:/backups", keep: 14, every_seconds: 86400 }, usage_timezone: "Asia/Shanghai" };
  const http: WikiHttp = { request: (request) => {
    const path = new URL(request.url).pathname;
    let answer: unknown;
    if (path === "/usage") answer = USAGE_FIXTURE;
    else if (path === "/usage/settings") {
      if (request.method === "PATCH") { const body = JSON.parse(request.body as string) as UsageSettingsIn; patches.push(body); if (body.confirm_budget) budget.budget_confirmed = true; budget = { ...budget, ...body }; }
      answer = budget;
    } else if (path === "/wiki/setup") answer = snapshot;
    else if (path === "/wiki/setup/forge") answer = snapshot.forge;
    else if (path === "/wiki/profile") answer = { text: "## About me\n- Synthetic background\n", version: "v1", locale: "en", format_version: 2, kept: [] };
    else throw new Error(`Unexpected fake route: ${path}`);
    return Promise.resolve({ status: 200, text: JSON.stringify(answer) });
  } };
  const config = () => ({ baseUrl: "http://fake:8002", userId: "first-use" });
  const done = vi.fn(); const saveBookmark = vi.fn(() => Promise.resolve());
  const deps: SetupDeps = { api, usage: new UsageClient(config, http), profile: new ProfileClient(config, http), setup: new SetupService(config, http),
    native: null, assistant: { listModels: () => Promise.resolve(models), pickModel: (pick) => {
      models = { ...models, current: pick.model ?? models.current, reasoning: pick.reasoning ?? models.reasoning };
      return Promise.resolve(models);
    } },
    settings: () => DEFAULT_SETTINGS, updateSettings: () => Promise.resolve(), bookmark: () => step, saveBookmark,
    finished: () => Promise.resolve() };
  const app = { vault: { adapter: {}, getName: () => "Synthetic vault" } } as unknown as App;
  const modal = new InitialSetupModal(app, deps, required, undefined, done);
  mounted.push(modal); document.body.append(modal.containerEl); modal.onOpen();
  const wait = async (name: string): Promise<void> => { await vi.waitFor(() => {
    expect(modal.contentEl.querySelector("[data-setup-step]")?.getAttribute("data-setup-step")).toBe(name);
    expect(modal.contentEl.querySelector<HTMLButtonElement>("[data-action=setup-next], [data-action=setup-finish]")?.disabled).toBe(false);
  }); };
  const next = (): void => { modal.contentEl.querySelector<HTMLButtonElement>("[data-action=setup-next]")!.click(); };
  return { modal, api, deps, snapshot, patches, budget: () => budget, done, wait, next, saveBookmark };
}
it("the six real steps keep budget unconfirmed until Finish and default risky automation off", async () => {
  setUiLanguage("en"); const s = setup(); await s.wait("language");
  for (const step of ["api", "background", "budgets", "automation", "summary"]) {
    s.next(); await s.wait(step); expect(s.budget().budget_confirmed).toBe(false); expect(s.patches.some((patch) => patch.confirm_budget)).toBe(false);
  }
  expect(s.modal.contentEl.textContent).not.toMatch(/\p{Script=Han}/u);
  s.modal.contentEl.querySelector<HTMLButtonElement>("[data-action=setup-finish]")!.click();
  await vi.waitFor(() => expect(s.done).toHaveBeenCalledExactlyOnceWith(true));
  expect(s.budget().budget_confirmed).toBe(true);
  const bot = await s.api.botSettings(); expect(bot.paused).toBe("always"); expect(bot.kinds.idle_write).toBe(false); expect(bot.levels.rsi).toBe("ask");
  expect((await s.api.rsiSwitch()).on).toBe(false);
});
it("cancelling the wizard never confirms a new account's budget", async () => {
  const s = setup(); await s.wait("language"); s.modal.onClose();
  expect(s.done).toHaveBeenCalledExactlyOnceWith(false); expect(s.patches).toEqual([]); expect(s.budget().budget_confirmed).toBe(false);
});
it("an unfinished flow resumes its bookmarked step with saved service values", async () => {
  const s = setup(true, 2); await s.wait("background"); expect(s.modal.contentEl.querySelector<HTMLTextAreaElement>("[data-field=background-who]")!.value).toContain("Synthetic background");
  expect(s.patches).toEqual([]);
});

it("an external account language refresh preserves the budget input and its unsaved selection", async () => {
  const s = setup(true, 3); await s.wait("budgets");
  await vi.waitFor(() => expect(s.modal.contentEl.querySelector("input")).not.toBeNull());
  const input = s.modal.contentEl.querySelector<HTMLInputElement>("input")!;
  input.value = "12.34"; input.focus(); input.setSelectionRange(2, 4);
  await s.api.putSettings({ language: "en" }); window.dispatchEvent(new Event("focus"));
  await vi.waitFor(() => expect(s.modal.titleEl.textContent).toBe("Initial setup"));
  expect(s.modal.contentEl.querySelector("input")).toBe(input); expect(input.value).toBe("12.34"); expect(input.selectionStart).toBe(2);
});
it("forge switches use independent native blockers", async () => {
  const s = setup(true, 4, true);
  await s.wait("automation");
  expect(s.modal.contentEl.querySelector<HTMLButtonElement>("[data-field=tool]")!.disabled).toBe(false);
  expect(s.modal.contentEl.querySelector<HTMLButtonElement>("[data-field=patch]")!.disabled).toBe(true);
});

it("saving an API provider refreshes the real RSI prerequisites before permission choices", async () => {
  const s = nativeApiSetup(); await s.wait("api");
  const fresh = { ...s.snapshot, rsi: { on: false, available: true, blockers: [] } };
  const refresh = vi.spyOn(s.deps.setup, "get").mockResolvedValue(fresh);
  s.enter("base-url", "http://new-endpoint");
  for (const step of ["background", "budgets", "automation"]) { s.next(); await s.wait(step); }
  expect(refresh).toHaveBeenCalled(); expect(s.request).toHaveBeenCalledWith(expect.objectContaining({ op: "apply", base_url: "http://new-endpoint", api_key: "" }));
  expect(s.modal.contentEl.querySelector<HTMLButtonElement>("[data-field=rsi]")!.disabled).toBe(false);
});

it("API labels and reasoning refresh without replacing unsaved key and model inputs", async () => {
  const s = nativeApiSetup();
  await s.wait("api"); const key = s.modal.contentEl.querySelector<HTMLInputElement>('[data-field="api-key"]')!;
  key.value = "qa-unsaved"; key.dispatchEvent(new Event("input"));
  const model = s.modal.contentEl.querySelector<HTMLSelectElement>('[data-field="local-model"]')!;
  s.select("local-model", "fake-default");
  const reasoning = s.modal.contentEl.querySelector<HTMLSelectElement>('[data-setup-model="reasoning"]')!;
  const catalog = await s.deps.assistant.listModels();
  vi.spyOn(s.deps.assistant, "listModels").mockResolvedValue({ ...catalog, models: catalog.models.map((m) => m.name === "fake-default" ? { ...m, levels: [{ reasoning: "medium", name: "Medium" }] } : m) });
  setUiLanguage("en"); await vi.waitFor(() => expect(reasoning.options[0]!.textContent).toBe("Medium"));
  expect(s.modal.contentEl.querySelector('[data-field="local-model"]')).toBe(model); expect(model.value).toBe("fake-default");
  expect(s.modal.contentEl.querySelector('[data-setup-model="model"]')).toBeNull();
  expect(s.modal.contentEl.querySelector('[data-field="api-key"]')).toBe(key); expect(key.value).toBe("qa-unsaved");
  expect(key.placeholder).toBe("Leave empty to keep the saved key"); expect(s.modal.contentEl.textContent).toContain("API key saved");
});


it("language step uses the current vault automatically and preserves the saved note directory", async () => {
  const s = setup();
  const saved = { ...DEFAULT_SETTINGS, notesFolder: "Existing/Notes" };
  s.deps.settings = () => saved;
  const update = vi.spyOn(s.deps, "updateSettings");
  await s.wait("language");
  expect(s.modal.contentEl.querySelector("[data-field=language]")).not.toBeNull();
  expect(s.modal.contentEl.querySelector("[data-field=notes-folder], .setup-path")).toBeNull();
  s.next(); await s.wait("api");
  expect(update).not.toHaveBeenCalled();
  expect(s.deps.settings().notesFolder).toBe("Existing/Notes");
});

function nativeApiSetup(configured = true) {
  const brands = [["anthropic", "Anthropic"], ["deepseek", "DeepSeek"], ["openai", "OpenAI"], ["gemini", "Google Gemini"], ["kimi", "Kimi"], ["glm", "智谱 GLM"], ["openai_compatible", "OpenAI 兼容接口"]] as const;
  const models = brands.map(([provider, provider_name]) => ({ ...currentModel, provider, provider_name, id: `${provider}/provider-default`, name: "provider-default", levels: [{ reasoning: "default", name: "默认" }] }));
  const s = setup(false, 1, false, { current: configured ? currentModel.id : null, reasoning: configured ? "low" : null, areas: [],
    models: [...models, currentModel, { ...currentModel, id: "fake/fake-default", name: "fake-default", levels: [{ reasoning: "medium", name: "中" }, { reasoning: "max", name: "最高" }] }].map((m) => ({ ...m, available: configured })) });
  const status: LocalSetupResult = { ok: true, code: "ok", revision: "v1", providers: [
    ...brands.map(([id, provider_name]) => ({ id, provider_name, configured, base_url: "http://localhost", model: "provider-default", models: ["provider-default"] })),
    { id: "fake", provider_name: "Fake", configured, base_url: "http://localhost", model: "fake-default", models: ["fake-default"] },
  ], selected_provider: "anthropic", errors: [], restart: { state: "running", port: 8002 } };
  const request = vi.fn((body: LocalSetupRequest): Promise<LocalSetupResult> => {
    if (body.op === "models") return Promise.resolve({ ...status, model_catalog: { provider: body.provider!, models: [], levels: {} } });
    if (body.op === "status") return Promise.resolve(status);
    const providers = status.providers.map((p) => p.id === body.provider
      ? { ...p, configured: p.configured || Boolean(body.api_key), model: body.model!, base_url: body.base_url! } : p);
    return Promise.resolve({ ...status, providers });
  });
  s.deps.native = { request } as unknown as NonNullable<SetupDeps["native"]>;
  const pick = vi.spyOn(s.deps.assistant, "pickModel");
  const enter = (field: string, value: string): void => {
    const input = s.modal.contentEl.querySelector<HTMLInputElement>(`[data-field="${field}"]`)!;
    input.value = value; input.dispatchEvent(new Event("input"));
  };
  const select = (field: string, value: string): void => {
    const control = s.modal.contentEl.querySelector<HTMLSelectElement>(`[data-field="${field}"], [data-setup-model="${field}"]`)!;
    control.value = value; control.dispatchEvent(new Event("input")); control.dispatchEvent(new Event("change"));
  };
  return { ...s, request, pick, status, enter, select };
}
it("native setup uses one model field initialized from the current chat and provider defaults on switch", async () => {
  const s = nativeApiSetup(); await s.wait("api");
  const provider = s.modal.contentEl.querySelector<HTMLSelectElement>('[data-field="provider"]')!;
  expect(provider.value).toBe("fake");
  expect(s.modal.contentEl.querySelector<HTMLSelectElement>('[data-field="local-model"]')!.value).toBe("Synthetic model");
  expect(s.modal.contentEl.querySelector('[data-setup-model="model"]')).toBeNull();
  const reasoning = s.modal.contentEl.querySelector('[data-setup-model="reasoning"]')!;
  const model = s.modal.contentEl.querySelector('[data-field="local-model"]')!;
  const controls = [...s.modal.contentEl.querySelectorAll<HTMLElement>('[data-native-action], details')];
  expect(reasoning).not.toBeNull();
  expect(model.compareDocumentPosition(reasoning) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
  for (const control of controls) expect(reasoning.compareDocumentPosition(control) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
  expect(s.modal.contentEl.textContent).not.toContain("删除已保存的密钥");
  expect(s.modal.contentEl.querySelectorAll('button[role="switch"]')).toHaveLength(1);
  expect([...s.modal.contentEl.querySelector<HTMLDataListElement>('[data-field="local-models"]')!.options].map((option) => option.value)).toEqual(["fake-default", "Synthetic model"]);
  provider.value = "anthropic"; provider.dispatchEvent(new Event("change"));
  expect(s.modal.contentEl.querySelector<HTMLSelectElement>('[data-field="local-model"]')!.value).toBe("provider-default");
});
it("Next checks a new key, waits for restart, and selects the saved canonical model before advancing", async () => {
  const s = nativeApiSetup(false); await s.wait("api");
  const root = s.modal.contentEl;
  const provider = root.querySelector<HTMLSelectElement>("[data-field=provider]")!;
  expect([...provider.options].map((o) => o.text).slice(0, 7)).toEqual(["Anthropic", "DeepSeek", "OpenAI", "Google Gemini", "Kimi（月之暗面）", "智谱 GLM", "兼容 OpenAI 的服务"]);
  setUiLanguage("en");
  expect([...provider.options].map((o) => o.text).slice(4, 7)).toEqual(["Kimi", "Zhipu GLM", "OpenAI-compatible"]);
  expect(root.querySelector<HTMLInputElement>("[data-field=api-key]")!.placeholder).toBe("Paste your API key");
  s.next(); await s.wait("api"); expect(root.textContent).toContain("Enter a valid API key");
  s.enter("api-key", "test-key");
  const checked = { ...s.status, revision: "checked", providers: [{ ...s.status.providers[0]!, configured: true, model: "canonical-model" }] };
  let restart!: (result: LocalSetupResult) => void;
  s.request.mockResolvedValueOnce(checked).mockImplementationOnce(() => new Promise((resolve) => { restart = resolve; }));
  s.next();
  await vi.waitFor(() => expect(root.textContent).toContain("Saving configuration and restarting the backend"));
  expect(root.textContent).toContain("No API key saved");
  expect([...root.querySelectorAll<HTMLButtonElement>("button")].every((button) => button.disabled)).toBe(true);
  s.next(); expect(s.pick).not.toHaveBeenCalled(); expect(s.saveBookmark).not.toHaveBeenCalled();
  expect(s.request.mock.calls.slice(-2).map(([r]) => [r.op, r.expected_revision, r.api_key])).toEqual([["check", "v1", "test-key"], ["apply", "checked", "test-key"]]);
  restart(checked); await s.wait("background");
  expect(s.pick).toHaveBeenCalledExactlyOnceWith({ area: "all", model: "anthropic/canonical-model" });
  root.querySelector<HTMLButtonElement>("[data-action=setup-back]")!.click(); await s.wait("api");
  expect(root.textContent).toContain("API key saved");
  expect(root.querySelector<HTMLInputElement>("[data-field=api-key]")!.placeholder).toBe("Leave empty to keep the saved key");
});
it("Next advances with a saved provider without checking or restarting", async () => {
  const s = nativeApiSetup(); await s.wait("api");
  let finishCatalog!: (value: LocalSetupResult) => void;
  s.request.mockImplementationOnce(() => new Promise((resolve) => { finishCatalog = resolve; }));
  s.modal.contentEl.querySelector<HTMLButtonElement>("[data-native-action]")!.click();
  s.request.mockClear(); s.next(); await s.wait("background");
  finishCatalog({ ...s.status, ok: false });
  expect(s.request).not.toHaveBeenCalled(); expect(s.pick).not.toHaveBeenCalled();
});
it("Next with a draft waits for model discovery to release the helper before saving", async () => {
  const s = nativeApiSetup(); await s.wait("api"); s.enter("api-key", "test-draft");
  let finishCatalog!: (value: LocalSetupResult) => void;
  s.request.mockImplementationOnce(() => new Promise((resolve) => { finishCatalog = resolve; }));
  s.modal.contentEl.querySelector<HTMLButtonElement>("[data-native-action]")!.click();
  s.next(); await Promise.resolve();
  expect(s.request).not.toHaveBeenCalledWith(expect.objectContaining({ op: "check" }));
  expect(s.modal.contentEl.querySelector<HTMLButtonElement>("[data-action=setup-next]")!.disabled).toBe(true);
  finishCatalog({ ...s.status, model_catalog: { provider: "fake", models: [], levels: {} } });
  await s.wait("background");
  expect(s.request.mock.calls.slice(-3).map(([r]) => r.op)).toEqual(["models", "check", "apply"]);
});
it("changing the model stages only its supported reasoning levels until Next", async () => {
  const s = nativeApiSetup(); await s.wait("api");
  s.select("local-model", "fake-default");
  const reasoning = s.modal.contentEl.querySelector<HTMLSelectElement>('[data-setup-model="reasoning"]')!;
  expect([...reasoning.options].map((o) => o.value)).toEqual(["medium", "max"]);
  s.select("reasoning", "max"); expect(s.pick).not.toHaveBeenCalled();
  s.next(); await s.wait("background");
  expect(s.request).toHaveBeenCalledWith(expect.objectContaining({ op: "apply", model: "fake-default", api_key: "" }));
  expect(s.pick).toHaveBeenCalledExactlyOnceWith({ area: "all", model: "fake/fake-default", reasoning: "max" });
});
it("a provider change drops the previous reasoning choice and saves even with an empty key field", async () => {
  const s = nativeApiSetup(); await s.wait("api");
  s.select("reasoning", "high"); s.select("provider", "anthropic"); await s.wait("api");
  expect(s.modal.contentEl.querySelector('[data-setup-model="reasoning"]')).toBeNull();
  s.next(); await s.wait("background");
  expect(s.request).toHaveBeenCalledWith(expect.objectContaining({ op: "apply", provider: "anthropic", api_key: "" }));
  expect(s.pick).toHaveBeenCalledExactlyOnceWith({ area: "all", model: "anthropic/provider-default" });
});
it.each(["bad key", "restart failed", "timeout"] as const)("a %s error keeps the form editable and Next can retry", async (failure) => {
  const s = nativeApiSetup(); await s.wait("api"); s.enter("api-key", "test-draft");
  if (failure === "bad key") s.request.mockResolvedValueOnce({ ...s.status, ok: false, errors: [{ field: "api_key", code: "invalid_value" }] });
  else {
    s.request.mockResolvedValueOnce(s.status);
    if (failure === "timeout") s.request.mockRejectedValueOnce(new Error("local_setup_timeout"));
    else s.request.mockResolvedValueOnce({ ...s.status, ok: false, restart: { state: "failed", port: 8002 } });
  }
  s.next(); await s.wait("api");
  expect(s.modal.contentEl.textContent).toContain(failure === "bad key" ? "请填写有效的 API 密钥" : failure === "timeout" ? "等待配置助手超时" : "服务重启失败");
  expect(s.modal.contentEl.querySelector<HTMLInputElement>("[data-field=api-key]")!.value).toBe("test-draft");
  expect([...s.modal.contentEl.querySelectorAll<HTMLButtonElement>("button")].every((button) => !button.disabled)).toBe(true);
  s.enter("api-key", "corrected-test-key"); s.next(); await s.wait("background");
  expect(s.request).toHaveBeenCalledWith(expect.objectContaining({ op: "apply", api_key: "corrected-test-key" }));
});
it("a network error after saving retries model selection without writing the key or restarting again", async () => {
  const s = nativeApiSetup(); await s.wait("api"); s.enter("api-key", "test-draft"); s.select("local-model", "fake-default");
  s.pick.mockRejectedValueOnce(new Error("offline"));
  s.next(); await s.wait("api"); expect(s.modal.contentEl.textContent).toContain("offline");
  expect(s.modal.contentEl.querySelector<HTMLInputElement>("[data-field=api-key]")!.value).toBe("");
  s.next(); await s.wait("background");
  expect(s.request.mock.calls.filter(([r]) => r.op === "apply")).toHaveLength(1);
  expect(s.pick).toHaveBeenCalledTimes(2);
});
it("a typed model ID that no catalogue lists is saved", async () => {
  const s = nativeApiSetup(); await s.wait("api");
  s.enter("local-model", "my-relay-model"); s.next(); await s.wait("background");
  expect(s.request).toHaveBeenCalledWith(expect.objectContaining({ op: "apply", model: "my-relay-model" }));
});
it("a new key alone keeps each area's model choice", async () => {
  const s = nativeApiSetup(); await s.wait("api"); s.enter("api-key", "test-draft");
  s.next(); await s.wait("background");
  expect(s.request).toHaveBeenCalledWith(expect.objectContaining({ op: "apply", api_key: "test-draft" }));
  expect(s.pick).not.toHaveBeenCalled();
});
it("Back keeps a typed key", async () => {
  const s = nativeApiSetup(); await s.wait("api"); s.enter("api-key", "test-draft");
  s.modal.contentEl.querySelector<HTMLButtonElement>("[data-action=setup-back]")!.click(); await s.wait("language");
  s.next(); await s.wait("api");
  expect(s.modal.contentEl.querySelector<HTMLInputElement>("[data-field=api-key]")!.value).toBe("test-draft");
});
it("a missing helper shows a retry and allows Back and reentry", async () => {
  const s = nativeApiSetup(); s.request.mockRejectedValueOnce(new Error("local_setup_could_not_start"));
  await s.wait("api"); expect(s.modal.contentEl.textContent).toContain("无法启动");
  s.modal.contentEl.querySelector<HTMLButtonElement>("[data-action=setup-back]")!.click(); await s.wait("language");
  s.next(); await s.wait("api");
  expect(s.modal.contentEl.querySelector("[data-action=setup-next]")!.textContent).toBe("重试");
  s.next(); await vi.waitFor(() => expect(s.modal.contentEl.querySelector("[data-field=provider]")).not.toBeNull());
  await s.wait("api"); s.next(); await s.wait("background");
});
it("setup without a native helper retains one model selector", async () => {
  const s = setup(false, 1); await s.wait("api");
  expect(s.modal.contentEl.querySelectorAll('[data-setup-model="model"]')).toHaveLength(1);
  expect(s.modal.contentEl.querySelector('[data-field="local-model"]')).toBeNull();
});

it("catalogue refresh merges only provider models and preserves the key and model controls", async () => {
  const s = nativeApiSetup(); await s.wait("api");
  const key = s.modal.contentEl.querySelector<HTMLInputElement>('[data-field="api-key"]')!;
  const model = s.modal.contentEl.querySelector<HTMLInputElement>('[data-field="local-model"]')!;
  const list = s.modal.contentEl.querySelector<HTMLDataListElement>('[data-field="local-models"]')!;
  key.value = "fake-draft-key"; key.dispatchEvent(new Event("input"));
  const status = s.status;
  vi.spyOn(s.deps.native!, "request").mockResolvedValueOnce({ ...status, model_catalog: { provider: "fake", models: ["new-model", "known-new-model", "fake-default"], levels: { "known-new-model": ["minimal", "high"] } } });
  [...s.modal.contentEl.querySelectorAll<HTMLButtonElement>("button")].find((button) => button.textContent === "获取模型")!.click();
  await vi.waitFor(() => expect([...list.options].map((option) => option.value)).toEqual(["new-model", "known-new-model", "fake-default", "Synthetic model"]));
  expect(s.modal.contentEl.querySelector('[data-field="api-key"]')).toBe(key); expect(key.value).toBe("fake-draft-key");
  expect(s.modal.contentEl.querySelector('[data-field="local-model"]')).toBe(model); expect(model.value).toBe("Synthetic model");
  s.select("local-model", "new-model"); expect(s.modal.contentEl.querySelector('[data-setup-model="reasoning"]')).toBeNull();
  s.select("local-model", "known-new-model");
  const levels = s.modal.contentEl.querySelector<HTMLSelectElement>('[data-setup-model="reasoning"]')!;
  expect([...levels.options].map((o) => [o.value, o.text])).toEqual([["minimal", "极低"], ["high", "高"]]);
  expect(s.pick).not.toHaveBeenCalled();
});
it.each([
  ["models_unauthorized", "", "zh", "厂商拒绝了此 API 密钥。请检查密钥和访问权限后重试。"],
  ["models_timeout", "models", "en", "Could not reach the model service. Check your network or proxy settings, then retry."],
  ["models_unavailable", "models", "zh", "无法连接模型服务。请检查网络或代理设置后重试。"],
  ["models_unsupported", "models", "zh", "此接口不支持获取模型列表。请检查接口地址，或选择已有模型。"],
  ["models_invalid_response", "models", "en", "The service returned no usable chat model list. Check the endpoint and retry."],
  ["required", "api_key", "zh", "请填写有效的 API 密钥。"],
  ["invalid_url", "base_url", "en", "Enter a valid API endpoint."],
] as const)("a catalogue failure (%s) shows how to recover and keeps the known models", async (code, field, language, message) => {
  setUiLanguage(language);
  const s = nativeApiSetup(); await s.wait("api");
  const status = s.status;
  vi.spyOn(s.deps.native!, "request").mockResolvedValueOnce({ ...status, ok: false, code, errors: field ? [{ field, code }] : [] });
  const refresh = [...s.modal.contentEl.querySelectorAll<HTMLButtonElement>("button")].find((button) => button.textContent === (language === "zh" ? "获取模型" : "Get models"))!;
  refresh.click();
  await vi.waitFor(() => expect(s.modal.contentEl.textContent).toContain(message));
  expect(refresh.disabled).toBe(false);
  expect([...s.modal.contentEl.querySelector<HTMLDataListElement>('[data-field="local-models"]')!.options].map((option) => option.value)).toEqual(["fake-default", "Synthetic model"]);
});

it("configured providers load automatically and stale results cannot cross provider boundaries", async () => {
  const s = nativeApiSetup(); await s.wait("api");
  expect(s.request).toHaveBeenCalledWith(expect.objectContaining({ op: "models", provider: "fake" }));
  const status = s.status;
  let complete!: (result: LocalSetupResult) => void;
  const request = vi.spyOn(s.deps.native!, "request").mockImplementationOnce(() => new Promise((resolve) => { complete = resolve; }));
  [...s.modal.contentEl.querySelectorAll<HTMLButtonElement>("button")].find((button) => button.textContent === "获取模型")!.click();
  expect([...s.modal.contentEl.querySelectorAll<HTMLButtonElement>('[data-native-action]')].every((button) => button.disabled)).toBe(true);
  const provider = s.modal.contentEl.querySelector<HTMLSelectElement>('[data-field="provider"]')!;
  provider.value = "anthropic"; provider.dispatchEvent(new Event("change"));
  complete({ ...status, model_catalog: { provider: "fake", models: ["wrong-provider-model"], levels: {} } });
  await vi.waitFor(() => expect(request).toHaveBeenCalledWith(expect.objectContaining({ op: "models", provider: "anthropic" })));
  expect([...s.modal.contentEl.querySelector<HTMLDataListElement>('[data-field="local-models"]')!.options].map((option) => option.value)).toEqual(["provider-default"]);
});
