import { afterEach, describe, expect, it, vi } from "vitest";
import { ApiError } from "../api/errors";
import { setUiLanguage } from "../i18n/index";
import { DEFAULT_BOT_SETTINGS, ENGINE_PARAMS, PROMPT_STEPS } from "./fixtures";
import { ENGINE_COPY } from "./engine-copy";
import { mountEngineSettings } from "./engine-settings";
import { setup } from "./controller-test-kit";
import { fakeActions } from "./render-test-kit";
import { INITIAL_WIKI_STATE, type WikiState } from "./state";

afterEach(() => { document.body.replaceChildren(); setUiLanguage("zh"); });

function draw(s: Partial<WikiState>) {
  const a = fakeActions();
  const box = document.createElement("div");
  document.body.append(box);
  mountEngineSettings(box, { state: () => ({ ...INITIAL_WIKI_STATE, conn: "online", configured: true, ...s }), subscribe: () => () => undefined, actions: a, load: () => undefined });
  return { a, box };
}

describe("设置 · 自动改进讲解和助手", () => {
  it("the heading has the ? and the switch, no line under it; the switch asks and keeps showing what the server said", () => {
    const { a, box } = draw({ rsiSwitch: { kind: "ready", value: false } });
    const sw = box.querySelector<HTMLButtonElement>("#rsi-enabled")!;
    const section = sw.closest("section")!;
    expect(section.querySelector("h2")?.contains(sw)).toBe(true);
    expect(section.querySelector("h2 .ew-qtip .ew-tipbox")?.textContent).toContain(ENGINE_COPY.rsiHelp[1]);
    expect([...section.children].map((e) => e.tagName)).toEqual(["H2"]);
    expect(sw.getAttribute("aria-checked")).toBe("false");
    sw.click();
    expect(a.setRsiSwitch).toHaveBeenCalledWith(true);
    expect(sw.getAttribute("aria-checked")).toBe("false");
  });

  it("the controller reads the switch with the settings and writes it", async () => {
    const { c, api } = setup();
    await c.loadEngine();
    expect(c.state.rsiSwitch).toEqual({ kind: "ready", value: false });
    await c.setRsiSwitch(true);
    expect(c.state.rsiSwitch).toEqual({ kind: "ready", value: true });
    expect((await api.rsiSwitch()).on).toBe(true);
    const fail = vi.spyOn(api, "putRsiSwitch").mockRejectedValueOnce(new Error("x"));
    await c.setRsiSwitch(false);
    expect(fail).toHaveBeenCalled();
    expect(c.state.rsiSwitch).toEqual({ kind: "ready", value: true });
  });

  it("a switch refused for missing models stays off and says to reopen initial setup", async () => {
    const { c, api, notices } = setup();
    await c.loadEngine();
    vi.spyOn(api, "putRsiSwitch").mockRejectedValueOnce(new ApiError(409, "请在设置中补全 RSI 配置", "rsi_setup_incomplete"));
    await c.setRsiSwitch(true);
    expect(c.state.rsiSwitch).toEqual({ kind: "ready", value: false });
    expect(notices).toEqual([ENGINE_COPY.rsiSetupIncomplete]);
  });
});


describe("参数 rows", () => {
  it("name a parameter in the UI language; one this build does not know keeps the server's name", () => {
    const params = [ENGINE_PARAMS[0]!, { ...ENGINE_PARAMS[0]!, path: "new_param", label: "新参数" }];
    const { box } = draw({ engine: { kind: "ready", value: { prompts: [], params } } });
    const names = (): string[] => [...box.querySelectorAll("[data-param] .ew-n")].map((n) => n.textContent ?? "");
    expect(names()).toEqual(["测验结果权重", "新参数"]);
    setUiLanguage("en");
    expect(names()).toEqual(["Quiz result weight", "新参数"]);
  });
});

