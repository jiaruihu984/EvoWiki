import { readMemorySetupFields, writeMemorySetupFields, type MemorySetupFields } from "./wiki/memory-doc";
import type { MemoryApi } from "./wiki/memory-files";
import { App, Modal } from "obsidian";
import { ApiError } from "./api/errors";
import type { AssistantClient } from "./assistant/client";
import type { ModelOut, ModelsOut } from "./generated/assistant";
import { modelReasoning } from "./model-reasoning";
import { copyText } from "./ui/clipboard";
import { localizedText, localizedAttribute, onLanguageChange, setUiLanguage, uiLanguage } from "./i18n";
import { LocalSetupError, type LocalSetupClient, type LocalSetupRequest, type LocalSetupResult } from "./local-setup";
import { setupLevelName, setupProviderName, setupText as text } from "./setup-copy";
import { btn, el } from "./ui/ew";
import { selectBox, settingRow, statusLine, switchButton, textInput, setStatus } from "./ui/settings-rows";
import type { EvoWikiSettings } from "./settings";
import type { WikiApi } from "./wiki/api";
import type { BotSettings } from "./wiki/bot/bot-schema";
import { qTip } from "./wiki/q-tip";
import type { UsageClient } from "./wiki/usage";
import { renderUsageSection } from "./wiki/usage-section";
import type { SetupService, SetupSnapshot } from "./setup-service";
import type { UsageSettingsOut } from "./generated/service";
import { prepareBudget } from "./budget-setup";

let modelListIds = 0;
const steps = ["language", "api", "background", "budgets", "automation", "summary"] as const;
export interface SetupDeps {
  api: WikiApi; usage: UsageClient; assistant: Pick<AssistantClient, "listModels" | "pickModel">;
  setup: SetupService;
  memory: Pick<MemoryApi, "getFile" | "putFile" | "executeMigration">;
  native: LocalSetupClient | null;
  /** data.json names a launcher entry that fails its safety check (kept, not erased). */
  localSetupInvalid?: boolean;
  /** This vault's folder on disk (null off the desktop): the line that binds it to an EvoWiki instance names it. */
  vaultPath?(): string | null;
  settings(): EvoWikiSettings; updateSettings(patch: Partial<EvoWikiSettings>): Promise<void>;
  bookmark(): number; saveBookmark(step: number): Promise<void>;
  finished(): Promise<void>;
}
/** True when the budget is confirmed afterwards; false when the setup was closed unfinished. */
export async function prepareInitialSetup(app: App, deps: SetupDeps, signal?: AbortSignal, reopen = false): Promise<boolean> {
  signal?.throwIfAborted();
  const settings = await deps.api.getSettings();
  signal?.throwIfAborted(); setUiLanguage(settings.language);
  return prepareBudget(deps.usage, (required) => new Promise<boolean>((resolve) => new InitialSetupModal(app, deps, required, signal, resolve).open()), signal, reopen);
}

