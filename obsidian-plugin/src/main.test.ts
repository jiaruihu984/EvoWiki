import { setUiLanguage } from "./i18n";
import { HttpWikiClient } from "./wiki/api";
import { readFileSync } from "node:fs";
import { join } from "node:path";
import { type MarkdownPostProcessorContext, type MarkdownRenderChild, MarkdownView, Notice, TFile } from "obsidian";
import { afterEach, describe, expect, it, onTestFinished, vi } from "vitest";
import { clearEwNotices, ewNotices } from "../test/ew-notices";
import { EvoWikiClient } from "./api/client";
import { AssistantClient } from "./assistant/client";
import type { AssistantView } from "./assistant/assistant-view";
import type { ModelsOut } from "./assistant/types";
import { removeDomListeners } from "../test/obsidian-mock";
import { ApiError } from "./api/errors";
import type { ConnectionMonitor } from "./connection";
import type { AssistantController } from "./assistant/controller";
import { COPY } from "./copy";
import { InitialSetupModal } from "./initial-setup";
import EvoWikiPlugin, { flashBlock } from "./main";
import { WikiController } from "./wiki/controller";
import { CheckBlockHub } from "./wiki/check-block";
import { firstPage, setup, view } from "./wiki/controller-test-kit";
import { toWikiNoteInput } from "./wiki/note-input";
import { renderWikiNote } from "./wiki/note/format";
import type { WikiView } from "./wiki/wiki-view";
import { obsidianWikiHttp } from "./wiki/transport";
import { SETTINGS_FIXTURE, UsageClient } from "./wiki/usage";

it("exports the plugin class", () => {
  expect(typeof EvoWikiPlugin).toBe("function");
});

it("onunload disposes the account check and stops the connection monitor", () => {
  const p = new EvoWikiPlugin(...([] as unknown as ConstructorParameters<typeof EvoWikiPlugin>));
  const dispose = vi.fn(); const stop = vi.fn();
  const budgetSetup = new AbortController();
  Object.assign(p, { account: { dispose }, conn: { stop } });
  Object.assign(p.settingsSide, { budgetSetup });   // a budget setup still running (the settings part's)
  p.onunload();
  expect(dispose).toHaveBeenCalledTimes(1);
  expect(stop).toHaveBeenCalledTimes(1);
  expect(budgetSetup.signal.aborted).toBe(true);
});

it("the account check: GET /me on layout ready; an unknown user is registered once with Obsidian's language; a failed registration is a notice", async () => {
  const p = new EvoWikiPlugin(...([] as unknown as ConstructorParameters<typeof EvoWikiPlugin>));
  onTestFinished(() => p.unload());
  const onLayoutReady = vi.fn();
  Object.assign(p, {
    manifest: { id: "evowiki" }, loadData: () => Promise.resolve({ settings: { serverUrl: "http://x", userId: "robin" } }), saveData: () => Promise.resolve(),
    registerView: vi.fn(), addSettingTab: vi.fn(), addCommand: vi.fn(), registerEvent: vi.fn(), registerMarkdownCodeBlockProcessor: vi.fn(), registerMarkdownPostProcessor: vi.fn(), registerEditorExtension: vi.fn(),
    registerDomEvent: vi.fn(), registerInterval: vi.fn(), addRibbonIcon: vi.fn(),
    app: { workspace: { getLeavesOfType: () => [], iterateAllLeaves: () => undefined, on: () => ({}), onLayoutReady, getActiveFile: () => null, getActiveViewOfType: () => null },
      metadataCache: { on: () => ({}), resolvedLinks: {}, getFileCache: () => null }, vault: { on: () => ({}), getMarkdownFiles: () => [], getAbstractFileByPath: () => null } },
  });
  Object.assign(p.viewOpeners, { openWikiOnStart: vi.fn() });
  await p.onload();
  const resend = vi.spyOn((p as unknown as { assistant: { resendOffline(): Promise<void> } }).assistant,
    "resendOffline").mockResolvedValue();
  const me = vi.fn(() => Promise.reject(new ApiError(404, "unknown user")));
  const createUser = vi.fn(() => Promise.reject(new ApiError(422, "bad")));
  const checkServer = vi.fn(() => Promise.resolve(null));
  Object.assign((p as unknown as { client: object }).client, { me, createUser, checkServer });
  clearEwNotices();
  for (const c of onLayoutReady.mock.calls) (c[0] as () => void)();
  await vi.waitFor(() => expect(p.account.state.kind).toBe("error"));
  expect(me).toHaveBeenCalledOnce();
  expect(checkServer).toHaveBeenCalledOnce();
  expect(createUser.mock.calls).toEqual([[{ user_id: "robin", survey: { math: "none", ml: "none", dl: "none" }, lang: "en" }]]);
  expect(ewNotices()).toEqual([COPY.registerFailed("robin", "bad")]);
  // The connection probe is GET /me too (any HTTP answer = online).
  await (p as unknown as { conn: { retryNow(): Promise<void> } }).conn.retryNow();
  expect(me).toHaveBeenCalledTimes(2);
  expect(createUser).toHaveBeenCalledOnce();                  // a probe alone never registers again
  // 重新连接 / 重试: the failed check runs once more (one more registration attempt, one more notice).
  await p.settingsSide.reconnect();
  expect(createUser).toHaveBeenCalledTimes(2);
  expect(ewNotices()).toEqual([COPY.registerFailed("robin", "bad"), COPY.registerFailed("robin", "bad")]);
  expect(resend).not.toHaveBeenCalled();
  const client = (p as unknown as { client: object }).client;
  Object.assign(client, { me: () => Promise.resolve({ user_id: "robin", background: "beginner", condition: "main", lang: "en" }),
    checkServer: () => Promise.reject(new ApiError(409, "请升级插件", "protocol_mismatch")) });
  await p.account.init();
  expect(p.account.state.kind).toBe("error");
  expect(resend).not.toHaveBeenCalled();
  Object.assign(client, { checkServer: () => Promise.resolve(null) });
  const settings = vi.spyOn(UsageClient.prototype, "settings").mockResolvedValue(SETTINGS_FIXTURE);
  const language = vi.spyOn(HttpWikiClient.prototype, "getSettings").mockResolvedValue({ language: "en", review_per_day: 20, page_limit_usd: null });
  try {
    await p.account.init();
    expect(p.account.state.kind).toBe("ready");
    expect(resend).toHaveBeenCalledOnce();
  } finally { settings.mockRestore(); language.mockRestore(); }
});

it("the Bot pull: the window-focus refresh runs at most once per 30 s; the interval is not throttled", async () => {
  vi.useFakeTimers({ toFake: ["Date"] });
  try {
    vi.setSystemTime(new Date(2026, 9, 15, 9, 0, 0));
    const p = new EvoWikiPlugin(...([] as unknown as ConstructorParameters<typeof EvoWikiPlugin>));
    onTestFinished(() => p.unload());
    const dom: Record<string, () => void> = {};
    const tick: (() => void)[] = [];
    Object.assign(p, {
      manifest: { id: "evowiki" }, loadData: () => Promise.resolve(null), saveData: () => Promise.resolve(),
      registerView: vi.fn(), addSettingTab: vi.fn(), addCommand: vi.fn(), registerEvent: vi.fn(), registerMarkdownCodeBlockProcessor: vi.fn(), registerMarkdownPostProcessor: vi.fn(), registerEditorExtension: vi.fn(),
      registerDomEvent: (_t: unknown, name: string, fn: () => void) => { dom[name] = fn; },
      registerInterval: (id: number) => id,
      app: { workspace: { getLeavesOfType: () => [], iterateAllLeaves: () => undefined, on: () => ({}), onLayoutReady: vi.fn(), getActiveFile: () => null },
        metadataCache: { on: () => ({}), resolvedLinks: {}, getFileCache: () => null }, vault: { on: () => ({}), getMarkdownFiles: () => [], getAbstractFileByPath: () => null } },
    });
    const setInterval = vi.spyOn(window, "setInterval").mockImplementation(((f: () => void) => { tick.push(f); return 1; }) as never);
    await p.onload();
    setInterval.mockRestore();
    const refresh = vi.fn(() => Promise.resolve());
    const language = vi.fn(() => Promise.resolve());
    Object.assign(p, { wiki: { state: { catalog: { kind: "ready", value: { settings: { language: "zh" } } } },
      refreshToday: refresh, refreshAccountLanguage: language, refreshLocale: () => Promise.resolve(), canReportReading: () => false, dispose: vi.fn() }, wikiDemo: false });
    // A wizard language PUT updates global UI first; reconcile an already-loaded catalog too.
    setUiLanguage("zh"); language.mockClear(); setUiLanguage("en");
    expect(language).toHaveBeenCalledOnce(); setUiLanguage("zh"); language.mockClear();
    expect(dom.focus).toBeDefined();
    dom.focus!(); dom.focus!(); dom.focus!();
    expect(refresh).toHaveBeenCalledTimes(1);
    expect(language).toHaveBeenCalledTimes(3);
    vi.setSystemTime(new Date(2026, 9, 15, 9, 0, 29));
    dom.focus!();
    expect(refresh).toHaveBeenCalledTimes(1);
    tick[0]!(); tick[0]!();                       // the 5-minute interval is not throttled by it
    expect(refresh).toHaveBeenCalledTimes(3);
    vi.setSystemTime(new Date(2026, 9, 15, 9, 0, 31));
    dom.focus!();
    expect(refresh).toHaveBeenCalledTimes(4);
  } finally { vi.useRealTimers(); }
});

