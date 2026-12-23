/**
 * 设置 → 模型 → API Key 与模型厂商 (contract C2): the providers that have a key (masked tail, connectivity), and a dialog to add,
 * change or remove one. A save asks the server to reload its keys and model catalog; the model rows below are redrawn with the
 * refreshed list (`onModels`). The key is typed into a password field and sent once; only its masked tail is ever shown again.
 */
import { ApiError, OfflineError } from "./api/errors";
import type { ModelsOut } from "./generated/assistant";
import { i18n, tr, uiLanguage } from "./i18n";
import { setupProviderName } from "./setup-copy";
import type { ProviderKeyIn, ProviderKeyOut, ProviderKeyPort } from "./setup-service";
import { btn, el } from "./ui/ew";
import { ewNotice } from "./ui/ew-notice";
import { providerGroups } from "./ui/model-menu";
import { selectBox, setStatus, statusLine } from "./ui/settings-rows";

const messages = {
  heading: ["API Key 与模型厂商", "API keys and model providers"],
  add: ["添加厂商", "Add provider"], edit: ["修改", "Change"], remove: ["删除", "Remove"], confirmRemove: ["确认删除", "Confirm removal"],
  save: ["保存", "Save"], cancel: ["取消", "Cancel"], saving: ["正在保存…", "Saving…"],
  provider: ["厂商", "Provider"], key: ["API 密钥", "API key"], endpoint: ["接口地址", "API endpoint"], model: ["默认模型", "Default model"], keyKeep: ["留空保留已有密钥", "Leave empty to keep the saved key"],
  none: ["还没有配置任何厂商。", "No provider is configured yet."],
  "status.ok": ["已连通", "Connected"], "status.rejected": ["密钥被厂商拒绝", "Key rejected"], "status.unreachable": ["无法连接", "Unreachable"], "status.unchecked": ["尚未检测", "Not checked"], "status.incomplete": ["配置不完整", "Incomplete config"], "status.response_error": ["响应异常", "Response error"],
  readFailed: ["厂商列表读取失败。", "Could not read the providers."], offline: ["未连接到服务器", "Not connected to the server"], retry: ["重试", "Retry"],
  saveFailed: ["没有保存，请重试。", "Not saved. Try again."], keyRequired: ["请填写 API 密钥。", "Enter the API key."],
  compatibleRequired: ["请同时填写接口地址和默认模型。", "Enter both the API endpoint and default model."],
  removeClearsExtra: ["再次点击确认删除，将同时清除已保存的接口地址与模型名。", "Click again to confirm; this also clears the saved endpoint and model."],
  processOnly: ["当前配置仅在本次进程生效，重启后会失效（未能写入环境文件）。", "Saved for this process only; changes will not persist after restart."],
  refreshFailed: ["已保存，但模型列表没有刷新，请稍后重试。", "Saved, but the model list did not refresh. Try again shortly."],
} as const;
for (const [locale, index] of [["zh", 0], ["en", 1]] as const) i18n.addResourceBundle(locale, "translation", Object.fromEntries(Object.entries(messages).map(([key, pair]) => [`keys.${key}`, pair[index]])), true, true);
const keysText = (key: keyof typeof messages): string => tr(`keys.${key}`);

interface ProviderKeysDeps { port: ProviderKeyPort; catalog: () => ModelsOut | null; onModels: (out: ModelsOut) => void }