export class InitialSetupModal extends Modal {
  private step: number;
  private completed = false;
  private live = true;
  private busy = false;
  private localeWindow: Window | null = null;
  private readonly refreshLocale = (): void => { if (this.live) void this.deps.api.getSettings().then((settings) => { if (this.live) setUiLanguage(settings.language); }).catch(() => undefined); };
  private offLanguage: (() => void) | null = null;
  private disposeStep: (() => void) | null = null;
  private settleStep: (() => Promise<void>) | null = null;
  private readonly stage = el("div", "setup-stage");
  private readonly status = statusLine();
  private readonly footer = el("div", "row");
  private nativeStatus: LocalSetupResult | null = null;
  private models: ModelsOut | null = null;
  private bot: BotSettings | null = null;
  private snapshot: SetupSnapshot | null = null;
  private budget: UsageSettingsOut | null = null;
  private originalBot: BotSettings | null = null;
  private memoryOriginal = "";
  private memoryVersion: number | undefined = undefined;
  private memoryInitialized = false;
  private memoryFields: MemorySetupFields = { who: "", want: "", how: "" };
  private memoryDirty = false;
  private memoryEditSeq = 0;
  private choices = { rsi: false, confirm: true, proactive: false, idle: false, tool: false, patch: false };
  private originalChoices = { ...this.choices };
  private provider = "";
  private endpoint = "";
  private model = "";
  private key = "";
  private reasoning: string | null = null;
  private savedApi = { provider: "", endpoint: "", model: "" };
  private pendingModelPick = false;
  private readonly discoveredModels = new Map<string, NonNullable<LocalSetupResult["model_catalog"]>>();
  private readonly reasoningRow = el("div");
  private readonly attemptedCatalogs = new Set<string>();
  private catalogRequest: Promise<void> | null = null;
  private readonly abort = (): void => { this.close(); };
  constructor(app: App, private readonly deps: SetupDeps, private readonly required: boolean, private readonly signal: AbortSignal | undefined,
    private readonly resolve: (done: boolean) => void) {
    super(app); this.step = Math.min(5, Math.max(0, deps.bookmark()));
  }
  override onOpen(): void {
    this.contentEl.classList.add("ew", "ew-setup"); this.contentEl.append(this.stage, this.status, this.footer);
    this.signal?.addEventListener("abort", this.abort, { once: true });
    this.offLanguage = onLanguageChange(() => {
      const language = this.stage.querySelector<HTMLSelectElement>("[data-field=language]"); if (language) language.value = uiLanguage();
      void this.refreshModelLabels();
    });
    localizedText(this.titleEl, () => text("title"));
    this.localeWindow = this.containerEl.ownerDocument.defaultView; this.localeWindow?.addEventListener("focus", this.refreshLocale);
    this.busy = true; this.draw();
    void this.load().then(() => { if (this.live) { this.busy = false; this.draw(); } }, (error: unknown) => {
      this.busy = false; this.step = 1; this.draw(); this.showError(error);
    });
  }
  private async load(): Promise<void> {
    const readMemory = (): Promise<{ content: string; version: number; initialized: boolean }> =>
      this.deps.memory.getFile("MEMORY").then(
        (file) => ({ content: file.content ?? "", version: file.version, initialized: true }),
        (error: unknown) => {
          if (error instanceof ApiError && error.status === 404) return { content: "", version: 0, initialized: false };
          throw error;
        },
      );
    const [bot, snapshot, mem, models, budget] = await Promise.all([
      this.deps.api.botSettings(), this.deps.setup.get(), readMemory(), this.deps.assistant.listModels(), this.deps.usage.settings(),
    ]);
    if (!this.live) return;
    this.bot = this.originalBot = bot; this.models = models; this.snapshot = snapshot; this.budget = budget;
    this.memoryOriginal = mem.content;
    this.memoryVersion = mem.initialized ? mem.version : undefined;
    this.memoryInitialized = mem.initialized;
    this.memoryFields = readMemorySetupFields(mem.content);
    this.choices = this.required ? { rsi: false, confirm: true, proactive: false, idle: false, tool: false, patch: false }
      : { rsi: snapshot.rsi.on, confirm: bot.levels.rsi !== "auto_undo" || bot.levels.teaching_params !== "auto_undo", proactive: !snapshot.background.paused,
        idle: bot.kinds.idle_write === true, tool: snapshot.forge.tool, patch: snapshot.forge.patch };
    this.originalChoices = { ...this.choices };
    if (this.deps.native) {
      this.nativeStatus = await this.deps.native.request({ op: "status", language: uiLanguage() });
      if (!this.live) return;
      if (!this.nativeStatus.ok) { this.step = 1; setStatus(this.status, this.helperError(this.nativeStatus)); }
    }
    const providers = this.nativeStatus?.providers ?? [];
    const configured = providers.filter((p) => p.configured);
    const choices = configured.length ? configured : providers;
    const current = models.models.find((model) => model.id === models.current);
    this.provider = choices.find((p) => p.id === current?.provider)?.id
      ?? choices.find((p) => p.id === this.nativeStatus?.selected_provider)?.id ?? choices[0]?.id ?? "";
    this.fillProvider();
    if (current?.provider === this.provider) this.model = current.name;
    this.rememberApi();
  }
  private fillProvider(): void {
    const provider = this.nativeStatus?.providers?.find((p) => p.id === this.provider);
    this.endpoint = provider?.base_url ?? ""; this.model = provider?.model ?? ""; this.key = ""; this.reasoning = null;
    if (!this.model) this.model = this.providerModels()[0] ?? "";
  }
  private rememberApi(): void { this.savedApi = { provider: this.provider, endpoint: this.endpoint, model: this.model }; }
  private draw(): void {
    if (!this.live) return;
    this.disposeStep?.(); this.disposeStep = null; this.settleStep = null;
    this.stage.dataset.setupStep = steps[this.step]!;
    this.stage.replaceChildren(el("div", "setup-progress", `${this.step + 1} / ${steps.length}`), el("h2", "", () => text(steps[this.step]!)));
    if (this.busy) this.stage.append(el("div", "muted", () => text("checking")));
    else switch (this.step) {
      case 0: this.languageStep(); break; case 1: this.apiStep(); break; case 2: this.backgroundStep(); break;
      case 3: this.budgetStep(); break; case 4: this.automationStep(); break; case 5: this.summaryStep(); break;
    }
    const previous = btn(() => text("back"), "", () => { void this.move(-1); }); previous.disabled = this.busy || this.step === 0;
    previous.dataset.action = "setup-back";
    const retryLoad = this.step === 1 && (!this.models || (this.deps.native && !this.nativeStatus));
    const next = btn(() => text(retryLoad ? "retry" : this.step === 5 ? "finish" : "next"), "primary", () => {
      void (retryLoad ? this.run(() => this.load()) : this.step === 5 ? this.finish() : this.move(1));
    }); next.disabled = this.busy;
    next.dataset.action = this.step === 5 ? "setup-finish" : "setup-next";
    this.footer.replaceChildren(previous, next);
  }
  private languageStep(): void {
    const language = selectBox([["zh", "简体中文"], ["en", "English"]], uiLanguage(), () => text("language"));
    language.dataset.field = "language";
    language.onchange = () => { void this.run(async () => {
      const saved = await this.deps.api.putSettings({ language: language.value === "zh" ? "zh" : "en" });
      if (!this.live) return;
      setUiLanguage(saved.language);
    }); };
    settingRow(this.stage, () => text("language"), null, language);
  }
  private apiStep(): void {
    if (!this.models || (this.deps.native && !this.nativeStatus)) return;
    if (!this.deps.native) this.nativeGuide();
    else {
      const providers = this.nativeStatus?.providers ?? [];
      const select = selectBox(providers.map((p) => [p.id, () => setupProviderName(p)] as const), this.provider, () => text("provider"));
      select.dataset.field = "provider";
      select.onchange = () => { this.provider = select.value; this.fillProvider(); setStatus(this.status, ""); this.draw(); };
      settingRow(this.stage, () => text("provider"), null, select);
      const configured = providers.find((p) => p.id === this.provider)?.configured;
      const info = el("div", "row", () => text(configured ? "keySaved" : "keyMissing"));
      info.append(qTip(() => text("apiHelp"), () => text("api"))); this.stage.append(info);
      const endpoint = textInput(this.endpoint, () => text("endpoint")); endpoint.oninput = () => { this.endpoint = endpoint.value; };
      endpoint.dataset.field = "base-url";
      settingRow(this.stage, () => text("endpoint"), null, endpoint);
      const key = textInput(this.key, () => text("key")); key.type = "password"; key.autocomplete = "off";
      key.dataset.field = "api-key";
      localizedAttribute(key, "placeholder", () => text(configured ? "keyKeep" : "keyPaste")); key.oninput = () => { this.key = key.value; };
      settingRow(this.stage, () => text("key"), null, key);
      // A typed model ID is accepted: compatible services may not list their models.
      const model = textInput(this.model, () => text("model")); model.autocomplete = "off"; model.spellcheck = false;
      const list = el("datalist"); list.id = `setup-models-${++modelListIds}`; list.dataset.field = "local-models";
      model.setAttribute("list", list.id); this.fillModelList(list);
      model.oninput = () => { this.model = model.value.trim(); this.reasoning = null; this.drawNativeReasoning(); };
      model.dataset.field = "local-model";
      settingRow(this.stage, () => text("model"), null, model).row.append(list);
      this.drawNativeReasoning();
      const refresh = btn(() => text("getModels"), "", () => { void this.refreshProviderModels(); });
      refresh.dataset.nativeAction = "true"; refresh.disabled = this.catalogRequest !== null;
      this.stage.append(this.reasoningRow, refresh);
      this.advancedSettings();
      const fingerprint = this.catalogFingerprint();
      if (configured && this.status.hidden && !this.key && !this.attemptedCatalogs.has(fingerprint)) void this.refreshProviderModels();
    }
    if (!this.deps.native) this.modelSelection(this.stage);
  }
  private providerModels(): string[] {
    return [...new Set([
      ...(this.discoveredModels.get(`${this.provider}\n${this.endpoint}`)?.models ?? []),
      ...(this.nativeStatus?.providers?.find((provider) => provider.id === this.provider)?.models ?? []),
      ...(this.models?.models.filter((model) => model.provider === this.provider).map((model) => model.name) ?? []),
      this.model,
    ].filter(Boolean))];
  }
  private fillModelList(list: HTMLElement): void {
    list.replaceChildren(...this.providerModels().map((name) => new Option(name, name)));
  }
  private nativeGuide(): void {
    const vault = this.deps.vaultPath?.() ?? null;
    this.stage.append(el("div", "", () => text(this.deps.localSetupInvalid ? "invalidInstance" : vault ? "nativeBind" : "nativeUnavailable")));
    if (!vault) return;
    const line = `EVOWIKI_VAULT="${vault.replace(/\\/g, "/")}"`;
    const row = el("div", "row"); row.dataset.field = "vault-line";
    const copy = btn(() => text("copy"), "", () => { void copyText(line).then((ok) => setStatus(this.status, text(ok ? "copied" : "copyFailed"))); });
    copy.dataset.action = "copy-vault-line";
    row.append(el("code", "", line), copy);
    this.stage.append(row);
  }
  private catalogFingerprint(): string { return JSON.stringify([this.provider, this.endpoint, this.key]); }
  private refreshProviderModels(): void {
    if (!this.deps.native || this.catalogRequest || this.busy) return;
    this.catalogRequest = this.fetchProviderModels(this.deps.native);
  }
  private async fetchProviderModels(native: LocalSetupClient): Promise<void> {
    const provider = this.provider; const endpoint = this.endpoint; const fingerprint = this.catalogFingerprint();
    if (!this.key) this.attemptedCatalogs.add(fingerprint);
    setStatus(this.status, text("loadingModels"));
    for (const button of this.stage.querySelectorAll<HTMLButtonElement>("[data-native-action]")) button.disabled = true;
    try {
      const result = await native.request({ op: "models", language: uiLanguage(), provider, base_url: endpoint, api_key: this.key });
      if (!this.live || this.step !== 1 || fingerprint !== this.catalogFingerprint()) return;
      if (!result.ok) { setStatus(this.status, this.helperError(result)); return; }
      if (result.model_catalog?.provider !== provider) throw new Error("model_catalog_failed");
      this.discoveredModels.set(`${provider}
${endpoint}`, result.model_catalog);
      if (this.busy) return;
      const input = this.stage.querySelector<HTMLInputElement>('[data-field="local-model"]');
      const list = this.stage.querySelector<HTMLDataListElement>('[data-field="local-models"]');
      if (input && list) {
        this.fillModelList(list);
        if (!this.model) { this.model = this.providerModels()[0] ?? ""; input.value = this.model; }
        this.drawNativeReasoning();
      }
      setStatus(this.status, "");
    } catch (error) {
      if (this.live && this.step === 1 && fingerprint === this.catalogFingerprint()) {
        if (error instanceof Error && error.message.startsWith("local_setup_")) this.showError(error);
        else setStatus(this.status, text("modelListFailed"));
      }
    } finally {
      this.catalogRequest = null;
      if (this.live && this.step === 1 && !this.busy) {
        for (const button of this.stage.querySelectorAll<HTMLButtonElement>("[data-native-action]")) button.disabled = false;
        if (provider !== this.provider && this.nativeStatus?.providers?.some((item) => item.id === this.provider && item.configured) && !this.attemptedCatalogs.has(this.catalogFingerprint())) void this.refreshProviderModels();
        else if (fingerprint !== this.catalogFingerprint() && this.status.textContent === text("loadingModels")) setStatus(this.status, "");
      }
    }
  }
  private advancedSettings(): void {
    const details = el("details"); details.append(el("summary", "", () => text("advanced")));
    let forge = this.nativeStatus?.local_options?.forge_enabled ?? false;
    settingRow(details, () => text("globalForge"), null, switchButton(forge, () => text("globalForge"), (on) => { forge = on; }));
    const directory = textInput(this.nativeStatus?.local_options?.backup_directory ?? this.snapshot?.backup.directory ?? "", () => text("backupDirectory"));
    const keep = textInput(String(this.nativeStatus?.local_options?.backup_keep ?? this.snapshot?.backup.keep ?? 14), () => text("retain")); keep.inputMode = "numeric";
    settingRow(details, () => text("backupDirectory"), null, directory); settingRow(details, () => text("retain"), null, keep);
    const save = btn(() => text("saveLocal"), "", () => { void this.run(async () => {
      await this.applyLocal({ forge_enabled: forge, backup_directory: directory.value, backup_keep: Number(keep.value) });
      this.snapshot = await this.deps.setup.get(); this.models = await this.deps.assistant.listModels();
      setStatus(this.status, "");
    }); });
    save.dataset.nativeAction = "true"; save.disabled = this.catalogRequest !== null; details.append(save);
    this.stage.append(details);
  }
  private modelSelection(target: HTMLElement): void {
    const models = this.models; if (!models) return;
    const select = selectBox(models.models.map((m) => [m.id, `${setupProviderName({ id: m.provider, provider_name: m.provider_name })} · ${m.name}`] as const), models.current, () => text("model"));
    select.dataset.setupModel = "model";
    for (const option of select.options) option.disabled = !models.models.find((m) => m.id === option.value)?.available;
    select.onchange = () => { void this.run(async () => { this.models = await this.deps.assistant.pickModel({ area: "all", model: select.value }); }); };
    settingRow(target, () => text("model"), null, select);
    this.reasoningSelection(target);
  }
  private reasoningSelection(target: HTMLElement): void {
    const levels = this.selectedLevels();
    if (!levels.some((l) => l.reasoning !== "default")) { this.reasoning = null; return; }
    const options = levels.map((l) => [l.reasoning, l.name] as const);
    const preferred = this.reasoning ?? this.models?.reasoning;
    const value = modelReasoning(levels, preferred);
    if (this.deps.native) this.reasoning = value;
    const level = selectBox(options, value, () => text("reasoning"));
    level.dataset.setupModel = "reasoning";
    level.onchange = () => {
      if (this.deps.native) this.reasoning = level.value;
      else void this.run(async () => { this.models = await this.deps.assistant.pickModel({ area: "all", reasoning: level.value }); });
    };
    settingRow(target, () => text("reasoning"), null, level);
  }
  private drawNativeReasoning(): void {
    this.reasoningRow.replaceChildren(); this.reasoningSelection(this.reasoningRow);
  }
  private selectedLevels(): ModelOut["levels"] {
    const selected = this.selectedModel();
    if (selected) return selected.levels;
    const levels = this.discoveredModels.get(`${this.provider}\n${this.endpoint}`)?.levels[this.model];
    return Array.isArray(levels) ? levels.map((reasoning) => ({ reasoning, name: setupLevelName(reasoning) })) : [];
  }
  private selectedModel(): ModelOut | undefined {
    return this.models?.models.find((m) => this.deps.native
      ? m.provider === this.provider && m.name === this.model : m.id === this.models?.current);
  }
  private async refreshModelLabels(): Promise<void> {
    const locale = uiLanguage();
    try {
      const models = await this.deps.assistant.listModels();
      if (!this.live || uiLanguage() !== locale) return;
      this.models = models;
      const select = this.stage.querySelector<HTMLSelectElement>('[data-setup-model="model"]');
      if (select) for (const option of select.options) {
        const model = models.models.find((item) => item.id === option.value);
        if (model) option.textContent = `${setupProviderName({ id: model.provider, provider_name: model.provider_name })} · ${model.name}`;
      }
      const reasoning = this.stage.querySelector<HTMLSelectElement>('[data-setup-model="reasoning"]');
      const levels = this.selectedLevels();
      if (reasoning) for (const option of reasoning.options) {
        const level = levels.find((item) => item.reasoning === option.value);
        if (level) option.textContent = level.name;
      }
    } catch (error) {
      if (this.live && this.step === 1 && !this.busy && uiLanguage() === locale) this.showError(error);
    }
  }
  private async applyLocal(changes: Omit<LocalSetupRequest, "op" | "language" | "expected_revision">): Promise<LocalSetupResult> {
    const native = this.deps.native!;
    if (this.catalogRequest) {
      setStatus(this.status, text("loadingModels"));
      await this.catalogRequest;
    }
    if (!this.live) throw new Error(text("cancel"));
    const body = { ...changes, language: uiLanguage() };
    setStatus(this.status, text("checking"));
    const checked = await native.request({ ...body, op: "check", expected_revision: this.nativeStatus?.revision });
    if (!checked.ok) { await this.recoverRevision(checked); throw new Error(this.helperError(checked)); }
    if (changes.provider && !checked.providers.some((p) => p.id === changes.provider && p.configured)) throw new Error(text("invalidKey"));
    if (!this.live) throw new Error(text("cancel"));
    setStatus(this.status, text("restarting"));
    // The helper waits for the backend restart before returning the saved revision.
    const applied = await native.request({ ...body, op: "apply", expected_revision: checked.revision });
    const serviceUp = applied.restart?.state === "running" || applied.restart?.state === "restarted";
    if (!applied.ok || !serviceUp) {
      const failed: LocalSetupResult = { ...applied, ok: false, restart: { port: applied.restart?.port ?? null, state: "failed" } };
      if ((applied.restart?.state === "failed" || !serviceUp) && applied.revision !== checked.revision) this.nativeStatus = failed;
      else if (!serviceUp) this.nativeStatus = failed;
      await this.recoverRevision(applied); throw new Error(this.helperError(failed));
    }
    this.nativeStatus = applied;
    return applied;
  }
  private async saveApiStep(): Promise<void> {
    if (!this.deps.native) return this.requireModel();
    const provider = this.nativeStatus?.providers.find((p) => p.id === this.provider);
    if (!provider?.configured && !this.key.trim()) throw new Error(text("invalidKey"));
    const saved = this.savedApi;
    const serviceReady = this.nativeStatus?.ok && (this.nativeStatus.restart?.state === "running" || this.nativeStatus.restart?.state === "restarted");
    if (!serviceReady || this.key || this.provider !== saved.provider || this.endpoint !== saved.endpoint || this.model !== saved.model) {
      if (!this.model) throw new Error(text("invalidModel"));
      const applied = await this.applyLocal({ provider: this.provider, api_key: this.key, base_url: this.endpoint, model: this.model });
      const canonical = applied.providers.find((p) => p.id === this.provider && p.configured);
      if (!canonical) throw new Error(text("apiRequired"));
      if (canonical.model !== this.model) this.reasoning = null;
      // A new key or endpoint alone keeps each area's model; only a changed model is applied to every area.
      if (this.provider !== saved.provider || canonical.model !== saved.model) this.pendingModelPick = true;
      this.endpoint = canonical.base_url; this.model = canonical.model; this.key = ""; this.rememberApi();
      if (!this.live) return;
      this.models = await this.deps.assistant.listModels();
      if (!this.live) return;
      this.snapshot = await this.deps.setup.get(); this.revalidateChoices();
    }
    if (!this.live) return;
    setStatus(this.status, text("loadingModels"));
    const selected = this.selectedModel();
    if (this.pendingModelPick || (this.reasoning !== null && this.reasoning !== this.models?.reasoning)
      || selected?.id !== this.models?.current || !selected?.available) {
      // pickModel returns the refreshed catalog, including the account's effective selection.
      this.models = await this.deps.assistant.pickModel({ area: "all", model: `${this.provider}/${this.model}`, ...(this.reasoning !== null ? { reasoning: this.reasoning } : {}) });
      if (!this.live) return;
      this.snapshot = await this.deps.setup.get();
      this.revalidateChoices(); this.pendingModelPick = false; this.reasoning = null;
    } else await this.requireModel();
  }
  private async recoverRevision(result: LocalSetupResult): Promise<void> {
    if (this.deps.native && /revision|conflict/.test(result.code)) this.nativeStatus = await this.deps.native.request({ op: "status", language: uiLanguage() });
  }
  private helperError(result: LocalSetupResult): string {
    switch (result.errors[0]?.code ?? result.code) {
      case "models_unauthorized": return text("modelKeyRejected");
      case "models_timeout":
      case "models_unavailable": return text("modelServiceUnreachable");
      case "models_unsupported": return text("modelListUnsupported");
      case "models_invalid_response": return text("modelListInvalid");
      case "invalid_provider": return text("invalidProvider");
    }
    if (/revision|conflict/.test(result.code)) return text("conflict");
    if (result.code === "invalid_env") return text("invalidConfiguration");
    const field = result.errors[0]?.field ?? "";
    if (field.includes("price")) return text("invalidPrice"); if (field.includes("key")) return text("invalidKey");
    if (field.includes("url")) return text("invalidEndpoint"); if (field.includes("model")) return text("invalidModel");
    return text(result.restart?.state === "failed" ? "restartFailed" : "failed");
  }
  private backgroundStep(): void {
    for (const [field, label] of [["who", "priorKnowledge"], ["want", "learningGoal"], ["how", "teachingStyle"]] as const) {
      const note = el("textarea", "setup-background"); note.value = this.memoryFields[field];
      note.dataset.field = `background-${field}`; localizedAttribute(note, "aria-label", () => text(label));
      note.oninput = () => { this.memoryFields[field] = note.value; this.memoryDirty = true; this.memoryEditSeq++; };
      settingRow(this.stage, () => text(label), null, note);
    }
  }
  private budgetStep(): void {
    const usage = renderUsageSection(this.stage, { client: this.deps.usage, configured: () => true, deferConfirmation: true });
    this.disposeStep = () => usage.dispose(); this.settleStep = () => usage.settled();
    if (this.bot) {
      const time = textInput(`${String(this.bot.daily_hour).padStart(2, "0")}:${String(this.bot.daily_minute).padStart(2, "0")}`, () => text("time")); time.type = "time";
      time.onchange = () => { const [hour, minute] = time.value.split(":").map(Number); if (this.bot && Number.isInteger(hour) && Number.isInteger(minute)) this.bot = { ...this.bot, daily_hour: hour!, daily_minute: minute! }; };
      settingRow(this.stage, () => text("time"), null, time);
    }
  }
  private automationStep(): void {
    const advanced = el("details"); advanced.append(el("summary", "", () => text("advanced")));
    for (const key of ["rsi", "confirm", "proactive", "idle", "tool", "patch"] as const) {
      const control = switchButton(this.choices[key], () => text(key), (value) => {
        this.choices[key] = value; if (key === "proactive" && !value) this.choices.idle = false; this.draw();
      });
      control.dataset.field = key;
      control.disabled = key === "rsi" && !this.snapshot?.rsi.available && !this.choices.rsi || (key === "tool" || key === "patch") && this.forgeBlocked(key) || key === "idle" && !this.choices.proactive;
      // Generated tools and code changes are folded under 高级设置.
      const name = settingRow(key === "tool" || key === "patch" ? advanced : this.stage, () => text(key), null, control).left.querySelector(".ew-n")!;
      if (key === "rsi" && !this.snapshot?.rsi.available) name.append(qTip(() => (this.snapshot?.rsi.blockers ?? []).map((code) => this.blocker(code)), () => text("rsi")));
      if ((key === "tool" || key === "patch") && this.forgeBlocked(key)) name.append(qTip(() => this.snapshot?.forge.blockers.includes("lab_disabled") ? text("labDisabled") : text(key === "tool" ? "toolDisabled" : "patchDisabled"), () => text(key)));
      if (key === "proactive") name.append(qTip(() => text("backgroundWorkHelp"), () => text(key)));
    }
    advanced.open = this.choices.tool || this.choices.patch;
    this.stage.append(advanced);
  }
  private forgeBlocked(level: "tool" | "patch"): boolean {
    return !this.snapshot?.forge.global_allowed || this.snapshot.forge.blockers.includes(`${level}_globally_disabled`);
  }
  private revalidateChoices(): void {
    if (!this.snapshot?.rsi.available) this.choices.rsi = false;
    for (const level of ["tool", "patch"] as const) if (this.forgeBlocked(level)) this.choices[level] = false;
  }
  private summaryStep(): void {
    const budget = this.budget; const snapshot = this.snapshot;
    const model = this.models?.models.find((m) => m.id === this.models?.current);
    this.stage.append(el("div", "", () => `${text("model")}: ${model?.name ?? text("missing")}`));
    if (budget) this.stage.append(el("div", "", () => `${text("daily")}: ${budget.daily_limit_usd === null ? text("unlimited") : `$${budget.daily_limit_usd}`}`),
      el("div", "", () => `${text("monthly")}: ${budget.monthly_limit_usd === null ? text("unlimited") : `$${budget.monthly_limit_usd}`}`));
    for (const key of ["rsi", "confirm", "proactive", "idle", "tool", "patch"] as const) this.stage.append(el("div", "", () => `${text(key)}: ${text(this.choices[key] ? "enabled" : "disabled")}`));
    if (snapshot) {
      this.stage.append(el("div", "", () => `${text("budgetZone")}: ${snapshot.usage_timezone}`));
      const backup = snapshot.backup;
      this.stage.append(el("div", "", () => `${text("backup")}: ${text(backup.enabled ? "enabled" : "disabled")}`));
    }
  }
  private async saveBackground(): Promise<void> {
    if (!this.memoryDirty) return;
    const seq = this.memoryEditSeq;
    const fieldsSnapshot: MemorySetupFields = { ...this.memoryFields };
    if (!this.memoryInitialized) {
      await this.deps.memory.executeMigration();
      if (!this.live) return;
      try {
        const current = await this.deps.memory.getFile("MEMORY");
        if (!this.live) return;
        this.memoryOriginal = current.content ?? "";
        this.memoryVersion = current.version;
        this.memoryInitialized = true;
      } catch (error: unknown) {
        if (!(error instanceof ApiError && error.status === 404)) throw error;
      }
    }
    const contentToSave = writeMemorySetupFields(this.memoryOriginal, fieldsSnapshot, uiLanguage());
    const out = await this.deps.memory.putFile("MEMORY", {
      content: contentToSave,
      expected_version: this.memoryVersion ?? 0,
    });
    this.memoryOriginal = out.content ?? contentToSave;
    this.memoryVersion = out.version;
    this.memoryInitialized = true;
    if (this.memoryEditSeq === seq) {
      this.memoryFields = readMemorySetupFields(this.memoryOriginal);
      this.memoryDirty = false;
    }
  }
  private async move(delta: number): Promise<void> {
    await this.run(async () => {
      await this.settleStep?.();
      if (!this.live) return;
      if (delta > 0 && this.step === 1) {
        await this.saveApiStep();
        if (!this.live) return;
        setStatus(this.status, "");
      }
      if (this.step === 2) {
        await this.saveBackground();
        if (!this.live) return;
      }
      const next = Math.max(0, Math.min(5, this.step + delta));
      await this.deps.saveBookmark(next);
      if (!this.live) return;
      this.step = next;
      if (this.step === 5) {
        this.budget = await this.deps.usage.settings();
        if (!this.live) return;
        this.snapshot = await this.deps.setup.get();
        if (!this.live) return;
        this.revalidateChoices();
      }
    });
  }
  private async requireModel(): Promise<void> {
    this.models = await this.deps.assistant.listModels();
    if (!this.models.models.some((m) => m.available && m.id === this.models?.current)) throw new Error(text("apiRequired"));
  }
  private async finish(): Promise<void> {
    await this.run(async () => {
      await this.requireModel();
      if (!this.live) return;
      this.snapshot = await this.deps.setup.get();
      if (!this.live) return;
      this.revalidateChoices();
      await this.saveBackground();
      if (!this.live) return;
      if (!this.bot) throw new Error(text("failed"));
      const current = await this.deps.api.botSettings();
      if (!this.live) return;
      const bot = { ...current, kinds: { ...current.kinds }, levels: { ...current.levels } };
      const zone = Intl.DateTimeFormat().resolvedOptions().timeZone;
      if (zone) bot.timezone = zone;
      for (const field of ["daily_hour", "daily_minute"] as const) if (this.required || this.bot[field] !== this.originalBot?.[field]) Object.assign(bot, { [field]: this.bot[field] });
      if (this.required || this.choices.proactive !== this.originalChoices.proactive) { bot.paused = this.choices.proactive ? "no" : "always"; bot.paused_until = null; }
      if (this.required || this.choices.idle !== this.originalChoices.idle) bot.kinds.idle_write = this.choices.idle;
      if (this.required || this.choices.confirm !== this.originalChoices.confirm) { bot.levels.rsi = this.choices.confirm ? "ask" : "auto_undo"; bot.levels.teaching_params = bot.levels.rsi; }
      this.bot = await this.deps.api.putBotSettings(bot);
      this.originalBot = this.bot;
      this.originalChoices = {
        ...this.originalChoices,
        proactive: this.bot.paused === "no",
        idle: this.bot.kinds.idle_write === true,
        confirm: this.bot.levels.rsi !== "auto_undo" || this.bot.levels.teaching_params !== "auto_undo",
      };
      if (!this.live) return;
      const forgeAvailable = this.snapshot?.forge.global_allowed ?? false;
      if ((this.required && forgeAvailable) || this.choices.tool !== this.originalChoices.tool || this.choices.patch !== this.originalChoices.patch) {
        const forge = await this.deps.setup.forge({ tool: this.choices.tool, patch: this.choices.patch });
        this.originalChoices = { ...this.originalChoices, tool: forge.tool, patch: forge.patch };
        if (forge.tool !== this.choices.tool || forge.patch !== this.choices.patch) throw new Error(text("failed"));
      }
      if (!this.live) return;
      const rsiAvailable = this.snapshot?.rsi.available ?? false;
      if (!this.snapshot.rsi.blockers.includes("lab_disabled") && ((this.required && rsiAvailable) || this.choices.rsi !== this.originalChoices.rsi)) {
        const rsi = await this.deps.api.putRsiSwitch(this.choices.rsi);
        this.originalChoices = { ...this.originalChoices, rsi: rsi.on };
        if (rsi.on !== this.choices.rsi) throw new Error(text("failed"));
      }
      if (!this.live) return;
      const budget = await this.deps.usage.patch({ confirm_budget: true });
      if (!budget.budget_confirmed) throw new Error(text("failed"));
      if (!this.live) return;
      await this.deps.saveBookmark(0);
      if (!this.live) return;
      await this.deps.finished();
      if (!this.live) return;
      this.completed = true; this.resolve(true); this.close();
    });
  }
  private blocker(code: string): string {
    switch (code) { case "lab_disabled": return text("labDisabled"); case "learning_model_missing": return text("learningModelMissing"); case "judge_model_missing": return text("judgeModelMissing"); default: return text("failed"); }
  }
  private async run(action: () => Promise<void>): Promise<void> {
    if (this.busy || !this.live) return; this.busy = true; setStatus(this.status, "");
    for (const control of this.footer.querySelectorAll<HTMLButtonElement>("button")) control.disabled = true;
    if (this.step === 1) for (const control of this.stage.querySelectorAll<HTMLInputElement | HTMLButtonElement | HTMLSelectElement>("input, button, select")) control.disabled = true;
    try { await action(); } catch (error: unknown) { this.showError(error); } finally { this.busy = false; this.draw(); }
  }
  private showError(error: unknown): void {
    if (error instanceof Error && error.message.startsWith("local_setup_")) {
      setStatus(this.status, this.helperFailure(error));
      if (error instanceof LocalSetupError && error.detail) {
        const details = el("details"); details.append(el("summary", "", () => text("details")), el("pre", "", error.detail));
        this.status.append(details);
      }
      return;
    }
    setStatus(this.status, error instanceof ApiError ? error.detail : error instanceof Error ? error.message : text("processFailed"));
  }
  private helperFailure(error: Error): string {
    const path = error instanceof LocalSetupError ? error.path : "";
    switch (error.message) {
      case "local_setup_timeout": return text("helperTimeout");
      case "local_setup_in_progress": return text("helperRunning");
      case "local_setup_invalid_instance": return text("invalidInstance");
      case "local_setup_missing_instance": return text("instanceMissing", { path });
      case "local_setup_could_not_start": return text("helperNotStarted", { path });
      case "local_setup_invalid_response": return text("helperInvalidResponse");
      default: return text("processFailed");
    }
  }
  override onClose(): void {
    this.live = false; this.localeWindow?.removeEventListener("focus", this.refreshLocale); this.key = ""; this.attemptedCatalogs.clear(); this.disposeStep?.(); this.offLanguage?.(); this.signal?.removeEventListener("abort", this.abort);
    if (!this.completed) this.resolve(false);
    this.contentEl.replaceChildren();
  }
}
