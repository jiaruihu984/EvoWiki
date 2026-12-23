/** Bot, prompt and assessment sections mounted in the shared Obsidian settings UI. */
import { localizedAttribute } from "../i18n/index";
import { btn, el } from "../ui/ew";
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

/** The kinds of suggestion he turned off (不再提醒此类建议), each with × to hear of it again; none: nothing. */
function mutedKinds(s: WikiState, a: WikiActions): HTMLElement | null {
  const muted = s.rsiInboxPref.kind === "ready" ? s.rsiInboxPref.value.muted_classes : [];
  if (muted.length === 0) return null;
  const row = el("div", "row");
  row.dataset.role = "rsi-inbox-muted-list";
  row.append(el("span", "faint", () => ENGINE_COPY.rsiInboxMutedLabel));
  for (const fc of muted) {
    const chip = el("span", "chip");
    chip.dataset.mutedClass = fc;
    const remove = btn("×", "chip-remove", () => { remove.disabled = true; a.unmuteRsiFailureClass(fc); });
    remove.dataset.action = "rsi-unmute";
    remove.dataset.failureClass = fc;
    localizedAttribute(remove, "aria-label", () => ENGINE_COPY.rsiInboxUnmuteLabel(fc));
    remove.disabled = writeBlocked(s) || s.demo;
    chip.append(el("span", "", fc), remove);
    row.append(chip);
  }
  return row;
}

/**
 * Stateful in-place renderer for 自动改进讲解和助手: updates the switch and the turned-off
 * kinds in place without tearing down the section container when `s.busy` changes.
 */
class RsiSectionPanel {
  private readonly heading: HTMLHeadingElement = el("h2", "row u-between");
  private switchBtn: HTMLButtonElement | null = null;
  private switchValue = false;
  private switchWriting = false;
  private statusEl: HTMLDivElement | null = null;
  private lastSwitchKind: string | null = null;
  private muted: HTMLElement | null = null;

  constructor(private readonly root: HTMLElement, private readonly host: EngineSettingsHost) {
    const name = el("span", "row", () => ENGINE_COPY.rsiTitle);
    name.append(qTip(() => ENGINE_COPY.rsiHelp, () => ENGINE_COPY.rsiHelpLabel));
    this.heading.append(name);
    this.root.append(this.heading);
  }

  update(s: WikiState, gateChanged: boolean, switchChanged: boolean, inboxChanged: boolean): void {
    const st = s.rsiSwitch;
    if (st.kind === "unavailable") {
      if (this.switchBtn) { this.switchBtn.remove(); this.switchBtn = null; }
      if (this.lastSwitchKind !== "unavailable") {
        this.clearStatus();
        this.statusEl = el("div", "muted", () => setupText("labDisabled"));
        this.heading.after(this.statusEl);
        this.lastSwitchKind = "unavailable";
      }
      this.muted?.remove();
      return;
    }

    if (st.kind === "ready") {
      this.clearStatus();
      if (s.conn === "offline") {
        const box = el("div");
        settingReady(box, s, st, "rsi-switch-error", () => this.host.load("rsiSwitch"), "rsi-switch-reload");
        if (box.childElementCount > 0) {
          this.statusEl = box;
          this.heading.after(box);
        }
      }
      this.lastSwitchKind = "ready";
      this.switchValue = st.value;
      if (!this.switchBtn) {
        const sw = switchButton(st.value, () => ENGINE_COPY.rsiTitle, (on) => {
          sw.setAttribute("aria-checked", String(this.switchValue));
          // one write at a time: the switch is off until the server has answered (the redraw gives it its state)
          const out = this.host.actions.setRsiSwitch(on);
          if (typeof (out as { then?: unknown } | null)?.then === "function") {
            this.switchWriting = true;
            sw.disabled = true;
            const back = (): void => { this.switchWriting = false; sw.disabled = writeBlocked(this.host.state()); };
            (out as PromiseLike<unknown>).then(back, back);
          }
        });
        sw.id = "rsi-enabled";
        this.switchBtn = sw;
        this.heading.append(sw);
      } else {
        this.switchBtn.setAttribute("aria-checked", String(st.value));
      }
      this.switchBtn.disabled = writeBlocked(s) || this.switchWriting;
    } else if (switchChanged || gateChanged || this.lastSwitchKind !== st.kind) {
      if (this.switchBtn) { this.switchBtn.remove(); this.switchBtn = null; }
      this.clearStatus();
      const box = el("div");
      settingReady(box, s, st, "rsi-switch-error", () => this.host.load("rsiSwitch"), "rsi-switch-reload");
      if (box.childElementCount > 0) {
        this.statusEl = box;
        this.heading.after(box);
      }
      this.lastSwitchKind = st.kind;
    }

    if (inboxChanged || gateChanged || switchChanged) {
      this.muted?.remove();
      this.muted = mutedKinds(s, this.host.actions);
      if (this.muted) this.root.append(this.muted);
    }
  }