export function renderProviderKeys(box: HTMLElement, deps: ProviderKeysDeps): { dispose(): void; settled(): Promise<void> } {
  box.dataset.apiKeys = "";
  box.tabIndex = -1;
  let alive = true;
  let pending: Promise<void> = Promise.resolve();
  const list = el("div", "pkeys");
  const dialog = el("div");
  const status = statusLine();
  box.append(el("div", "n", () => keysText("heading")), list, dialog, status);

  const errorText = (e: unknown): string => e instanceof OfflineError ? keysText("offline") : e instanceof ApiError && e.detail.trim() !== "" && e.status < 500 ? e.detail : keysText("saveFailed");
  let shown: ProviderKeyOut[] = [];
  let removing: string | null = null;

  const visibleRows = (): ProviderKeyOut[] => shown.filter((p) => p.configured || p.status === "incomplete");
  const missingFields = (p: ProviderKeyOut): string[] => {
    const missing: string[] = [];
    if (!p.key_tail) missing.push(keysText("key"));
    if (p.id === "openai_compatible") {
      if (!p.base_url) missing.push(keysText("endpoint"));
      if (!p.model) missing.push(keysText("model"));
    } else if (p.status_detail === "no_usable_model") {
      missing.push(keysText("model"));
    } else if (missing.length === 0) {
      if (p.base_url === null) missing.push(keysText("endpoint"));
      if (p.model === null) missing.push(keysText("model"));
    }
    return missing;
  };
  const draw = (): void => {
    list.replaceChildren();
    const active = visibleRows();
    if (active.length === 0) list.append(el("div", "muted", () => keysText("none")));
    for (const p of active) {
      const row = el("div", "pkey");
      row.dataset.provider = p.id;
      const name = el("span", "pname", setupProviderName({ id: p.id, provider_name: p.provider_name }));
      const tail = el("code", "ptail", p.key_tail ?? "—");
      const state = el(
        "span",
        `pstate ${p.status}`,
        () => (p.status === "incomplete" ? tr("provider.statusIncomplete") : keysText(`status.${p.status}` as keyof typeof messages)),
      );
      const fields = p.status === "incomplete" ? missingFields(p) : [];
      const missingHint = fields.length > 0
        ? el("span", "muted pmissing", () => tr("provider.missingFields", { v0: fields.join(uiLanguage() === "zh" ? "、" : ", ") }))
        : null;
      if (missingHint) missingHint.dataset.role = "provider-missing";
      const edit = btn(() => keysText("edit"), "xs", () => openDialog(p));
      edit.dataset.action = "edit-provider";
      const remove = btn(() => keysText(removing === p.id ? "confirmRemove" : "remove"), "xs", () => {
        if (removing !== p.id) {
          removing = p.id;
          if (p.id === "openai_compatible" || p.base_url || p.model) setStatus(status, keysText("removeClearsExtra"));
          draw();
          return;
        }
        removing = null;
        void save({ provider: p.id, remove: true });
      });
      remove.dataset.action = "remove-provider";
      row.append(name, tail, state, ...(missingHint ? [missingHint] : []), edit, remove);
      list.append(row);
    }
    const add = btn(() => keysText("add"), "xs", () => openDialog(null));
    add.dataset.action = "add-provider";
    list.append(add);
  };

  const closeDialog = (): void => { dialog.replaceChildren(); };
  const openDialog = (p: ProviderKeyOut | null): void => {
    closeDialog();
    const catalog = deps.catalog();
    const configured = new Set(visibleRows().map((x) => x.id));
    const choiceMap = new Map<string, string>();
    if (p) {
      choiceMap.set(p.id, setupProviderName({ id: p.id, provider_name: p.provider_name }));
    } else {
      for (const g of [...providerGroups(catalog?.models ?? []).configured, ...providerGroups(catalog?.models ?? []).unconfigured]) {
        if (!configured.has(g.id)) choiceMap.set(g.id, g.name);
      }
      for (const row of shown) {
        if (!configured.has(row.id) && !choiceMap.has(row.id)) {
          choiceMap.set(row.id, setupProviderName({ id: row.id, provider_name: row.provider_name }));
        }
      }
      if (!configured.has("openai_compatible") && !choiceMap.has("openai_compatible")) {
        choiceMap.set("openai_compatible", setupProviderName({ id: "openai_compatible", provider_name: "" }));
      }
    }
    const choices = [...choiceMap.entries()].map(([id, name]) => [id, name] as const);
    const d = el("div", "pdialog");
    d.setAttribute("role", "dialog");
    const provider = selectBox(choices, p?.id ?? choices[0]?.[0] ?? null, () => keysText("provider"));
    provider.disabled = p !== null;
    const key = el("input");
    key.type = "password"; key.autocomplete = "off"; key.dataset.field = "api-key";
    key.placeholder = p?.key_tail ? keysText("keyKeep") : "";
    key.setAttribute("aria-label", keysText("key"));
    const endpoint = el("input");
    endpoint.type = "text"; endpoint.value = p?.base_url ?? ""; endpoint.dataset.field = "base-url";
    endpoint.setAttribute("aria-label", keysText("endpoint"));
    const endpointRow = el("label", "pfield", () => keysText("endpoint"));
    endpointRow.append(endpoint);
    const model = el("input");
    model.type = "text"; model.value = p?.model ?? ""; model.dataset.field = "model";
    model.setAttribute("aria-label", keysText("model"));
    const modelRow = el("label", "pfield", () => keysText("model"));
    modelRow.append(model);
    const sync = (): void => {
      const custom = provider.value === "openai_compatible";
      endpointRow.hidden = !custom;
      modelRow.hidden = !custom;
    };
    provider.onchange = sync; sync();
    const problem = statusLine();
    const ok = btn(() => keysText("save"), "primary", () => {
      const k = key.value.trim();
      if (k === "" && (!p || !p.key_tail)) { setStatus(problem, keysText("keyRequired")); return; }
      const url = endpoint.value.trim();
      const mod = model.value.trim();
      if (!endpointRow.hidden && (!p || p.status === "incomplete") && (url === "" || mod === "")) {
        setStatus(problem, keysText("compatibleRequired"));
        return;
      }
      const body: ProviderKeyIn = {
        provider: provider.value,
        ...(k !== "" ? { api_key: k } : {}),
        ...(!endpointRow.hidden && url !== "" ? { base_url: url } : {}),
        ...(!modelRow.hidden && mod !== "" ? { model: mod } : {}),
      };
      ok.disabled = true; setStatus(problem, keysText("saving"));
      void save(body).then((done) => { if (!alive) return; if (done) closeDialog(); else { ok.disabled = false; setStatus(problem, errorMessage); } });
    });
    ok.dataset.action = "save-provider";
    const cancel = btn(() => keysText("cancel"), "", closeDialog);
    const label = (text: () => string, control: HTMLElement): HTMLElement => { const l = el("label", "pfield", text); l.append(control); return l; };
    d.append(label(() => keysText("provider"), provider), label(() => keysText("key"), key), endpointRow, modelRow, problem, el("div", "row"));
    d.lastElementChild!.append(ok, cancel);
    dialog.append(d);
    key.focus();
  };

  let errorMessage = "";
  /** Saves (or removes) one provider, then refreshes the model catalog. Resolves false when the key itself was not saved. */
  const save = (body: ProviderKeyIn): Promise<boolean> => {
    errorMessage = "";
    setStatus(status, keysText("saving"));
    const run = deps.port.saveProvider(body).then(async (out) => {
      if (!alive) return true;
      shown = out.providers; draw();
      if (out.persisted === false) {
        setStatus(status, keysText("processOnly"));
        ewNotice(keysText("processOnly"));
      } else {
        setStatus(status, "");
      }
      try { const models = await deps.port.refreshModels(); if (alive) deps.onModels(models); }
      catch { if (alive) { setStatus(status, keysText("refreshFailed")); ewNotice(keysText("refreshFailed")); } }
      return true;
    }, (e: unknown) => {
      if (!alive) return false;
      errorMessage = errorText(e); setStatus(status, errorMessage); ewNotice(errorMessage);
      return false;
    });
    pending = run.then(() => undefined);
    return run;
  };

  const read = (): void => {
    pending = deps.port.listProviders().then((out) => { if (alive) { shown = out.providers; draw(); } }, (e: unknown) => {
      if (!alive) return;
      list.replaceChildren(el("span", "muted", () => e instanceof OfflineError ? keysText("offline") : keysText("readFailed")), btn(() => keysText("retry"), "link", read));
    });
  };
  read();
  return { dispose: () => { alive = false; }, settled: () => pending };
}
