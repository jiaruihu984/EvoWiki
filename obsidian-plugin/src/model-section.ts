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
import { broadcastModelsRefreshed } from "./bootstrap/shared";
import { setupProviderName } from "./setup-copy";
import { renderProviderKeys } from "./provider-keys";
import type { ProviderKeyPort } from "./setup-service";
import { fillModelMenu, menuText } from "./ui/model-menu";
import { openMenuAt } from "./ui/floating";
import { s as svg } from "./ui/svg";
import { btn, el } from "./ui/ew";
import { ewNotice } from "./ui/ew-notice";
import { qTip } from "./wiki/q-tip";
import { setStatus, settingRow, statusLine } from "./ui/settings-rows";

const messages = {
  heading: ["模型", "Models"],
  assistant: ["助手回答", "Assistant answers"], planner: ["路径规划", "Path planning"],
  page: ["页面撰写", "Page writing"], vision: ["图片查看", "Image viewing"],
  background: ["后台处理", "Background work"], rsi: ["RSI 自我改进", "RSI self-improvement"],
  model: ["模型", "Model"], reasoning: ["思考强度", "Reasoning level"],
  removed: ["当前型号已移除，请重新选择。", "The current model was removed. Choose a model."],
  unselected: ["请选择模型", "Choose a model"],
  unconfigured: ["未配置", "Not configured"],
  needsSettings: ["填写服务地址和用户名后可选择模型。", "Set the server address and user name to choose models."],
  openFailed: ["无法打开模型设置，请重试。", "Could not open model settings. Please retry."],
  readFailed: ["模型列表读取失败。", "Could not read the models."], offline: ["未连接到服务器", "Not connected to the server"],
  reread: ["重试", "Retry"], saving: ["正在保存…", "Saving…"], saveFailed: ["没有保存，请重试。", "Not saved. Try again."],
} as const;
for (const [locale, index] of [["zh", 0], ["en", 1]] as const) i18n.addResourceBundle(locale, "translation", Object.fromEntries(Object.entries(messages).map(([key, pair]) => [`models.${key}`, pair[index]])), true, true);
const menuLabel = (key: "vision"): string => menuText(key);
export const modelText = (key: keyof typeof messages): string => tr(`models.${key}`);

interface ModelSectionDeps { client: ModelPort; configured: () => boolean; providers?: ProviderKeyPort }