describe("prompt categories", () => {
  it("groups prompts by category with global style first and localized labels", () => {
    const { box, a } = draw({ prompts: { kind: "ready", value: [...PROMPT_STEPS].reverse() } });
    const headings = [...box.querySelectorAll<HTMLElement>("[data-prompt-category]")];
    expect(headings.map((h) => h.dataset.promptCategory)).toEqual(["global", "planning", "materials", "writing", "review", "assistant", "memory"]);
    expect(headings[0]?.textContent).toBe("全局");
    const first = box.querySelector<HTMLButtonElement>("[data-prompt]")!;
    expect(first.dataset.prompt).toBe("language_style");
    expect(first.textContent).toBe("语言风格");
    first.click();
    expect(a.openPrompt).toHaveBeenCalledWith("language_style");
    setUiLanguage("en");
    expect(headings[0]?.textContent).toBe("Global");
    expect(first.textContent).toBe("Language style");
  });
});

it.each(["initial", "refresh", "put"])("shows disabled Lab without retry or switch after a %s 404", async (mode) => {
  const { c, api } = setup();
  if (mode !== "initial") {
    await c.loadEngine();
    await c.setRsiSwitch(true);
    expect(c.state.rsiSwitch).toEqual({ kind: "ready", value: true });
  }
  const missing = new ApiError(404, "Not Found");
  if (mode === "put") {
    vi.spyOn(api, "putRsiSwitch").mockRejectedValueOnce(missing);
    await c.setRsiSwitch(false);
  } else {
    vi.spyOn(api, "rsiSwitch").mockRejectedValueOnce(missing);
    await c.loadEngine();
  }
  expect(c.state.rsiSwitch).toEqual({ kind: "unavailable" });
  setUiLanguage("en");
  const { box } = draw({ rsiSwitch: c.state.rsiSwitch });
  expect(box.textContent).toContain("Lab (auto-improvement) is disabled on this instance.");
  expect(box.querySelector("#rsi-enabled, [data-action=rsi-switch-reload]")).toBeNull();
});