  private clearStatus(): void {
    if (this.statusEl) { this.statusEl.remove(); this.statusEl = null; }
  }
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
  let botReadyMounted = false;
  const bot = el("section"), rsi = el("section"), prompts = el("section"), params = el("section");
  const rsiPanel = new RsiSectionPanel(rsi, host);
  // Prompt editors and the assessment parameters are for tuning, folded under 高级设置.
  const advanced = el("details"); advanced.dataset.section = "advanced";
  advanced.append(el("summary", "", () => setupText("advanced")), prompts, params);
  box.append(bot, rsi, advanced);
  const refresh = (): void => {
    if (!alive) return;
    const s = host.state(), p = previous;
    // the sections read only whether a write runs (writeBlocked), not which: a new busy object of the same write redraws nothing
    const connChanged = p === null || s.conn !== p.conn || s.configured !== p.configured;
    const busyChanged = p === null || (s.busy !== null) !== (p.busy !== null) || s.demo !== p.demo;
    const gateChanged = connChanged || busyChanged;
    const botChanged = p === null || s.bot.settings !== p.bot.settings;
    if (botChanged || connChanged || (busyChanged && !botReadyMounted)) {
      const active = bot.doc.activeElement;
      const focused = active?.instanceOf(HTMLInputElement) && bot.contains(active) ? active : null;
      const id = focused?.id, start = focused?.selectionStart ?? null, end = focused?.selectionEnd ?? null;
      bot.replaceChildren(); settingsSection(bot, s, host.actions, () => host.load("botSettings"));
      botReadyMounted = s.bot.settings.kind === "ready";
      const next = id ? bot.querySelector<HTMLInputElement>(`[id="${id}"]`) : null;
      if (next && !next.disabled) { next.focus({ preventScroll: true }); if (start !== null && end !== null) next.setSelectionRange(start, end); }
    } else if (busyChanged && botReadyMounted) {
      const enabled = bot.querySelector<HTMLButtonElement>("#bot-enabled");
      if (enabled) enabled.disabled = writeBlocked(s);
    }

    const switchChanged = p === null || s.rsiSwitch !== p.rsiSwitch;
    const inboxChanged = p === null || s.rsiInboxPref !== p.rsiInboxPref;
    if (gateChanged || switchChanged || inboxChanged) {
      rsiPanel.update(s, gateChanged, switchChanged, inboxChanged);
    }

    if (p === null || s.prompts !== p.prompts || connChanged || (busyChanged && s.prompts.kind !== "ready")) {
      prompts.replaceChildren(); promptsSection(prompts, s, host.actions, () => host.load("prompts"));
    }
    if (p === null || s.engine !== p.engine || connChanged || (busyChanged && s.engine.kind !== "ready")) {
      params.replaceChildren(); paramsSection(params, s, () => host.load("engine"));
    }
    previous = s;
  };
  refresh();
  const unsubscribe = host.subscribe(refresh);
  for (const section of ["botSettings", "rsiSwitch", "rsiInboxPref", "prompts", "engine"] as const) host.load(section);
  return { dispose: () => { alive = false; unsubscribe(); bot.remove(); rsi.remove(); advanced.remove(); } };
}