export function renderModelSection(sec: HTMLElement, deps: ModelSectionDeps): { dispose(): void; settled(): Promise<void> } {
  sec.dataset.modelSettings = "";
  sec.tabIndex = -1;
  let alive = true;
  let pending: Promise<void> = Promise.resolve();
  const keysBox = el("div", "pkeys-box");
  const body = el("div");
  const status = statusLine();
  sec.append(keysBox, body, status);
  let keys: ReturnType<typeof renderProviderKeys> | null = null;
  let closeMenu: (() => void) | null = null;
  const handle = { dispose(): void { alive = false; keys?.dispose(); closeMenu?.(); }, settled: () => Promise.all([pending, keys?.settled()]).then(() => undefined) };
  if (!deps.configured()) { keysBox.hidden = true; body.append(el("div", "muted", () => modelText("needsSettings"))); return handle; }

  const controls: HTMLButtonElement[] = [];
  const open = { area: null as string | null, provider: null as string | null, more: false };
  const draw = (out: ModelsOut, pendingChoice?: AreaModelOut): void => {
    controls.length = 0;
    closeMenu?.();
    body.replaceChildren();
    for (const area of MODEL_AREAS) {
      const pick = pendingChoice?.area === area ? pendingChoice : out.areas.find((a) => a.area === area);
      const current = out.models.find((m) => m.id === pick?.current);
      const level = current?.levels.find((l) => l.reasoning === pick?.reasoning);
      const trigger = el("button", "mpick mpick-set");
      trigger.type = "button";
      trigger.dataset.area = area;
      trigger.setAttribute("aria-haspopup", "menu");
      trigger.setAttribute("aria-label", `${modelText(area)} · ${modelText("model")}`);
      const emptyLabel = area === "vision" ? modelText("unconfigured") : modelText("unselected");
      const label = current ? `${setupProviderName({ id: current.provider, provider_name: current.provider_name })} · ${current.name}` : (pick?.current ?? emptyLabel);
      trigger.append(el("span", "", level && current && current.levels.length > 1 ? `${label} · ${level.name}` : label));
      if (current?.vision) trigger.append(el("span", "vtag", `[${menuLabel("vision")}]`));
      trigger.append(svg("svg", { viewBox: "0 0 24 24", "aria-hidden": "true" }, svg("path", { d: "M7 10l5 5 5-5" })));
      trigger.onclick = (e) => { e.stopPropagation(); toggle(trigger, area, out, pick); };
      controls.push(trigger);
      const row = el("div", "row");
      row.append(trigger);
      const why = current?.reason || (pick?.current && !current ? modelText("removed") : "");
      if (why) row.append(qTip(() => current?.reason || modelText("removed"), () => `${modelText(area)} · ${modelText("model")}`));
      settingRow(body, () => modelText(area), null, row);
    }
  };

  /** One area's menu: the same provider-grouped two-level menu the chat composer uses. */
  const toggle = (trigger: HTMLButtonElement, area: string, out: ModelsOut, pick: AreaModelOut | undefined, keep = false): void => {
    const was = open.area === area && closeMenu !== null && !keep;
    closeMenu?.();
    if (was) { open.area = null; return; }
    if (open.area !== area) { open.area = area; open.provider = null; open.more = false; }
    trigger.setAttribute("aria-expanded", "true");
    const menu = el("div", "mmenu");
    menu.setAttribute("role", "menu");
    menu.onclick = (e) => e.stopPropagation();
    const list = area === "vision" ? out.models.filter((m) => m.vision) : out.models;
    const cur = list.find((m) => m.id === pick?.current);
    const redraw = (): void => toggle(trigger, area, out, pick, true);
    fillModelMenu(menu, { list, current: pick?.current ?? null, reasoning: pick?.reasoning ?? null, provider: open.provider ?? cur?.provider ?? null,
      pending: trigger.disabled, unconfiguredOpen: open.more, feature: modelText(area as never),
      ...(area === "vision" ? { clearLabel: modelText("unconfigured") } : {}) }, {
      browse: (id) => { open.provider = id; redraw(); },
      pick: (m, reasoning) => { select({ area: area as never, model: m.id, reasoning }, out); },
      level: (l) => { save({ area: area as never, reasoning: l.reasoning }); },
      toggleUnconfigured: () => { open.more = !open.more; redraw(); },
      setupKey: () => { closeMenu?.(); keysBox.scrollIntoView?.({ block: "center" }); keysBox.focus(); },
      ...(area === "vision" ? { clear: () => { save({ area: "vision", model: null }); } } : {}),
    });
    const wrap = trigger.parentElement!;
    wrap.append(menu);
    const stop = openMenuAt(trigger, menu, () => { closeMenu?.(); open.area = null; }, false, { placement: "bottom-start", gap: 4 });
    const away = (): void => { closeMenu?.(); open.area = null; };
    trigger.ownerDocument.addEventListener("click", away);
    closeMenu = () => {
      stop(); menu.remove(); trigger.removeAttribute("aria-expanded");
      trigger.ownerDocument.removeEventListener("click", away);
      closeMenu = null;
    };
  };
  const select = (pick: ModelIn, out: ModelsOut): void => {
    const selected = out.models.find((m) => m.id === pick.model)!;
    closeMenu?.();
    draw(out, { area: pick.area as never, current: selected.id, reasoning: pick.reasoning ?? null });
    save(pick);
  };

  let shown: ModelsOut | null = null;
  const save = (pick: ModelIn): void => {
    closeMenu?.();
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
  if (deps.providers) keys = renderProviderKeys(keysBox, { port: deps.providers, catalog: () => shown, onModels: (out) => { shown = out; draw(out); broadcastModelsRefreshed(out); } });
  else keysBox.hidden = true;
  read();
  return handle;
}
