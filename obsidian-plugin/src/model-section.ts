/**
 * 设置 → 模型: each area's model and reasoning level (assistant/contracts.py ModelIn `area`): 页面撰写, 助手回答,
 * 后台处理, RSI 自我改进. One read on open (the catalog and every area's pick); one save per
 * change, everything disabled while it runs; the rows then show the server's answer. A failed read or save is said in
 * the section and as a notice, and the rows show what the server last said.
 */
import { ApiError, OfflineError } from "./api/errors";
import type { ModelIn, ModelsOut } from "./generated/assistant";
import { MODEL_AREAS } from "./generated/service";
import { i18n, tr } from "./i18n";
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
  readFailed: ["模型列表读取失败。", "Could not read the models."], offline: ["连不上 EvoWiki 服务。", "Cannot reach the EvoWiki service."],
  reread: ["重新读取", "Read again"], saving: ["正在保存…", "Saving…"], saveFailed: ["没有保存，请重试。", "Not saved. Try again."],
} as const;
for (const [locale, index] of [["zh", 0], ["en", 1]] as const) i18n.addResourceBundle(locale, "translation", Object.fromEntries(Object.entries(messages).map(([key, pair]) => [`models.${key}`, pair[index]])), true, true);
export const modelText = (key: keyof typeof messages): string => tr(`models.${key}`);

export interface ModelPort { listModels(): Promise<ModelsOut>; pickModel(pick: ModelIn): Promise<ModelsOut> }
export interface ModelSectionDeps { client: ModelPort; configured: () => boolean }

export function renderModelSection(sec: HTMLElement, deps: ModelSectionDeps): { dispose(): void; settled(): Promise<void> } {
  let alive = true;
  let pending: Promise<void> = Promise.resolve();
  const body = el("div");
  const status = statusLine();
  sec.append(body, status);
  const handle = { dispose(): void { alive = false; }, settled: () => pending };
  if (!deps.configured()) { body.append(el("div", "muted", () => modelText("needsSettings"))); return handle; }

  const controls: HTMLSelectElement[] = [];
  const draw = (out: ModelsOut): void => {
    controls.length = 0;
    body.replaceChildren();
    for (const area of MODEL_AREAS) {
      const pick = out.areas.find((a) => a.area === area);
      const current = out.models.find((m) => m.id === pick?.current);
      const options: (readonly [string, string])[] = out.models.map((m) => [m.id, `${m.provider_name} · ${m.name}${m.vision ? " 🖼" : ""}`] as const);
      if (!current) options.unshift([pick?.current ?? "", pick?.current ?? modelText("unselected")]);
      const model = selectBox(options, pick?.current ?? "", () => `${modelText(area)} · ${modelText("model")}`);
      for (const option of model.options) option.disabled = !out.models.find((m) => m.id === option.value)?.available;
      model.dataset.area = area;
      model.onchange = () => { save({ area, model: model.value }); };
      const row = el("div", "row");
      row.append(model);
      controls.push(model);
      if (current?.available && current.levels.length) {
        const level = selectBox(current.levels.map((l) => [l.reasoning, l.name] as const), pick?.reasoning ?? null, () => `${modelText(area)} · ${modelText("reasoning")}`);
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