describe("设置 · 改进建议静默收件箱 (permanent mute & 7-day cooldown)", () => {
  it("shows the muted classes, each with a button to hear of it again; none muted: nothing", () => {
    const { a, box } = draw({
      rsiSwitch: { kind: "ready", value: true },
      rsiInboxPref: {
        kind: "ready",
        value: {
          user_id: "u1",
          muted_classes: ["verbose_intro"],
          last_notified_at: "2026-12-21T10:00:00Z",
          cooldown_days: 7,
          in_cooldown: true,
          next_notify_at: "2026-12-28T10:00:00Z",
        },
      },
    });
    const chip = box.querySelector<HTMLElement>('[data-muted-class="verbose_intro"]')!;
    expect(chip.textContent).toContain("verbose_intro");
    const unmuteBtn = chip.querySelector<HTMLButtonElement>('button[data-action="rsi-unmute"]')!;
    expect(unmuteBtn).not.toBeNull();
    unmuteBtn.click();
    expect(a.unmuteRsiFailureClass).toHaveBeenCalledWith("verbose_intro");
    expect(draw({ rsiSwitch: { kind: "ready", value: true } }).box.querySelector('[data-role="rsi-inbox-muted-list"]')).toBeNull();
  });

  it("controller loads inbox preferences, mutes a class via API, updates state, and handles 404 lab-disabled", async () => {
    const { c, api, notices } = setup();
    await c.loadSetting("rsiInboxPref");
    expect(c.state.rsiInboxPref).toMatchObject({
      kind: "ready",
      value: { muted_classes: [], cooldown_days: 7, in_cooldown: false },
    });

    const ok = await c.muteRsiFailureClass("verbose_intro");
    expect(ok).toBe(true);
    expect(c.state.rsiInboxPref).toMatchObject({
      kind: "ready",
      value: { muted_classes: ["verbose_intro"] },
    });
    expect(notices[notices.length - 1]).toContain("verbose_intro");

    // 404 hides the inbox section cleanly when Lab is disabled
    vi.spyOn(api, "rsiInboxPreferences").mockRejectedValueOnce(new ApiError(404, "Not Found"));
    await c.loadSetting("rsiInboxPref");
    expect(c.state.rsiInboxPref).toEqual({ kind: "unavailable" });
    const { box } = draw({ rsiInboxPref: c.state.rsiInboxPref });
    expect(box.querySelector('[data-role="rsi-inbox-muted-list"]')).toBeNull();
  });

  it("clicking a muted chip's unmute button calls the unmute API, updates chips, and preserves remaining classes", async () => {
    const { c, api, notices } = setup();
    await c.loadSetting("rsiInboxPref");
    expect(await c.muteRsiFailureClass("cls_a")).toBe(true);
    expect(await c.muteRsiFailureClass("cls_b")).toBe(true);

    const actions = fakeActions();
    actions.unmuteRsiFailureClass = vi.fn((fc: string) => c.unmuteRsiFailureClass(fc));

    const box = document.createElement("div");
    document.body.append(box);
    const mounted = mountEngineSettings(box, {
      state: () => c.state,
      subscribe: (fn) => c.subscribe(fn),
      actions,
      load: () => undefined,
    });

    try {
      const chipNames = (): string[] =>
        [...box.querySelectorAll<HTMLElement>("[data-muted-class]")].map((el) => el.dataset.mutedClass ?? "");
      expect(chipNames()).toEqual(["cls_a", "cls_b"]);

      const removeA = box.querySelector<HTMLButtonElement>('[data-muted-class="cls_a"] button[data-action="rsi-unmute"]')!;
      expect(removeA).not.toBeNull();
      const unmuteSpy = vi.spyOn(api, "unmuteRsiFailureClass");

      removeA.click();
      await vi.waitFor(() => {
        expect(chipNames()).toEqual(["cls_b"]);
      });

      expect(unmuteSpy).toHaveBeenCalledWith("cls_a");
      expect(box.querySelector('[data-muted-class="cls_a"]')).toBeNull();
      expect(box.querySelector('[data-muted-class="cls_b"]')).not.toBeNull();
      expect(notices[notices.length - 1]).toContain("cls_a");

      // Refreshing from server still shows only cls_b
      await c.loadSetting("rsiInboxPref");
      expect(chipNames()).toEqual(["cls_b"]);
    } finally {
      mounted.dispose();
    }
  });

  it("preserves bot settings input text across s.busy transitions", () => {
    const listeners = new Set<() => void>();
    let cur: WikiState = {
      ...INITIAL_WIKI_STATE,
      conn: "online",
      configured: true,
      bot: { ...INITIAL_WIKI_STATE.bot, settings: { kind: "ready", value: structuredClone(DEFAULT_BOT_SETTINGS) } },
    };
    const emit = (patch: Partial<WikiState>): void => {
      cur = { ...cur, ...patch };
      for (const fn of listeners) fn();
    };
    const box = document.createElement("div");
    document.body.append(box);
    const mounted = mountEngineSettings(box, {
      state: () => cur,
      subscribe: (fn) => { listeners.add(fn); return () => listeners.delete(fn); },
      actions: fakeActions(),
      load: () => undefined,
    });
    try {
      const perDay = box.querySelector<HTMLInputElement>("#bot-perday")!;
      expect(perDay).not.toBeNull();
      perDay.focus();
      perDay.value = "99";
      emit({ busy: { what: "organize", abortable: true } });
      expect(box.querySelector("#bot-perday")).toBe(perDay);
      expect(perDay.value).toBe("99");
      expect(document.activeElement).toBe(perDay);
      emit({ busy: null });
      expect(box.querySelector("#bot-perday")).toBe(perDay);
      expect(perDay.value).toBe("99");
    } finally {
      mounted.dispose();
    }
  });
});
