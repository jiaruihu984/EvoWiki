/**
 * The provider-grouped two-level model menu shared by the chat composer's picker and 设置 → 模型: providers (the ones with a
 * key first; those without one folded at the bottom, each linking to the key setup), the browsed provider's models with a
 * 识图 tag when the model reads images, and the current model's reasoning levels (极低 / 低 / 中 / 高 as the server names them).
 * Pure DOM from a state: the caller owns the state and redraws on every action.
 */
import type { LevelOut, ModelOut } from "../generated/assistant";
import { i18n, tr } from "../i18n";
import { modelReasoning } from "../model-reasoning";
import { setupProviderName } from "../setup-copy";
import { qTip } from "../wiki/q-tip";
import { s as svg } from "./svg";
import { el } from "./ew";

const messages = {
  feature: ["当前更改：{{name}}", "Changing: {{name}}"],
  featureAssistant: ["对话助手", "Chat assistant"], featurePage: ["页面撰写", "Page writing"],
  vision: ["识图", "Vision"],
  visionTip: ["可以读图片", "Can read images"],
  unconfigured: ["未配置的厂商（{{n}}）", "Providers without a key ({{n}})"],
  setupKey: ["配置 Key", "Add key"],
  noKey: ["未配置 API Key", "No API key"],
  provider: ["厂商", "Provider"], model: ["模型", "Model"], reasoning: ["思考强度", "Reasoning level"],
} as const;
for (const [locale, index] of [["zh", 0], ["en", 1]] as const) i18n.addResourceBundle(locale, "translation", Object.fromEntries(Object.entries(messages).map(([key, pair]) => [`modelMenu.${key}`, pair[index]])), true, true);
export const menuText = (key: keyof typeof messages, values?: Record<string, unknown>): string => tr(`modelMenu.${key}`, values);

interface ProviderGroup { id: string; name: string; models: ModelOut[]; configured: boolean }
/** Providers in catalog order, those with a key first (the rest keep their order after them). */
export function providerGroups(list: readonly ModelOut[]): { configured: ProviderGroup[]; unconfigured: ProviderGroup[] } {
  const groups = new Map<string, ProviderGroup>();
  for (const m of list) {
    const g = groups.get(m.provider) ?? { id: m.provider, name: setupProviderName({ id: m.provider, provider_name: m.provider_name }), models: [], configured: false };
    g.models.push(m);
    if (m.configured) g.configured = true;
    groups.set(m.provider, g);
  }
  const all = [...groups.values()];
  return { configured: all.filter((g) => g.configured), unconfigured: all.filter((g) => !g.configured) };
}

interface ModelMenuState {
  list: readonly ModelOut[]; current: string | null; reasoning: string | null;
  /** The provider whose models are listed (browsing, not choosing). */
  provider: string | null; pending: boolean; unconfiguredOpen: boolean;
  /** Which feature a pick changes, shown as the menu's first line. */
  feature?: string;
  /** Optional clear choice (e.g. resetting `vision` back to unconfigured). */
  clearLabel?: string;
}
interface ModelMenuActions {
  browse(provider: string): void; pick(model: ModelOut, reasoning: string): void; level(level: LevelOut): void;
  toggleUnconfigured(): void;
  /** Opens the key setup for this provider; without it an unconfigured provider is just listed. */
  setupKey?(provider: string): void;
  /** Clears the current area's explicit model selection (e.g. `vision` -> `null`). */
  clear?(): void;
}

const tickIcon = (): SVGElement => svg("svg", { viewBox: "0 0 24 24", "aria-hidden": "true" }, svg("path", { d: "M5 12.5l4.5 4.5L19 7.5" }));
const chevIcon = (): SVGElement => svg("svg", { viewBox: "0 0 24 24", "aria-hidden": "true" }, svg("path", { d: "M7 10l5 5 5-5" }));

export function fillModelMenu(menu: HTMLElement, st: ModelMenuState, act: ModelMenuActions): void {
  const cur = st.list.find((x) => x.id === st.current);
  const { configured, unconfigured } = providerGroups(st.list);
  const provider = st.provider ?? cur?.provider ?? configured[0]?.id ?? null;
  const row = (content: (it: HTMLButtonElement) => void, selected: boolean, disabled: boolean, action: () => void, reason = ""): HTMLButtonElement => {
    const wrap = el("div", "mrow");
    const it = el("button", "mitem");
    it.type = "button";
    it.setAttribute("role", "menuitemradio");
    it.setAttribute("aria-checked", String(selected));
    it.disabled = disabled || st.pending;
    content(it);
    if (selected) it.append(tickIcon());
    it.onclick = action;
    wrap.append(it);
    if (disabled && reason) wrap.append(qTip(reason, () => reason));
    menu.append(wrap);
    return it;
  };
  const section = (name: string): void => { const t = el("div", "muted", name); t.setAttribute("role", "presentation"); menu.append(t); };
  if (st.feature) { const f = el("div", "muted mfeature", menuText("feature", { name: st.feature })); f.setAttribute("role", "presentation"); menu.append(f); }
  if (st.clearLabel && act.clear) {
    const clearLabel = st.clearLabel;
    const c = row((it) => it.append(el("span", "", clearLabel)), st.current === null, false, () => act.clear?.());
    c.dataset.action = "clear-model";
    menu.append(el("hr"));
  }
  section(menuText("provider"));
  for (const g of configured) row((it) => it.append(el("span", "", g.name)), g.id === provider, false, () => act.browse(g.id));
  if (unconfigured.length > 0) {
    const toggle = el("button", "mitem mfold");
    toggle.type = "button";
    toggle.setAttribute("aria-expanded", String(st.unconfiguredOpen));
    toggle.dataset.action = "toggle-unconfigured";
    toggle.append(el("span", "", menuText("unconfigured", { n: unconfigured.length })), chevIcon());
    toggle.onclick = () => act.toggleUnconfigured();
    menu.append(toggle);
    if (st.unconfiguredOpen) for (const g of unconfigured) {
      const it = row((b) => b.append(el("span", "", g.name), el("span", "muted", act.setupKey ? menuText("setupKey") : menuText("noKey"))), false, act.setupKey === undefined, () => act.setupKey?.(g.id), g.models.find((m) => m.reason)?.reason ?? menuText("noKey"));
      it.dataset.provider = g.id;
    }
  }
  menu.append(el("hr")); section(menuText("model"));
  for (const x of st.list.filter((x) => x.provider === provider)) {
    row((it) => {
      it.append(el("span", "", x.name));
      if (x.vision) { const tag = el("span", "vtag", `[${menuText("vision")}]`); tag.title = menuText("visionTip"); it.append(tag); }
    }, x.id === cur?.id, !x.available, () => act.pick(x, modelReasoning(x.levels, st.reasoning)), x.reason);
  }
  if (cur && cur.provider === provider && cur.levels.length > 0) {
    menu.append(el("hr")); section(menuText("reasoning"));
    for (const l of cur.levels) row((it) => it.append(el("span", "", l.name)), l.reasoning === st.reasoning, !cur.available, () => act.level(l));
  }
}
