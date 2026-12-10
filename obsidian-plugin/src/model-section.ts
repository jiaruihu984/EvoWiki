/**
 * 设置 → 模型: each area's model and reasoning level (assistant/contracts.py ModelIn `area`): 页面撰写, 助手回答,
 * 后台处理, RSI 自我改进. One read on open (the catalog and every area's pick); one save per
 * change, everything disabled while it runs; the rows then show the server's answer. A failed read or save is said in
 * the section and as a notice, and the rows show what the server last said.
 */
import { ApiError, OfflineError } from "./api/errors";
import type { ModelPort } from "./assistant/client";
import type { AreaModelOut, ModelIn, ModelsOut } from "./generated/assistant";
import { MODEL_AREAS } from "./generated/service";
import { i18n, tr } from "./i18n";
import { setupProviderName } from "./setup-copy";
import { modelReasoning } from "./model-reasoning";
import { btn, el } from "./ui/ew";
import { ewNotice } from "./ui/ew-notice";
import { qTip } from "./wiki/q-tip";
import { selectBox, setStatus, settingRow, statusLine } from "./ui/settings-rows";

const messages = {
  heading: ["模型", "Models"],
  page: ["页面撰写", "Page writing"], assistant: ["助手回答", "Assistant answers"],
  background: ["后台处理", "Background work"], rsi: ["RSI 自我改进", "RSI self-improvement"],
  model: ["模型", "Model"], reasoning: ["思考强度", "Reasoning level"],
  removed: ["当前型号已移除，请重新选择。", "The current model was removed. Choose a model."],
  unselected: ["请选择模型", "Choose a model"],
  needsSettings: ["填写服务地址和用户名后可选择模型。", "Set the server address and user name to choose models."],
  openFailed: ["无法打开模型设置，请重试。", "Could not open model settings. Please retry."],
  readFailed: ["模型列表读取失败。", "Could not read the models."], offline: ["未连接到服务器", "Not connected to the server"],
  reread: ["重试", "Retry"], saving: ["正在保存…", "Saving…"], saveFailed: ["没有保存，请重试。", "Not saved. Try again."],
} as const;
for (const [locale, index] of [["zh", 0], ["en", 1]] as const) i18n.addResourceBundle(locale, "translation", Object.fromEntries(Object.entries(messages).map(([key, pair]) => [`models.${key}`, pair[index]])), true, true);
export const modelText = (key: keyof typeof messages): string => tr(`models.${key}`);

export interface ModelSectionDeps { client: ModelPort; configured: () => boolean }

export function renderModelSection(sec: HTMLElement, deps: ModelSectionDeps): { dispose(): void; settled(): Promise<void> } {
  sec.dataset.modelSettings = "";
  sec.tabIndex = -1;
  let alive = true;
  let pending: Promise<void> = Promise.resolve();
  const body = el("div");
  const status = statusLine();
  sec.append(body, status);
  const handle = { dispose(): void { alive = false; }, settled: () => pending };
  if (!deps.configured()) { body.append(el("div", "muted", () => modelText("needsSettings"))); return handle; }

  const controls: HTMLSelectElement[] = [];
  const draw = (out: ModelsOut, pendingChoice?: AreaModelOut): void => {
    controls.length = 0;
    body.replaceChildren();
    for (const area of MODEL_AREAS) {
      const pick = pendingChoice?.area === area ? pendingChoice : out.areas.find((a) => a.area === area);
      const current = out.models.find((m) => m.id === pick?.current);
      const options: (readonly [string, string])[] = out.models.map((m) => [m.id, `${setupProviderName({ id: m.provider, provider_name: m.provider_name })} · ${m.name}${m.vision ? " 🖼" : ""}`] as const);
      if (!current) options.unshift([pick?.current ?? "", pick?.current ?? modelText("unselected")]);
      const model = selectBox(options, pick?.current ?? "", () => `${modelText(area)} · ${modelText("model")}`);
      for (const option of model.options) option.disabled = !out.models.find((m) => m.id === option.value)?.available;
      model.dataset.area = area;
      model.onchange = () => {
        const selected = out.models.find((m) => m.id === model.value)!;
        const reasoning = modelReasoning(selected.levels, pick?.reasoning);
        draw(out, { area, current: selected.id, reasoning });
        save({ area, model: selected.id, reasoning });
      };
      const row = el("div", "row");
      row.append(model);
      controls.push(model);
      // one level already picked (默认) is no choice; a stored level the model lacks still gets the box to repair it
      const choice = current !== undefined && (current.levels.length > 1 || !current.levels.some((l) => l.reasoning === pick?.reasoning));
      if (current?.available && current.levels.length && choice) {
        const level = selectBox(current.levels.map((l) => [l.reasoning, l.name] as const), pick?.reasoning ?? null, () => `${modelText(area)} · ${modelText("reasoning")}`);
        if (pick?.reasoning == null) level.selectedIndex = -1;
        level.dataset.areaReasoning = area;
        level.onchange = () => { save({ area, reasoning: level.value }); };
        row.append(level);
        controls.push(level);
      }
      const why = current?.reason || (pick?.current && !current ? modelText("removed") : "");
      if (why) row.append(qTip(() => current?.reason || modelText("removed"), () => `${modelText(area)} · ${modelText("model")}`));
      settingRow(body, () => modelText(area), null, row);
    }
  };

  let shown: ModelsOut | null = null;
  const save = (pick: ModelIn): void => {
    for (const c of controls) c.disabled = true;
    setStatus(status, modelText("saving"));
    pending = deps.client.pickModel(pick).then((out) => {
      if (!alive) return;
      shown = out; draw(out); setStatus(status, "");
    }, (e: unknown) => {
      if (!alive) return;
      const text = e instanceof ApiError && e.status === 409 && e.detail.trim() !== "" ? e.detail : modelText("saveFailed");
      setStatus(status, text); ewNotice(text);
      if (shown) draw(shown);
    });
  };

  const read = (): void => {
    pending = deps.client.listModels().then((out) => { if (alive) { shown = out; draw(out); setStatus(status, ""); } }, (e: unknown) => {
      if (!alive) return;
      const r = el("div", "row");
      r.append(el("span", "muted", () => modelText(e instanceof OfflineError ? "offline" : "readFailed")), btn(() => modelText("reread"), "link", read));
      body.replaceChildren(r);
    });
  };
  read();
  return handle;
}