it("static: main.ts never calls openLinkText (it creates unresolved targets)", () => {
  expect(readFileSync(join(__dirname, "main.ts"), "utf8")).not.toMatch(/\.openLinkText\s*\(/);
});

it("static: no concept-era wiring is left in main.ts", () => {
  const src = readFileSync(join(__dirname, "main.ts"), "utf8");
  for (const gone of ["showLegacy", "SidebarController", "GraphController", "NoteService", "SessionManager", "open-sidebar", "open-graph", "open-wiki-demo"]) {
    expect(src, gone).not.toContain(gone);
  }
});

// ---- Personal wiki (obsidian-wiki-sidebar) ----

// Plugins a test does not unload would otherwise react to later tests' DOM events (selectionchange timers).
afterEach(() => { removeDomListeners(); });

describe("personal wiki wiring", () => {
  function loadRig(stored: unknown = null) {
    const p = new EvoWikiPlugin(...([] as unknown as ConstructorParameters<typeof EvoWikiPlugin>));
    onTestFinished(() => p.unload());
    const registerView = vi.fn(); const addCommand = vi.fn(); const removeCommand = vi.fn();
    Object.assign(p, {
      manifest: { id: "evowiki" }, loadData: () => Promise.resolve({ ...(stored as Record<string, unknown> ?? {}), bootstrapLanguage: "zh" }), saveData: () => Promise.resolve(),
      registerView, addSettingTab: vi.fn(), addCommand, removeCommand, registerEvent: vi.fn(), registerMarkdownCodeBlockProcessor: vi.fn(), registerMarkdownPostProcessor: vi.fn(), registerEditorExtension: vi.fn(),
      app: { workspace: { getLeavesOfType: () => [], iterateAllLeaves: () => undefined, on: vi.fn(() => ({})), onLayoutReady: vi.fn(), getActiveFile: () => null,
        getActiveViewOfType: () => null, getRightLeaf: () => ({ setViewState: vi.fn() }), revealLeaf: vi.fn() },
        metadataCache: { on: vi.fn(() => ({})), resolvedLinks: {}, getFileCache: () => null },
        vault: { on: vi.fn(() => ({})), getMarkdownFiles: () => [], getAbstractFileByPath: () => null } },
    });
    return { p, registerView, addCommand, removeCommand };
  }

  type WikiPriv = { wiki: { state: { demo: boolean }; dispose(): void } | null; wikiDemo: boolean; wikiHost: { wikiController(): unknown };
    viewOpeners: { openWiki(demo: boolean): Promise<void> }; noteBlocks: { openIfExists(p: string, at?: (text: string) => number | null): boolean } };

  it("updates the open composer pill after an assistant model change in settings", async () => {
    const { p, registerView } = loadRig({ settings: { serverUrl: "http://x", userId: "u" } });
    const modelList = [
      { id: "gemini/flash", name: "Flash", label: "Flash", provider: "gemini", provider_name: "Gemini", vision: true, supports_vision: true, priced: true, configured: true, available: true,
        reason: "", disabled_reason: null, levels: [{ reasoning: "low", name: "低" }], reasoning_levels: ["low"] },
      { id: "gemini/argon", name: "Argon", label: "Argon", provider: "gemini", provider_name: "Gemini", vision: true, supports_vision: true, priced: true, configured: true, available: true,
        reason: "", disabled_reason: null, levels: [{ reasoning: "default", name: "默认" }], reasoning_levels: ["default"] },
    ];
    const models: ModelsOut = { current: "gemini/flash", reasoning: "low", areas: [], models: modelList, by_provider: { gemini: modelList } };
    const list = vi.spyOn(AssistantClient.prototype, "listModels").mockResolvedValue(models);
    const post = vi.spyOn(AssistantClient.prototype, "pickModel").mockResolvedValue({ ...models, current: "gemini/argon", reasoning: "default" });
    onTestFinished(() => { list.mockRestore(); post.mockRestore(); });
    await p.onload();
    Object.assign(p.app.workspace, { offref: vi.fn() });
    Object.assign(p.app.metadataCache, { offref: vi.fn() });
    const mount = registerView.mock.calls.find(([type]) => type === "evowiki-assistant")![1] as (leaf: unknown) => AssistantView;
    const panel = mount({});
    await panel.onOpen();
    onTestFinished(() => panel.onClose());
    const pill = () => panel.contentEl.querySelector(".ew-mpick")?.textContent;
    await vi.waitFor(() => expect(pill()).toBe("Flash · 低"));

    const settings = p.modelClient()!;
    await settings.pickModel({ area: "assistant", model: "gemini/argon", reasoning: "default" });
    expect(pill()).toBe("Argon · 默认");
    post.mockResolvedValueOnce(models);
    await settings.pickModel({ area: "page", model: "gemini/flash", reasoning: "low" });
    expect(pill()).toBe("Argon · 默认");
  });

  it.each([
    { confirm: false, nextDraft: "", expected: "我要学机器学习" },
    { confirm: true, nextDraft: "", expected: "" },
    { confirm: true, nextDraft: "傅里叶变换", expected: "傅里叶变换" },
  ])("consumes the sidebar draft on goal creation (confirm=$confirm, next draft='$nextDraft')", async ({ confirm, nextDraft, expected }) => {
    const { p, registerView } = loadRig({ fixture: "demo" });
    await p.onload();
    const { assistant } = p as unknown as { assistant: AssistantController };
    const openLearn = vi.spyOn(p.viewOpeners, "openLearn").mockResolvedValue();
    const makeView = registerView.mock.calls.find(([type]) => type === "evowiki-wiki")![1] as (leaf: unknown) => WikiView;
    const sidebar = makeView({}), secondSidebar = makeView({});
    for (const view of [sidebar, secondSidebar]) Object.assign(view, { miniCloud: null, assistant: null });
    await sidebar.onOpen();
    const input = (view = sidebar): HTMLInputElement => view.contentEl.querySelector<HTMLInputElement>("[data-action=learn-topic]")!;
    const type = (text: string): void => { input().value = text; input().dispatchEvent(new Event("input")); };
    try {
      const goal = "我要学机器学习", background = "大二学生";
      type(goal);
      await secondSidebar.onOpen();
      sidebar.contentEl.querySelector<HTMLButtonElement>("[data-action=learn-start]")!.click();
      expect(openLearn).toHaveBeenCalledWith(goal, true);
      const started = assistant.startGoalChat(goal + "\n背景：" + background, { goal, background })!;
      await started.done;
      const pending = await assistant.pendingGoal();
      expect(pending).not.toBeNull();
      expect.soft(input().value).toBe(goal);
      if (nextDraft) type(nextDraft);
      if (confirm) await assistant.confirmAction(pending!.row.actionId);
      else await assistant.cancelAction(pending!.row.actionId);
      expect(input().value).toBe(expected);
      if (!nextDraft) expect(input(secondSidebar).value).toBe(expected);
    } finally {
      await secondSidebar.onClose();
      await sidebar.onClose();
      p.onunload();
    }
  });

  it("a failed page replaces stale writing frontmatter with a link to the page-writing model picker", async () => {
    const { p } = loadRig();
    await p.onload();
    const { api, c } = setup();
    await firstPage(c);
    const page = await api.getPage("p1");
    const open = vi.spyOn(api, "openPage").mockResolvedValue({ ...page, write: { state: "failed", draft: true, failure: "llm_failed", progress: null } });
    await c.followPage("p1");
    const organize = vi.spyOn(api, "organize");
    const containerEl = document.createElement("div");
    const preview = containerEl.appendChild(document.createElement("div"));
    preview.className = "markdown-preview-view";
    preview.appendChild(document.createElement("div")).className = "markdown-preview-sizer";
    const note = Object.assign(Object.create(MarkdownView.prototype) as MarkdownView, {
      file: { path: "EvoWiki/p1.md", basename: "p1" }, containerEl, getViewData: () => "",
    });
    const section = document.body.appendChild(document.createElement("section"));
    section.dataset.modelSettings = "";
    const picker = section.appendChild(document.createElement("select"));
    picker.dataset.area = "page";
    Object.assign(p.app.workspace, { getLeavesOfType: (t: string) => t === "markdown" ? [{ view: note }] : [{ view: { containerEl: document.body } }],
      revealLeaf: vi.fn().mockResolvedValue(undefined) });
    Object.assign(p.app.metadataCache, { getFileCache: () => ({ frontmatter: {
      evowiki_page_id: "p1", cssclasses: ["evowiki-page"], "evowiki-status": "writing",
    } }) });
    Object.assign(p, { wiki: c });
    const refresh = () => { p.workspaceEvents.refreshNoteHeaders(); };
    try {
      refresh();
      expect(containerEl.querySelector(".ew-spin")).toBeNull();
      containerEl.querySelector<HTMLButtonElement>("[data-action=model]")!.click();
      await vi.waitFor(() => expect(document.activeElement).toBe(picker));
      expect(organize).not.toHaveBeenCalled();
      open.mockResolvedValue(page);
      await c.followPage("p1");
      refresh();
      expect(containerEl.querySelector(".ew-note-write-progress")).toBeNull();
    } finally {
      Object.assign(p.app.workspace, { getLeavesOfType: () => [] });
      refresh();
      section.remove();
      c.dispose();
    }
  });

  it.each([
    { name: "real", stored: null, demo: false, blocked: true },
    { name: "demo", stored: null, demo: true, blocked: false },
    { name: "fixture", stored: { fixture: "demo" }, demo: false, blocked: false },
  ])("only the real wiki displays account errors ($name)", async ({ stored, demo, blocked }) => {
    const r = loadRig(stored);
    await r.p.onload();
    const account = { state: { kind: "error", message: "请先确认预算" }, subscribe: vi.fn(() => () => {}), dispose: vi.fn() };
    Object.assign(r.p, { account, wikiDemo: demo });
    const factory = r.registerView.mock.calls.find((call) => call[0] === "evowiki-wiki")![1] as
      (leaf: unknown) => { onOpen(): Promise<void>; onClose(): Promise<void>; contentEl: HTMLElement };
    const view = factory({});
    Object.assign(view, { miniCloud: null, assistant: null });
    await view.onOpen();
    expect(view.contentEl.querySelector("[data-role=account-status]")?.textContent ?? null)
      .toBe(blocked ? "请先确认预算 重试" : null);
    const slot = view.contentEl.querySelector(".ew-side")!.children[1] as HTMLElement;
    expect(slot.hidden).toBe(blocked);
    expect(account.subscribe).toHaveBeenCalledTimes(blocked ? 1 : 0);
    await view.onClose();
  });

  it("openWiki: switching real ↔ demo detaches the open wiki leaf and disposes the old controller; same mode reuses it", async () => {
    const r = loadRig();
    await r.p.onload();
    const leaves: { detach: ReturnType<typeof vi.fn>; setViewState: ReturnType<typeof vi.fn> }[] = [];
    const getLeavesOfType = vi.fn((t: string) => (t === "evowiki-wiki" ? leaves : []));
    const right = () => { const l = { detach: vi.fn(() => { leaves.splice(leaves.indexOf(l), 1); }),
      setViewState: vi.fn(() => { leaves.push(l); return Promise.resolve(); }) }; return l; };
    const getRightLeaf = vi.fn(right); const revealLeaf = vi.fn(() => Promise.resolve());
    Object.assign((r.p as unknown as { app: { workspace: object } }).app.workspace, { getLeavesOfType, getRightLeaf, revealLeaf });
    const priv = r.p as unknown as WikiPriv;

    await priv.viewOpeners.openWiki(true);
    expect(getRightLeaf).toHaveBeenCalledTimes(1);
    expect(leaves).toHaveLength(1);
    const first = leaves[0]!;
    expect(first.setViewState).toHaveBeenCalledWith({ type: "evowiki-wiki", active: true });
    // the view factory builds the controller lazily; emulate it
    const demoCtrl = (r.p.wikiHost.wikiController() as WikiPriv["wiki"])!;
    expect(demoCtrl.state.demo).toBe(true);
    const dispose = vi.spyOn(demoCtrl, "dispose");

    await priv.viewOpeners.openWiki(true); // same mode: reveal the existing leaf, keep the controller
    expect(getRightLeaf).toHaveBeenCalledTimes(1);
    expect(first.detach).not.toHaveBeenCalled();
    expect(priv.wiki).toBe(demoCtrl);
    expect(revealLeaf).toHaveBeenCalledTimes(2);

    await priv.viewOpeners.openWiki(false); // switch: close, dispose, reopen on the real client
    expect(first.detach).toHaveBeenCalledOnce();
    expect(dispose).toHaveBeenCalledOnce();
    expect(priv.wikiDemo).toBe(false);
    expect(leaves).toHaveLength(1);
    expect((r.p.wikiHost.wikiController() as WikiPriv["wiki"])!.state.demo).toBe(false);
  });

  it("registers the evowiki-check processor once; blocks follow the real wiki controller (never the demo) until unloaded", async () => {
    const r = loadRig();
    await r.p.onload();
    const reg = (r.p as unknown as { registerMarkdownCodeBlockProcessor: ReturnType<typeof vi.fn> }).registerMarkdownCodeBlockProcessor;
    expect(reg.mock.calls.map((c) => c[0] as unknown)).toEqual(["evowiki-check"]);
    const processor = reg.mock.calls[0]![1] as (src: string, el: HTMLElement, ctx: { sourcePath: string; addChild(c: unknown): void }) => void;
    const other = document.createElement("div");
    processor("page: p1\nsection: s5\n", other, { sourcePath: "EvoWiki (bob)/P.md", addChild: vi.fn() });
    expect(other.childElementCount).toBe(0);                      // another user's note: no block
    const el = document.createElement("div");
    const addChild = vi.fn();
    processor("page: p1\nsection: s5\n", el, { sourcePath: "EvoWiki/P.md", addChild });
    expect(el.textContent).toBe("在此处作答");
    expect(addChild).toHaveBeenCalledOnce();
    const child = addChild.mock.calls[0]![0] as { unload(): void };
    const priv = r.p as unknown as WikiPriv;
    r.p.wikiHost.wikiController(); // the real controller, no page open yet
    expect(el.textContent).toBe("在此处作答");
    priv.wiki!.dispose(); priv.wiki = null; priv.wikiDemo = true;
    priv.wikiHost.wikiController(); // the demo controller is never offered to note blocks
    expect(el.textContent).toBe("在此处作答");
    child.unload();
    priv.wiki!.dispose(); priv.wiki = null; priv.wikiDemo = false;
    priv.wikiHost.wikiController();
    expect(el.textContent).toBe("在此处作答"); // unloaded: no longer redrawn
  });

  /** Runs every onLayoutReady callback registered so far (startup plugin loading is over). */
  const layoutReady = (p: unknown) => {
    const fn = (p as { app: { workspace: { onLayoutReady: ReturnType<typeof vi.fn> } } }).app.workspace.onLayoutReady;
    for (const c of fn.mock.calls) (c[0] as () => void)();
  };

  function runningVault(stored?: unknown) {
    const { p } = loadRig(stored);
    const leaf = { setViewState: vi.fn(() => { leaves.push(leaf); }) };
    const leaves: (typeof leaf)[] = [];
    const getRightLeaf = vi.fn(() => leaf);
    const revealLeaf = vi.fn();
    Object.assign(p.app.workspace, {
      onLayoutReady: (callback: () => void) => callback(),
      getLeavesOfType: (type: string) => type === "evowiki-wiki" ? leaves : [],
      getRightLeaf, revealLeaf,
    });
    Object.assign(p.wikiHost, { wikiController: () => ({ setTab: vi.fn(), refreshToday: vi.fn() }) });
    return { p, leaf, leaves, getRightLeaf, revealLeaf };
  }

  it("enabling after vault trust opens first-run setup in the vault and one sidebar while setup is pending", async () => {
    const { p, leaf, revealLeaf } = runningVault();
    const trust = createDiv("modal-container");
    trust.append(createDiv("mod-trust-folder"));
    document.body.append(trust);
    const settings = { activeTab: null as { id: string } | null, close() { this.activeTab = null; } };
    const settingsDocument = document.implementation.createHTMLDocument();
    Object.assign(p.app, { setting: settings });
    const user = { user_id: "me", background: "beginner", condition: "main", lang: "zh" } as const;
    vi.spyOn(EvoWikiClient.prototype, "checkServer").mockResolvedValue(null);
    vi.spyOn(EvoWikiClient.prototype, "seen").mockResolvedValue();
    vi.spyOn(EvoWikiClient.prototype, "me").mockRejectedValueOnce(new ApiError(404, "unknown user")).mockResolvedValue(user);
    const create = vi.spyOn(EvoWikiClient.prototype, "createUser").mockResolvedValue(user);
    vi.spyOn(HttpWikiClient.prototype, "getSettings").mockResolvedValue({ language: "zh", review_per_day: 20, page_limit_usd: null });
    vi.spyOn(UsageClient.prototype, "settings").mockResolvedValue({ ...SETTINGS_FIXTURE, budget_confirmed: false });
    const dialogs: InitialSetupModal[] = [];
    vi.spyOn(InitialSetupModal.prototype, "open").mockImplementation(function (this: InitialSetupModal) {
      dialogs.push(this);
      (settings.activeTab ? settingsDocument : document).body.append(this.containerEl);
    });
    vi.useFakeTimers();
    try {
      await p.onload();
      // The trust button waits for all enabled plugins (including their CSS), opens Settings, then closes itself.
      await vi.advanceTimersByTimeAsync(1);
      settings.activeTab = { id: "community-plugins" };
      trust.remove();
      await vi.advanceTimersByTimeAsync(1);
      expect(create).toHaveBeenCalledOnce();
      expect(dialogs).toHaveLength(1);
      expect(settings.activeTab).toBeNull();
      expect(document.body.contains(dialogs[0]!.containerEl)).toBe(true);
      expect(revealLeaf.mock.calls).toEqual([[leaf]]);
      expect(p.account.state.kind).toBe("loading");
      dialogs[0]!.onClose();
      await vi.advanceTimersByTimeAsync(1);
      expect(p.account.state).toMatchObject({ kind: "ready", setupPending: true });
      expect(leaf.setViewState.mock.calls).toEqual([[{ type: "evowiki-wiki", active: false }]]);
      expect(revealLeaf).toHaveBeenCalledOnce();
    } finally {
      trust.remove(); dialogs[0]?.containerEl.remove();
      vi.useRealTimers(); vi.restoreAllMocks();
    }
  });

  it("re-enabling reuses the sidebar leaf Obsidian restores after onload returns", async () => {
    const { p, leaf, leaves, getRightLeaf, revealLeaf } = runningVault({ settings: { userId: "" } });
    const seen = vi.spyOn(EvoWikiClient.prototype, "seen").mockResolvedValue();
    vi.useFakeTimers();
    try {
      await p.onload();
      leaves.push(leaf);
      await vi.advanceTimersByTimeAsync(1);
      expect(revealLeaf.mock.calls).toEqual([[leaf]]);
      expect(getRightLeaf).not.toHaveBeenCalled();
      expect(leaf.setViewState).not.toHaveBeenCalled();
    } finally { seen.mockRestore(); vi.useRealTimers(); }
  });
  it("claims the first account's flat root before starting synchronization", async () => {
    const r = loadRig({ settings: { serverUrl: "http://x", userId: "me", notesFolder: "EvoWiki" } });
    await r.p.onload();
    clearEwNotices();
    layoutReady(r.p);
    await (r.p as unknown as { folderReady: Promise<void> }).folderReady;
    expect((r.p as unknown as { data: { noteFolders: Record<string, string> } }).data.noteFolders[JSON.stringify(["http://x", "me"])]).toBe("EvoWiki");
    expect(ewNotices()).toEqual([]);
    r.p.unload();
  });

  const regOf = (p: unknown) => (p as { registerMarkdownCodeBlockProcessor: ReturnType<typeof vi.fn> }).registerMarkdownCodeBlockProcessor;

  it("embedded-html: registered only once the layout is ready, so a user's plugin loaded at startup registers it first", async () => {
    const r = loadRig();
    await r.p.onload();
    expect(regOf(r.p).mock.calls.map((c) => c[0] as unknown)).toEqual(["evowiki-check"]);
    layoutReady(r.p);
    expect(regOf(r.p).mock.calls.map((c) => c[0] as unknown)).toEqual(["evowiki-check", "embedded-html", "evoui", "evowiki-image"]);
  });

  it("does not claim deferred languages after unloading or register them twice", async () => {
    const stopped = loadRig();
    await stopped.p.onload();
    stopped.p.unload();
    layoutReady(stopped.p);
    expect(regOf(stopped.p).mock.calls.map(([lang]) => lang as unknown)).toEqual(["evowiki-check"]);

    const active = loadRig();
    await active.p.onload();
    layoutReady(active.p);
    layoutReady(active.p);
    expect(regOf(active.p).mock.calls.map(([lang]) => lang as unknown)).toEqual(["evowiki-check", "embedded-html", "evoui", "evowiki-image"]);
  });

  it("embedded-html: already registered by another plugin → caught, one console.debug, no warning or Notice", async () => {
    const r = loadRig();
    const reg = vi.fn((lang: string) => { if (lang === "embedded-html") throw new Error("already registered"); });
    Object.assign(r.p, { registerMarkdownCodeBlockProcessor: reg });
    const info = vi.spyOn(console, "debug").mockImplementation(() => undefined);
    const warn = vi.spyOn(console, "warn").mockImplementation(() => undefined);
    const shown = ewNotices().length;
    await r.p.onload();
    expect(() => layoutReady(r.p)).not.toThrow();
    expect(reg.mock.calls.map((c) => c[0])).toEqual(["evowiki-check", "embedded-html", "evoui", "evowiki-image"]);
    expect(info).toHaveBeenCalledOnce();
    expect(warn).not.toHaveBeenCalled();
    expect(ewNotices().length).toBe(shown);
    info.mockRestore(); warn.mockRestore();
  });

  it("evoui: another plugin already has the language → caught, one console.debug, embedded-html still registered", async () => {
    const r = loadRig();
    const reg = vi.fn((lang: string) => { if (lang === "evoui") throw new Error("already registered"); });
    Object.assign(r.p, { registerMarkdownCodeBlockProcessor: reg });
    const info = vi.spyOn(console, "debug").mockImplementation(() => undefined);
    await r.p.onload();
    expect(() => layoutReady(r.p)).not.toThrow();
    expect(reg.mock.calls.map((c) => c[0])).toEqual(["evowiki-check", "embedded-html", "evoui", "evowiki-image"]);
    expect(info).toHaveBeenCalledOnce();
    info.mockRestore();
  });

  it.each(["embedded-html", "evoui", "evowiki-image"])(
    "%s: reports an unexpected registration failure and keeps registering the other processors",
    async (failedFence) => {
      const r = loadRig();
      const error = new TypeError(failedFence === "evoui" ? "API already registered but unavailable" : "host API unavailable");
      const reg = vi.fn((lang: string) => { if (lang === failedFence) throw error; });
      Object.assign(r.p, { registerMarkdownCodeBlockProcessor: reg });
      const warn = vi.spyOn(console, "warn").mockImplementation(() => undefined);
      const debug = vi.spyOn(console, "debug").mockImplementation(() => undefined);
      try {
        await r.p.onload();
        expect(() => layoutReady(r.p)).not.toThrow();
        expect(reg.mock.calls.map(([lang]) => lang)).toEqual(["evowiki-check", "embedded-html", "evoui", "evowiki-image"]);
        expect(warn).toHaveBeenCalledWith(expect.stringContaining(failedFence), error);
        expect(debug).not.toHaveBeenCalledWith(expect.stringContaining("drawn by another plugin"));
      } finally {
        warn.mockRestore();
        debug.mockRestore();
        r.p.unload();
      }
    },
  );

  it("embedded-html: the vault file (found ignoring case, like the fetch check) in a sandboxed iframe; 取回 only for the real, online wiki", async () => {
    const r = loadRig({ settings: { serverUrl: "http://x", userId: "me", notesFolder: "EvoWiki" } });
    const file = Object.assign(new TFile(), { path: "EvoWiki/Assets/A1.html", name: "A1.html" });  // differs in case from the block's src
    const tree = (files: TFile[]) => ({ children: [{ name: "EvoWiki", children: [{ name: "Assets", children: files }] }] });
    let exists = false;
    const on = vi.fn(() => ({}));
    Object.assign(r.p.app.workspace, { on });
    Object.assign(r.p.app, {
      vault: { on: vi.fn(() => ({})), getMarkdownFiles: () => [], getAbstractFileByPath: (p: string) => (exists && p === file.path ? file : null),
        getFiles: () => { throw new Error("no whole-vault scan"); }, getRoot: () => tree(exists ? [file] : []), cachedRead: vi.fn(() => Promise.resolve("<p>hi</p>")) } });
    await r.p.onload();
    layoutReady(r.p);
    const processor = regOf(r.p).mock.calls[1]![1] as (src: string, el: HTMLElement, ctx: { sourcePath: string; addChild(c: unknown): void }) => void;
    const mount = () => {
      const el = document.createElement("div");
      processor("type: embedded-html\nid: z-1\nsrc: assets/a1.html\ntitle: T\nheight: 400\n", el, { sourcePath: "EvoWiki/P.md", addChild: vi.fn() });
      return el;
    };
    const connection = vi.spyOn((r.p as unknown as { conn: ConnectionMonitor }).conn, "state", "get").mockReturnValue("online");
    const el = mount();
    await vi.waitFor(() => expect(el.querySelector("button.evowiki-embed-fetch")).not.toBeNull());
    expect(el.textContent).toContain("该交互内容尚未获取。");
    exists = true;
    (r.p.noteBlocks as unknown as { embedHub: { assetWritten(id: string): void } }).embedHub.assetWritten("a1"); // what the fetcher reports
    await vi.waitFor(() => expect(el.querySelector(".evowiki-evoui-run")).not.toBeNull());   // the server does not answer here
    expect(el.querySelector("iframe")).toBeNull();
    el.querySelector<HTMLButtonElement>(".evowiki-evoui-run")!.click();
    expect(el.querySelector("iframe")!.getAttribute("sandbox")).toBe("allow-scripts");
    expect(on.mock.calls.map((c) => (c as unknown as [string])[0])).toContain("css-change");
    exists = false;
    (r.p as unknown as WikiPriv).wikiDemo = true;
    const demo = mount();
    await vi.waitFor(() => expect(demo.textContent).toContain("该交互内容尚未获取。"));
    expect(demo.querySelector("button")).toBeNull();
    (r.p as unknown as WikiPriv).wikiDemo = false;
    connection.mockReturnValue("offline");
    const off = mount();
    await vi.waitFor(() => expect(off.textContent).toContain("该交互内容尚未获取。"));
    expect(off.querySelector("button")).toBeNull();
  });

  it("the wiki view's 重新连接 probes the connection (conn.retryNow) before the controller retry; the demo skips the probe", async () => {
    const r = loadRig();
    await r.p.onload();
    const factory = r.registerView.mock.calls.find((c) => c[0] === "evowiki-wiki")![1] as (leaf: unknown) => unknown;
    const order: string[] = [];
    const retryNow = vi.fn(() => { order.push("retryNow"); return Promise.resolve(); });
    Object.assign(r.p, { conn: { retryNow, state: "offline", track: <T>(p: Promise<T>) => p, onChange: () => () => undefined, stop: vi.fn() } });
    const view = factory({}) as { actions: { retryConnection(): void } };
    const ctrl = (r.p as unknown as { wiki: { retryConnection(): Promise<void> } }).wiki;
    const retry = vi.spyOn(ctrl, "retryConnection").mockImplementation(() => { order.push("controller"); return Promise.resolve(); });
    view.actions.retryConnection();
    await vi.waitFor(() => expect(retry).toHaveBeenCalledOnce());
    expect(order).toEqual(["retryNow", "controller"]);
    (r.p as unknown as WikiPriv).wikiDemo = true;
    view.actions.retryConnection();
    await vi.waitFor(() => expect(retry).toHaveBeenCalledTimes(2));
    expect(retryNow).toHaveBeenCalledOnce();
  });

  it("openIfExists opens only an existing TFile and says whether it did; an open tab of the note is brought forward", async () => {
    const p = new EvoWikiPlugin(...([] as unknown as ConstructorParameters<typeof EvoWikiPlugin>));
    const openFile = vi.fn(() => Promise.resolve()); const getLeaf = vi.fn(() => ({ openFile })); const openLinkText = vi.fn();
    const setActiveLeaf = vi.fn(), revealLeaf = vi.fn(() => Promise.resolve());
    const f = Object.assign(new TFile(), { path: "EvoWiki/Wiki/A.md", basename: "A" });
    let leaves: { view: MarkdownView }[] = [];
    Object.assign(p, { app: { workspace: { getLeaf, openLinkText, setActiveLeaf, revealLeaf, getActiveViewOfType: () => null,
      getLeavesOfType: (t: string) => (t === "markdown" ? leaves : []), getActiveFile: () => f },
      vault: { getAbstractFileByPath: (x: string) => (x === f.path ? f : x === "Dir" ? { path: "Dir" } : null) } } });
    const priv = p as unknown as WikiPriv;
    // getActiveFile() names the note (the last one shown) while another tab is in front: it is opened, not skipped
    expect(priv.noteBlocks.openIfExists("EvoWiki/Wiki/A.md")).toBe(true);
    expect(priv.noteBlocks.openIfExists("Gone.md")).toBe(false);
    expect(priv.noteBlocks.openIfExists("Dir")).toBe(false);
    expect(openFile.mock.calls).toEqual([[f, { active: true }]]);
    expect(getLeaf).toHaveBeenCalledWith(false);
    expect(openLinkText).not.toHaveBeenCalled();
    // the note open in a tab behind 学点新的: that tab is activated and revealed, nothing opened again
    const tab = { view: Object.assign(Object.create(MarkdownView.prototype) as MarkdownView, { file: f }) };
    leaves = [tab];
    expect(priv.noteBlocks.openIfExists("EvoWiki/Wiki/A.md")).toBe(true);
    expect(setActiveLeaf).toHaveBeenCalledWith(tab, { focus: true });
    expect(revealLeaf).toHaveBeenCalledWith(tab);
    expect(openFile).toHaveBeenCalledOnce();
    // an open that fails is said, never silent
    leaves = [];
    openFile.mockImplementationOnce(() => Promise.reject(new Error("x")));
    const warn = vi.spyOn(console, "warn").mockImplementation(() => {});
    expect(priv.noteBlocks.openIfExists("EvoWiki/Wiki/A.md")).toBe(true);
    await Promise.resolve(); await Promise.resolve();
    expect(warn).toHaveBeenCalled();
    expect(document.body.textContent).toContain("未能打开笔记「A」");
    warn.mockRestore();
  });

  it("openIfExists with a locator (本页 jump): reads the note, reuses its open tab and scrolls there; else opens it at the line", async () => {
    const p = new EvoWikiPlugin(...([] as unknown as ConstructorParameters<typeof EvoWikiPlugin>));
    const f = Object.assign(new TFile(), { path: "EvoWiki/A.md" });
    const openFile = vi.fn(() => Promise.resolve()); const getLeaf = vi.fn(() => ({ openFile }));
    const setActiveLeaf = vi.fn();
    /** A MarkdownView (instanceof holds) showing `file`, recording the ephemeral states set on it. */
    const mdView = (file: TFile): MarkdownView & { eStates: unknown[] } => {
      const eStates: unknown[] = [];
      return Object.assign(Object.create(MarkdownView.prototype) as MarkdownView,
        { file, eStates, setEphemeralState: (s: unknown) => { eStates.push(s); } });
    };
    const shown = mdView(f);
    const other = mdView(Object.assign(new TFile(), { path: "B.md" }));
    let leaves: { view: MarkdownView }[] = [{ view: other }, { view: shown }];
    const cachedRead = vi.fn(() => Promise.resolve(["a", "b", "TARGET", ""].join("\n")));
    Object.assign(p, { app: { workspace: { getLeaf, setActiveLeaf, getLeavesOfType: (t: string) => (t === "markdown" ? leaves : []),
      getActiveFile: () => f }, vault: { cachedRead, getAbstractFileByPath: (x: string) => (x === f.path ? f : null) } } });
    const priv = p as unknown as WikiPriv;
    const at = (text: string): number | null => { const i = text.split("\n").indexOf("TARGET"); return i < 0 ? null : i; };
    expect(priv.noteBlocks.openIfExists(f.path, at)).toBe(true);
    await vi.waitFor(() => expect(shown.eStates).toEqual([{ line: 2 }]));
    expect(setActiveLeaf).toHaveBeenCalledWith(leaves[1], { focus: true });
    expect(openFile).not.toHaveBeenCalled();
    expect(other.eStates).toEqual([]);
    leaves = [{ view: other }];
    expect(priv.noteBlocks.openIfExists(f.path, at)).toBe(true);
    await vi.waitFor(() => expect(openFile).toHaveBeenCalledWith(f, { active: true, eState: { line: 2 } }));
    expect(getLeaf).toHaveBeenCalledWith(false);
    expect(priv.noteBlocks.openIfExists(f.path, () => null)).toBe(true);
    await vi.waitFor(() => expect(openFile).toHaveBeenLastCalledWith(f, { active: true, eState: undefined }));
    expect(priv.noteBlocks.openIfExists("Gone.md", at)).toBe(false);
  });

  it("registers reading-view processors and the four editor extensions", async () => {
    const r = loadRig();
    await r.p.onload();
    const p = r.p as unknown as { registerMarkdownPostProcessor: ReturnType<typeof vi.fn>; registerEditorExtension: ReturnType<typeof vi.fn> };
    expect(p.registerMarkdownPostProcessor).toHaveBeenCalledTimes(8);
    expect(p.registerEditorExtension).toHaveBeenCalledTimes(4);
  });

  it("previews a rendered PDF link on hover through the processors registered by onload", async () => {
    const { c } = setup();
    await firstPage(c);
    const page = view(c).page;
    const section = page.sections.find((s) => s.role === "explain")!;
    const mark = "〔讲义 p.2｜12〕";
    const quote = "这段原文解释了标准差。";
    section.body = "参见" + mark;
    section.citations = [{ id: "cite", mark, passages: [{ source_id: "src", source_title: "讲义",
      page: 12, printed_page: "2", quote, has_locator: true, deleted: false }] }];
    page.sources = [{ id: "src", title: "讲义", current_title: "讲义", kind: "pdf", origin: "资料/讲义.pdf", deleted: false, page_offset: null }];
    const text = renderWikiNote(toWikiNoteInput(page, c.names)).markdown;
    const line = text.split("\n").findIndex((s) => s.includes("[[资料/讲义.pdf#page=12|讲义 p.2]]"));
    expect(line).toBeGreaterThan(0);

    const { p } = loadRig({ settings: { serverUrl: "http://localhost:8002", userId: "reader" } });
    const registered = vi.spyOn(p, "registerMarkdownPostProcessor");
    const image = vi.spyOn(obsidianWikiHttp, "request").mockResolvedValue({ status: 422, text: "" });
    const open = vi.spyOn(c, "openSourceAt").mockResolvedValue("opened");
    const children: MarkdownRenderChild[] = [];
    const root = document.createElement("div");
    const link = document.createElement("a");
    link.className = "internal-link"; link.dataset.href = "资料/讲义.pdf#page=12";
    link.href = link.dataset.href; link.textContent = "讲义 p.2";
    const paragraph = document.createElement("p"); paragraph.append("参见", link);
    root.className = "markdown-preview-section"; root.append(paragraph); document.body.append(root);
    const ctx: MarkdownPostProcessorContext = { sourcePath: "EvoWiki/概念.md", docId: "reading", frontmatter: null,
      getSectionInfo: () => ({ text, lineStart: line, lineEnd: line }), addChild: (child) => children.push(child) };
    try {
      await p.onload();
      Object.assign(p, { wiki: c });
      (p as unknown as { checkHub: CheckBlockHub<WikiController> }).checkHub.set(c);
      for (const [process] of registered.mock.calls) await process(root, ctx);

      link.dispatchEvent(new MouseEvent("mouseenter"));
      const card = await vi.waitFor(() => {
        const preview = document.querySelector<HTMLElement>(".evowiki-citation-preview");
        expect(preview?.querySelector("blockquote")?.textContent).toBe(quote);
        return preview!;
      });
      expect(image).toHaveBeenCalledWith({ method: "GET", binary: true, headers: { "X-EvoWiki-User": "reader" },
        url: `http://localhost:8002/wiki/pages/${page.page_id}/sections/${section.id}/citations/cite/passages/0/image` });
      expect(open).not.toHaveBeenCalled();
      card.querySelector("button")!.click();
      await vi.waitFor(() => expect(open).toHaveBeenCalledWith("src", 12));
      link.focus();
      expect(document.querySelector(".evowiki-citation-preview")).not.toBeNull();
      p.onunload();
      expect(document.querySelector(".evowiki-citation-preview")).toBeNull();
    } finally {
      children.forEach((child) => child.unload()); root.remove();
      image.mockRestore(); open.mockRestore(); registered.mockRestore();
    }
  });

  it("the wiki follows the active EvoWiki note: builds the real controller if needed, follows only real file changes, never the demo", async () => {
    const r = loadRig();
    const fm: Record<string, unknown> = {};
    Object.assign((r.p as unknown as { app: object }).app, { metadataCache: { on: vi.fn(() => ({})), resolvedLinks: {},
      getFileCache: (f: TFile) => ({ frontmatter: fm[f.path] }) } });
    await r.p.onload();
    const on = (r.p as unknown as { app: { workspace: { on: ReturnType<typeof vi.fn> } } }).app.workspace.on;
    const handler = (name: string) => on.mock.calls.find((c) => c[0] === name)![1] as (x: unknown) => void;
    const file = (path: string) => Object.assign(new TFile(), { path, extension: "md" });
    const a = file("EvoWiki/A.md"), b = file("EvoWiki/B.md"), out = file("Notes/C.md");
    fm[a.path] = { evowiki_page_id: "p2" }; fm[b.path] = { evowiki_page_id: "p3" }; fm[out.path] = { evowiki_page_id: "p4" };
    const leaf = (f: TFile) => ({ view: Object.assign(Object.create(MarkdownView.prototype) as object, { file: f }) });
    const follow = vi.spyOn(WikiController.prototype, "followPage").mockResolvedValue(undefined);
    const openPage = vi.spyOn(WikiController.prototype, "openWikiPage");
    const priv = r.p as unknown as WikiPriv;
    try {
      handler("file-open")(out); // not a wiki note: no controller is built for it
      expect(priv.wiki).toBeNull();
      handler("file-open")(a); // a wiki note: the real controller is built and follows
      expect(priv.wiki).not.toBeNull();
      expect(priv.wiki!.state.demo).toBe(false);
      expect(follow.mock.calls).toEqual([["p2"]]);
      handler("active-leaf-change")(leaf(a)); // the same note again (refocus): nothing
      handler("active-leaf-change")({ view: {} }); // not a Markdown view
      expect(follow).toHaveBeenCalledOnce();
      handler("active-leaf-change")(leaf(b)); // a tab switch to another wiki note
      handler("file-open")(b); // the same switch reported twice: once
      expect(follow.mock.calls).toEqual([["p2"], ["p3"]]);
      handler("file-open")(out);
      handler("file-open")(a); // back to A after another note: follows again
      expect(follow.mock.calls).toEqual([["p2"], ["p3"], ["p2"]]);
      expect(openPage).not.toHaveBeenCalled(); // never the note-opening path
      priv.wiki!.dispose(); priv.wiki = null; priv.wikiDemo = true;
      handler("file-open")(b); // demo mode: never follows, nothing is built
      expect(priv.wiki).toBeNull();
      expect(follow).toHaveBeenCalledTimes(3);
    } finally {
      follow.mockRestore(); openPage.mockRestore();
      r.p.unload();
    }
  });

  /** loadRig plus wiki notes with frontmatter and the workspace event handlers (follow tests). */
  async function followRig() {
    const r = loadRig();
    const fm: Record<string, unknown> = {};
    const leaves: { detach: ReturnType<typeof vi.fn> }[] = [];
    Object.assign((r.p as unknown as { app: object }).app, { metadataCache: { on: vi.fn(() => ({})), resolvedLinks: {},
      getFileCache: (f: TFile) => ({ frontmatter: fm[f.path] }) } });
    await r.p.onload();
    const ws = (r.p as unknown as { app: { workspace: Record<string, unknown> & { on: ReturnType<typeof vi.fn> } } }).app.workspace;
    Object.assign(ws, {
      getLeavesOfType: vi.fn((t: string) => (t === "evowiki-wiki" ? leaves : [])),
      getRightLeaf: vi.fn(() => { const l = { detach: vi.fn(() => { leaves.splice(leaves.indexOf(l), 1); }),
        setViewState: vi.fn(() => { leaves.push(l); return Promise.resolve(); }) }; return l; }),
      revealLeaf: vi.fn(() => Promise.resolve()),
    });
    const handler = (name: string) => ws.on.mock.calls.find((c) => c[0] === name)![1] as (x: unknown) => void;
    const file = (path: string, pageId: string | null) => {
      const f = Object.assign(new TFile(), { path, extension: "md" });
      fm[path] = pageId === null ? {} : { evowiki_page_id: pageId };
      return f;
    };
    const leaf = (f: TFile) => ({ view: Object.assign(Object.create(MarkdownView.prototype) as object, { file: f }) });
    const priv = r.p as unknown as { wiki: WikiController | null; wikiDemo: boolean; viewOpeners: { openWiki(demo: boolean): Promise<void> };
      wikiHost: { wikiController(): WikiController } };
    /** The controller's own state setter (private): what a write sets while it runs. */
    const setState = (c: WikiController, patch: object) => (c as unknown as { set(p: object): void }).set(patch);
    const busy = (on: boolean) => setState(priv.wiki!, { busy: on ? { what: "prefs", abortable: false } : null });
    return { r, handler, file, leaf, priv, busy, leaves, setState };
  }

  it("tab rules (app.js boot / openTab): on start the sidebar opens on 今天 without focus; another Markdown note → 助手; 参数 only by click", async () => {
    const { r, handler, file, leaf, priv, leaves } = await followRig();
    const ws = (r.p as unknown as { app: { workspace: Record<string, unknown> } }).app.workspace;
    const a = file("Notes/A.md", null), b = file("Notes/B.md", null);
    const noteLeaf = leaf(a);
    Object.assign(noteLeaf.view, { leaf: noteLeaf, editor: { getSelection: () => "" } });
    const setActiveLeaf = vi.fn();
    let activeView: object = noteLeaf.view;
    Object.assign(ws, { getActiveViewOfType: () => activeView, setActiveLeaf, activeLeaf: noteLeaf,
      revealLeaf: (sideLeaf: unknown) => { activeView = { leaf: sideLeaf }; return Promise.resolve(); } });
    handler("file-open")(a);                       // layout restore before start-up is over: nothing
    layoutReady(r.p);
    await vi.waitFor(() => expect(leaves).toHaveLength(1));
    const set = (leaves[0] as unknown as { setViewState: ReturnType<typeof vi.fn> }).setViewState;
    expect(set).toHaveBeenCalledWith({ type: "evowiki-wiki", active: false });
    expect(setActiveLeaf).toHaveBeenCalledWith(noteLeaf, { focus: true });
    expect(priv.wiki!.state.tab).toBe("today");
    handler("active-leaf-change")(noteLeaf);       // focus back to the same note: stays on 今天
    expect(priv.wiki!.state.tab).toBe("today");
    priv.wiki!.setTab("engine");
    handler("file-open")(b);                       // another note: 助手
    expect(priv.wiki!.state.tab).toBe("assistant");
  });

  it("a wiki note opened while a write runs is followed once the write ends (I4)", async () => {
    const { handler, file, leaf, busy } = await followRig();
    const a = file("EvoWiki/A.md", "p2"), b = file("EvoWiki/B.md", "p3"), c = file("EvoWiki/C.md", "p4");
    const out = file("Notes/X.md", null);
    const follow = vi.spyOn(WikiController.prototype, "followPage").mockResolvedValue(undefined);
    try {
      handler("file-open")(a);
      expect(follow.mock.calls).toEqual([["p2"]]);
      busy(true);                                   // e.g. 重新组织这一页 is running
      handler("active-leaf-change")(leaf(b));       // switched to B meanwhile: not followed yet
      handler("file-open")(b);
      expect(follow).toHaveBeenCalledOnce();
      busy(false);                                  // the write ends: B is followed now, once
      expect(follow.mock.calls).toEqual([["p2"], ["p3"]]);
      handler("active-leaf-change")(leaf(b));       // B again: already followed
      busy(true); busy(false);
      expect(follow).toHaveBeenCalledTimes(2);
      // A wiki note left for another note before the write ends is not followed afterwards.
      busy(true);
      handler("file-open")(c);
      handler("file-open")(out);
      busy(false);
      expect(follow).toHaveBeenCalledTimes(2);
    } finally {
      follow.mockRestore();
    }
  });

  it("the hand edit's leave trigger: leaving an EvoWiki note checks it 2 s later; coming back first cancels; never the demo", async () => {
    const { handler, file, leaf, priv } = await followRig();
    const a = file("EvoWiki/A.md", "p2"), b = file("EvoWiki/B.md", "p3"), out = file("Notes/C.md", null);
    const follow = vi.spyOn(WikiController.prototype, "followPage").mockResolvedValue(undefined);
    const left = vi.spyOn(WikiController.prototype, "noteLeft").mockResolvedValue(undefined);
    vi.useFakeTimers();
    try {
      handler("file-open")(a);
      handler("active-leaf-change")(leaf(a));          // the same note again (refocus): no leave
      handler("file-open")(out);                       // left A
      vi.advanceTimersByTime(1999);
      expect(left).not.toHaveBeenCalled();
      vi.advanceTimersByTime(1);
      expect(left.mock.calls).toEqual([["EvoWiki/A.md", "p2"]]);
      handler("file-open")(b);                         // a plain note left: nothing due
      handler("file-open")(a);                         // left B …
      vi.advanceTimersByTime(1000);
      handler("file-open")(b);                         // … and back to B within 2 s: canceled (A is now due)
      vi.advanceTimersByTime(2000);
      expect(left.mock.calls).toEqual([["EvoWiki/A.md", "p2"], ["EvoWiki/A.md", "p2"]]);
      priv.wikiDemo = true;
      handler("file-open")(out);                       // left B in demo mode: nothing sent
      vi.advanceTimersByTime(2000);
      expect(left).toHaveBeenCalledTimes(2);
      priv.wikiDemo = false;
      handler("file-open")(a);
      handler("file-open")(out);                       // a pending leave is canceled on unload
      (priv as unknown as { onunload(): void }).onunload();
      vi.advanceTimersByTime(5000);
      expect(left).toHaveBeenCalledTimes(2);
    } finally {
      vi.useRealTimers();
      follow.mockRestore(); left.mockRestore();
    }
  });

  it("an identity change drops a leave report still due (never sent to the new server / user)", async () => {
    const { handler, file, priv } = await followRig();
    const a = file("EvoWiki/A.md", "p2"), out = file("Notes/C.md", null);
    const follow = vi.spyOn(WikiController.prototype, "followPage").mockResolvedValue(undefined);
    const left = vi.spyOn(WikiController.prototype, "noteLeft").mockResolvedValue(undefined);
    vi.useFakeTimers();
    try {
      handler("file-open")(a);
      handler("file-open")(out);                       // left A: a report is due in 2 s
      (priv as unknown as { wikiHost: { resetWiki(): void } }).wikiHost.resetWiki(); // new server / user id
      vi.advanceTimersByTime(5000);
      expect(left).not.toHaveBeenCalled();
      handler("file-open")(a);
      (priv as unknown as { wikiHost: { resetWiki(): void } }).wikiHost.resetWiki(); // while in A: the watched note is forgotten too
      handler("file-open")(out);
      vi.advanceTimersByTime(5000);
      expect(left).not.toHaveBeenCalled();
    } finally {
      vi.useRealTimers();
      follow.mockRestore(); left.mockRestore();
    }
  });

  it("a wiki note opened while the demo is open is followed when 打开个人 Wiki leaves the demo", async () => {
    const { handler, file, priv } = await followRig();
    const a = file("EvoWiki/A.md", "p2");
    const follow = vi.spyOn(WikiController.prototype, "followPage").mockResolvedValue(undefined);
    try {
      await priv.viewOpeners.openWiki(true);
      priv.wikiHost.wikiController();                       // the view factory builds the demo controller
      handler("file-open")(a);
      expect(follow).not.toHaveBeenCalled();
      await priv.viewOpeners.openWiki(false);
      expect(priv.wikiDemo).toBe(false);
      expect(follow.mock.calls).toEqual([["p2"]]);
      expect(priv.wiki!.state.demo).toBe(false);
      handler("file-open")(a);                     // the same note again: already followed
      expect(follow).toHaveBeenCalledOnce();
    } finally {
      follow.mockRestore();
    }
  });

  it("closing the demo wiki's view leaves demo mode; closing the real one changes nothing", async () => {
    const { r, handler, file, leaf, priv } = await followRig();
    const factory = r.registerView.mock.calls.find((c) => c[0] === "evowiki-wiki")![1] as (l: unknown) => { onClose(): Promise<void> };
    const a = file("EvoWiki/A.md", "p2");
    const follow = vi.spyOn(WikiController.prototype, "followPage").mockResolvedValue(undefined);
    try {
      priv.wikiDemo = true;
      const demoView = factory({});
      const demo = priv.wiki!;
      expect(demo.state.demo).toBe(true);
      const dispose = vi.spyOn(demo, "dispose");
      handler("file-open")(a);                     // demo: not followed
      await demoView.onClose();
      expect(dispose).toHaveBeenCalledOnce();
      expect(priv.wiki).toBeNull();
      expect(priv.wikiDemo).toBe(false);
      expect(r.p.reviewLimitHost().state().demo).toBe(false); // the settings row now uses the real wiki
      handler("active-leaf-change")(leaf(a));      // back in the note: followed on the real wiki
      expect(follow.mock.calls).toEqual([["p2"]]);
      const real = priv.wiki!;
      await factory({}).onClose();
      expect(priv.wiki).toBe(real);
    } finally {
      follow.mockRestore();
    }
  });

  it("a new server / user id drops the wiki controller, so the settings rows never show or save the old user's data (I1)", async () => {
    const { r, priv, leaves, setState } = await followRig();
    const accountInit = vi.fn(() => Promise.resolve());
    Object.assign(r.p, { account: { state: { kind: "loading" }, init: accountInit, dispose: vi.fn() } });
    await priv.viewOpeners.openWiki(false);
    const old = priv.wikiHost.wikiController();
    setState(old, { catalog: { kind: "ready", catalog: { pages: [], settings: { review_per_day: 7, page_limit_usd: null, language: "zh" } } } });
    const dispose = vi.spyOn(old, "dispose");
    const load = vi.spyOn(WikiController.prototype, "loadSettingsCatalog").mockResolvedValue(undefined);
    const oldTeach = r.p.teachHost();
    try {
      expect(leaves).toHaveLength(1);
      const oldLeaf = leaves[0];
      await r.p.updateSettings({ userId: "bob" });
      expect(leaves).not.toContain(oldLeaf);       // the wiki leaf (bound to the old controller) is closed
      expect(accountInit).toHaveBeenCalledOnce();  // GET /me again, for bob
      expect(dispose).toHaveBeenCalledOnce();
      expect(priv.wiki).not.toBe(old);
      const review = r.p.reviewLimitHost();
      expect(review.state().catalog.kind).toBe("idle"); // not the old user's settings
      review.load();
      expect(load).toHaveBeenCalledOnce();         // read again, for bob
      const fresh = priv.wiki!;
      expect(fresh).not.toBe(old);
      // 讲解方式: the section's next draw talks to the new controller's client, never the old one's.
      const teach = r.p.teachHost();
      expect(teach.api).toBe(fresh.teachPort().api);
      expect(teach.api).not.toBe(oldTeach.api);
    } finally {
      load.mockRestore();
    }
  });

  it("the reading assistant's pageEdited (an accepted 加入页面) goes to the real wiki controller; the demo does nothing", async () => {
    const r = loadRig();
    await r.p.onload();
    const priv = r.p as unknown as Omit<WikiPriv, "wikiHost"> & { assistant: { deps: { pageEdited?: (pageId: string, applied: string[]) => void } };
      wikiHost: { wikiController(): { pageEditedElsewhere(pageId: string): Promise<void> } } };
    const hook = priv.assistant.deps.pageEdited;
    expect(hook).toBeTypeOf("function");
    // no wiki view opened yet: the real controller is built on first use
    expect(priv.wiki).toBeNull();
    hook!("p1", ["s1"]); // unconfigured settings: the controller sends nothing
    expect(priv.wiki).not.toBeNull();
    const real = priv.wikiHost.wikiController();
    expect(real).toBe(priv.wiki);
    expect(priv.wikiDemo).toBe(false);
    const edited = vi.spyOn(real, "pageEditedElsewhere").mockResolvedValue(undefined);
    hook!("p2", ["s2"]);
    expect(edited.mock.calls).toEqual([["p2"]]);
    // demo wiki: nothing is called and no controller is built or replaced
    priv.wiki = null;
    priv.wikiDemo = true;
    hook!("p3", []);
    expect(priv.wiki).toBeNull();
    expect(edited).toHaveBeenCalledOnce();
  });

  it("onunload disposes the wiki controller when there is one", () => {
    const p = new EvoWikiPlugin(...([] as unknown as ConstructorParameters<typeof EvoWikiPlugin>));
    const wikiDispose = vi.fn();
    Object.assign(p, { account: { dispose: vi.fn() }, conn: { stop: vi.fn() },
      wiki: { dispose: wikiDispose, canReportReading: () => false } });
    p.onunload();
    expect(wikiDispose).toHaveBeenCalledOnce();
  });
});

describe("the file menu: no 设为 EvoWiki 样板页 and no 交给 EvoWiki (both are said in the assistant)", () => {
  async function rig() {
    const p = new EvoWikiPlugin(...([] as unknown as ConstructorParameters<typeof EvoWikiPlugin>));
    onTestFinished(() => p.unload());
    const on = vi.fn((_name: string, _fn: unknown) => ({}));
    const cachedRead = vi.fn((f: TFile) => Promise.resolve(f.path === "Notes/写法.md" ? "---\na: 1\n---\n先举例。" : "OTHER"));
    const addCommand = vi.fn();
    Object.assign(p, {
      manifest: { id: "evowiki" }, loadData: () => Promise.resolve(null), saveData: () => Promise.resolve(),
      registerView: vi.fn(), addSettingTab: vi.fn(), addCommand, registerEvent: vi.fn(), registerMarkdownCodeBlockProcessor: vi.fn(),
      registerMarkdownPostProcessor: vi.fn(), registerEditorExtension: vi.fn(),
      app: { workspace: { getLeavesOfType: () => [], iterateAllLeaves: () => undefined, on, onLayoutReady: vi.fn(), getActiveFile: () => null },
        metadataCache: { on: vi.fn(() => ({})), resolvedLinks: {}, getFileCache: () => null },
        vault: { on: vi.fn(() => ({})), getMarkdownFiles: () => [], cachedRead, getAbstractFileByPath: () => null } },
    });
    await p.onload();
    const handlers = on.mock.calls.filter((c) => c[0] === "file-menu").map((c) => c[1] as (m: unknown, f: unknown) => void);
    const menuFor = (f: unknown) => {
      const items: { title: string; click: (() => void) | null }[] = [];
      const menu = { addItem: (cb: (i: object) => void) => {
        const it = { title: "", click: null as (() => void) | null };
        const api = { setTitle: (t: string) => { it.title = t; return api; }, setIcon: () => api,
          onClick: (fn: () => void) => { it.click = fn; return api; } };
        cb(api); items.push(it);
      } };
      for (const h of handlers) h(menu, f);
      return items;
    };
    const file = (path: string, extension = "md") =>
      Object.assign(new TFile(), { path, extension, basename: path.split("/").pop()!.replace(/\.[^.]*$/, "") });
    return { p, menuFor, file, cachedRead, addCommand };
  }

  it("no EvoWiki entry for a note or a material file; nothing is read; no concept-era command", async () => {
    const { menuFor, file, cachedRead, addCommand } = await rig();
    expect(menuFor(file("Notes/写法.md"))).toEqual([]);
    expect(menuFor(file("资料/讲义.pdf", "pdf"))).toEqual([]);
    expect(cachedRead).not.toHaveBeenCalled();
    expect(addCommand.mock.calls.map((c) => (c[0] as { id: string }).id)).not.toContain("open-sidebar");
  });
});

it("a data.json that cannot be read stops onload: no default server, nothing saved, a notice that stays", async () => {
  const p = new EvoWikiPlugin({} as never, {} as never);
  const saveData = vi.fn();
  const registerView = vi.fn();
  Object.assign(p, { manifest: { id: "evowiki", dir: ".obsidian/plugins/evowiki" }, saveData,
    loadData: () => Promise.reject(new SyntaxError("broken")), registerView });
  vi.spyOn(console, "error").mockImplementation(() => undefined);
  await p.onload();
  expect((Notice as unknown as { last: { duration?: number } }).last.duration).toBe(0);
  expect(registerView).not.toHaveBeenCalled();
  expect(saveData).not.toHaveBeenCalled();
  expect(() => p.onunload()).not.toThrow();
});

describe("查看详情 on a component", () => {
  it("flashBlock pulses the block's container once and clears itself", () => {
    vi.useFakeTimers();
    try {
      const box = document.createElement("div");
      flashBlock(box);
      expect(box.classList.contains("evowiki-block-flash")).toBe(true);
      vi.advanceTimersByTime(1900);
      expect(box.classList.contains("evowiki-block-flash")).toBe(false);
    } finally { vi.useRealTimers(); }
  });
});
