/** Bot, prompt and assessment sections mounted in the shared Obsidian settings UI. */
import { el } from "../ui/ew";
import { switchButton } from "../ui/settings-rows";
import { type WikiActions, writeBlocked } from "./actions";
import { settingsSection } from "./bot/render-settings";
import { ENGINE_COPY } from "./engine-copy";
import { setupText } from "../setup-copy";
import { PROMPT_COPY } from "./prompt-copy";
import { qTip } from "./q-tip";
import { settingReady } from "./render-common";
import type { SettingSection } from "./controller/engine";
import type { PromptStepOut } from "./schema";
import type { Load, WikiState } from "./state";

export interface EngineSettingsHost {
  state(): WikiState;
  subscribe(fn: () => void): () => void;
  actions: WikiActions;
  load(section: SettingSection): void;
}

/** 自动改进讲解和助手: the heading with its ? and the switch (like 开启 Bot); the switch shows only what the server answered. */
function rsiSection(x: HTMLElement, s: WikiState, a: WikiActions, reload: () => void): void {
  const heading = el("h2", "row u-between");
  const name = el("span", "row", () => (ENGINE_COPY.rsiTitle));
  name.append(qTip(() => (ENGINE_COPY.rsiHelp), () => (ENGINE_COPY.rsiHelpLabel)));
  heading.append(name);
  x.append(heading);
  const st = s.rsiSwitch;
  if (!settingReady(x, s, st, "rsi-switch-error", reload, "rsi-switch-reload")) return;
  const sw = switchButton(st.value, () => (ENGINE_COPY.rsiTitle), (on) => {
    sw.setAttribute("aria-checked", String(st.value));
    a.setRsiSwitch(on);
  });
  sw.id = "rsi-enabled";
  sw.disabled = writeBlocked(s);
  heading.append(sw);
}

/** 提示词设置: a row per step (「改过」 when the user changed it, 「格式已变更」 when its wording may not fit); a row opens its
 * editor; its ? says what the step does (the backend's description, PromptStepOut.description). */
function promptsSection(x: HTMLElement, s: WikiState, a: WikiActions, reload: () => void): void {
  x.append(el("h2", "", () => (PROMPT_COPY.title)));
  const row = (st: PromptStepOut): void => {
    const r = el("div", "prow");
    const b = el("button", "pz-go pz-plain");
    b.type = "button";
    b.dataset.prompt = st.step;
    b.append(el("span", "", () => PROMPT_COPY.name(st.step)));
    r.append(b, el("span", "faint", () => (st.edited ? PROMPT_COPY.edited : "")));
    if (st.format_note !== "") { const t = el("span", "faint", () => (PROMPT_COPY.formatChanged)); t.dataset.role = "format-note"; r.append(t); }
    r.onclick = () => a.openPrompt(st.step);
    const tip = qTip(() => PROMPT_COPY.help(st.step, st.description), () => (PROMPT_COPY.helpLabel(PROMPT_COPY.name(st.step))));
    tip.addEventListener("click", (e) => e.stopPropagation());
    r.append(tip);
    x.append(r);
  };
  const p: Load<PromptStepOut[]> = s.prompts;
  if (!settingReady(x, s, p, "prompts-error", reload, "prompts-reload")) return;
  for (const category of ["global", "planning", "materials", "writing", "review", "assistant", "memory"] as const) {
    const steps = p.value.filter((st) => st.category === category);
    if (!steps.length) continue;
    const heading = el("h3", "", () => PROMPT_COPY.category(category));
    heading.dataset.promptCategory = category;
    x.append(heading);
    for (const st of steps.sort((a, b) => Number(b.step === "language_style") - Number(a.step === "language_style"))) row(st);
  }
}

/** 掌握程度评估参数: a row per θ_infer path, the name and the value right-aligned, its ? the backend's description. */
function paramsSection(x: HTMLElement, s: WikiState, reload: () => void): void {
  x.append(el("h2", "", () => (ENGINE_COPY.paramsTitle)));
  if (!settingReady(x, s, s.engine, "engine-error", reload, "engine-reload")) return;
  for (const p of s.engine.value.params) {
    const r = el("div", "srow");
    r.dataset.param = p.path;
    const l = el("div");
    const label = (): string => ENGINE_COPY.paramLabel(p.path, p.label);
    l.append(el("div", "n", label));
    const v = el("div", "row", p.value);
    v.classList.add("ew-u-param-value");
    v.append(qTip(() => ENGINE_COPY.paramHelp(p.path, p.description), () => (ENGINE_COPY.paramHelpLabel(label()))));
    r.append(l, v);
    x.append(r);
  }
}


export function mountEngineSettings(box: HTMLElement, host: EngineSettingsHost): { dispose(): void } {
  let alive = true;
  let previous: WikiState | null = null;
  const bot = el("section"), rsi = el("section"), prompts = el("section"), params = el("section");
  // Prompt editors and the assessment parameters are for tuning, folded under 高级设置.
  const advanced = el("details"); advanced.dataset.section = "advanced";
  advanced.append(el("summary", "", () => setupText("advanced")), prompts, params);
  box.append(bot, rsi, advanced);
  const refresh = (): void => {
    if (!alive) return;
    const s = host.state(), p = previous;
    // the sections read only whether a write runs (writeBlocked), not which: a new busy object of the same write redraws nothing
    const gateChanged = p === null || s.conn !== p.conn || s.configured !== p.configured || (s.busy !== null) !== (p.busy !== null);
    if (gateChanged || s.bot.settings !== p?.bot.settings) {
      const active = bot.doc.activeElement;
      const focused = active?.instanceOf(HTMLInputElement) && bot.contains(active) ? active : null;
      const id = focused?.id, start = focused?.selectionStart ?? null, end = focused?.selectionEnd ?? null;
      bot.replaceChildren(); settingsSection(bot, s, host.actions, () => host.load("botSettings"));
      const next = id ? bot.querySelector<HTMLInputElement>(`[id="${id}"]`) : null;
      if (next && !next.disabled) { next.focus({ preventScroll: true }); if (start !== null && end !== null) next.setSelectionRange(start, end); }
    }
    if (gateChanged || s.rsiSwitch !== p?.rsiSwitch) { rsi.replaceChildren(); rsiSection(rsi, s, host.actions, () => host.load("rsiSwitch")); }
    if (gateChanged || s.prompts !== p?.prompts) { prompts.replaceChildren(); promptsSection(prompts, s, host.actions, () => host.load("prompts")); }
    if (gateChanged || s.engine !== p?.engine) { params.replaceChildren(); paramsSection(params, s, () => host.load("engine")); }
    previous = s;
  };
  refresh();
  const unsubscribe = host.subscribe(refresh);
  for (const section of ["botSettings", "rsiSwitch", "prompts", "engine"] as const) host.load(section);
  return { dispose: () => { alive = false; unsubscribe(); bot.remove(); rsi.remove(); advanced.remove(); } };
}
