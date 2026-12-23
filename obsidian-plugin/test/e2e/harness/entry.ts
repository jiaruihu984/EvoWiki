/**
 * The real-Chromium e2e harness (test/e2e/README.md): the plugin's own modules, bundled by esbuild with `obsidian` = the
 * Vitest mock (test/obsidian-mock.ts, `vitest` = vitest-shim.ts) and mounted into index.html under the assembled styles.css
 * and an Obsidian-like theme (obsidian-theme.css). Nothing here talks to a server: the wiki runs on FakeWikiApi, the model
 * and provider ports are in-memory, and Playwright blocks every request that is not the harness's own.
 *
 * The page script (test/e2e/*.py) drives it through `window.e2e`.
 */
import "../../obsidian-dom";
import type { MarkdownPostProcessorContext, MarkdownRenderChild } from "obsidian";
import { applyCssLabels } from "../../../src/i18n/css-labels";
import { setUiLanguage, type UiLanguage } from "../../../src/i18n";
import { hostTheme, openHtmlFrame, themeStyle } from "../../../src/wiki/evoui/html-frame";
import { firstPage, setup } from "../../../src/wiki/controller-test-kit";
import { NameBook } from "../../../src/wiki/names";
import { toWikiNoteInput } from "../../../src/wiki/note-input";
import { renderWikiNote } from "../../../src/wiki/note/format";
import { readingPostProcessor, type ReadingHub } from "../../../src/wiki/reading/post-processor";
import type { LectureBeat } from "../../../src/wiki/schema";
import type { WikiState } from "../../../src/wiki/state";
import { wikiActions } from "../../../src/wiki/wiring";
import { renderEngine } from "../../../src/wiki/render-engine";
import { DEFAULT_SETTINGS, type EvoWikiSettings } from "../../../src/settings";
import { EvoWikiSettingTab } from "../../../src/settings-tab";
import type { SettingsHost } from "../../../src/settings-view";
import type EvoWikiPlugin from "../../../src/main";
import type { App } from "obsidian";
import { DemoUsageClient } from "../../../src/wiki/fixtures-demo";
import type { ModelIn, ModelsOut } from "../../../src/generated/assistant";
import type { ModelPort } from "../../../src/assistant/client";
import type { ProviderKeyIn, ProviderKeyOut, ProviderKeyPort } from "../../../src/setup-service";

applyCssLabels(document);

const stage = (): HTMLElement => document.getElementById("stage")!;
const div = (cls: string): HTMLDivElement => { const d = document.createElement("div"); d.className = cls; return d; };
const tick = (ms = 0): Promise<void> => new Promise((r) => setTimeout(r, ms));

function setTheme(dark: boolean): void {
  document.body.classList.toggle("theme-dark", dark);
  document.body.classList.toggle("theme-light", !dark);
}
function setLang(lang: UiLanguage): void { setUiLanguage(lang); }

/** An Obsidian reading view of a wiki note: `.workspace-leaf > .markdown-preview-view.evowiki-page > .markdown-preview-sizer`. */
function readingView(): { view: HTMLElement; sizer: HTMLElement } {
  const leaf = div("workspace-leaf mod-active");
  const view = div("markdown-preview-view markdown-rendered evowiki-page");
  const sizer = div("markdown-preview-sizer markdown-preview-section");
  view.append(sizer); leaf.append(view);
  stage().replaceChildren(leaf);
  return { view, sizer };
}

// ---- 1. a library component (html-frame.ts, the `html` form of an embed block) ----

interface FrameRun { heights: number[]; navigated: boolean; stop: (() => void) | null }
const frameRun: FrameRun = { heights: [], navigated: false, stop: null };
addEventListener("message", (e: MessageEvent) => {
  const d = e.data as { evowikiFrameHeight?: unknown } | null;
  if (d !== null && typeof d === "object" && typeof d.evowikiFrameHeight === "number") frameRun.heights.push(d.evowikiFrameHeight);
});

/** Mounts one component as evoui-block.ts mountHtml does: `.evowiki-embed` in the note, its frame from openHtmlFrame. */
function mountComponent(o: { html: string; title: string; height: number }): void {
  frameRun.stop?.();
  frameRun.heights = []; frameRun.navigated = false;
  const { sizer } = readingView();
  const holder = div("");
  const root = div("evowiki-embed");
  holder.append(root); sizer.append(holder);
  const t = hostTheme(root);
  frameRun.stop = openHtmlFrame({ root, path: `e2e/${o.title}`, title: o.title, height: o.height, html: o.html,
    theme: themeStyle((name) => t.read(name), t.dark, t.rgb), onItem: () => undefined, onNavigated: () => { frameRun.navigated = true; } });
}

// ---- 2. lecture overlay + 要点 on the real reading post-processor (as src/wiki/reading/reading.test.ts drives it) ----

const SUMMARY = "**一句话总结**：速度描述位置随时间变化的快慢，瞬时速度是平均速度在时间间隔趋于零时的极限。";
const FILLER = (n: number): string => `第 ${String(n)} 段补充说明：这一段讲的是例子和背景，帮助理解上面的结论，但不是要点本身。为了让页面足够长，这里多写几句话，让讲课时需要滚动才能看到后面的内容。`;
const PARAGRAPHS = [FILLER(1), FILLER(2), FILLER(3), FILLER(4), FILLER(5), FILLER(6), SUMMARY, FILLER(7), FILLER(8),
  "另一个关键结论：加速度是速度随时间的变化率。", FILLER(9), FILLER(10), FILLER(11), FILLER(12)];

/** The reading view's Markdown, enough for these paragraphs: `**bold**` → <strong>, one <p> per block. */
function renderParagraph(md: string): HTMLElement {
  const block = document.createElement("div"), p = document.createElement("p");
  let at = 0;
  for (const m of md.matchAll(/\*\*([^*]+)\*\*/g)) {
    p.append(md.slice(at, m.index));
    const b = document.createElement("strong"); b.textContent = m[1]!; p.append(b);
    at = m.index + m[0].length;
  }
  p.append(md.slice(at)); block.append(p);
  return block;
}

interface LectureRun { root: HTMLElement; view: HTMLElement; blocks: HTMLElement[]; children: MarkdownRenderChild[] }
let lectureRun: LectureRun | null = null;

async function mountLecture(): Promise<void> {
  for (const c of lectureRun?.children ?? []) c.unload();
  const s = setup(); await firstPage(s.c);
  if (s.c.state.page.kind !== "open") throw new Error("no page");
  const original = s.c.state.page.page;
  const keys = [{ id: "k-summary", quote: SUMMARY, occurrence: 0 }, { id: "k-accel", quote: PARAGRAPHS[9]!, occurrence: 0 }];
  const beats: LectureBeat[] = [
    { section: "s", say: "先想一想：车开得快，说的到底是什么？", board: "", point: "" },
    ...PARAGRAPHS.slice(0, 6).map((board) => ({ section: "s", say: "写下来。", board, point: "" })),
    { section: "s", say: "看这一句。", board: SUMMARY, point: "一句话总结：速度描述位置随时间变化的快慢" },
    { section: "s", say: "加速度同理。", board: PARAGRAPHS[9]!, point: "" },
  ];
  const section = { ...original.sections[0]!, id: "s", role: "explain" as const, heading: "速度", body: PARAGRAPHS.join("\n\n"), note_body: null,
    cue: "", folded: false, keys };
  const page = { ...original, collapsed: false, sections: [section], diff: null };
  const state: WikiState = { ...s.c.state, page: { ...s.c.state.page, page } };
  const hub: ReadingHub = { current: { state, prepareLecture: () => Promise.resolve(beats) }, owns: () => true, subscribe: () => () => undefined };
  const text = renderWikiNote(toWikiNoteInput(page, new NameBook())).markdown;
  const lines = text.split("\n");
  const { view, sizer } = readingView();
  const children: MarkdownRenderChild[] = [];
  const processor = readingPostProcessor(hub, (md, into) => { into.append(...renderParagraph(md).childNodes); return Promise.resolve(); });
  const blocks: HTMLElement[] = [];
  for (const md of PARAGRAPHS) {
    const block = renderParagraph(md); sizer.append(block); blocks.push(block);
    const at = lines.indexOf(md);
    if (at < 0) throw new Error(`paragraph not in the note: ${md.slice(0, 20)}`);
    const ctx = { sourcePath: "e2e.md", getSectionInfo: () => ({ text, lineStart: at, lineEnd: at }),
      addChild: (c: MarkdownRenderChild) => { children.push(c); c.load(); } } as unknown as MarkdownPostProcessorContext;
    await processor(block, ctx);
  }
  lectureRun = { root: sizer, view, blocks, children };
}

// ---- 3. settings tab (Obsidian's settings modal) and 个性化 · 活动记录 ----

/** Level names come from the server's catalog in the account's language (not the plugin's strings): English here. */
const LEVELS = [{ reasoning: "low", name: "Low" }, { reasoning: "high", name: "High" }];
const CATALOG: ModelsOut["models"] = [
  { id: "deepseek/deepseek-v4-pro", name: "deepseek-v4-pro", label: "deepseek-v4-pro", provider: "deepseek", provider_name: "DeepSeek", vision: false, supports_vision: false, priced: true, configured: true, available: true, reason: "", disabled_reason: null, levels: LEVELS, reasoning_levels: ["low", "high"] },
  { id: "openai/gpt-5.2", name: "gpt-5.2", label: "gpt-5.2", provider: "openai", provider_name: "OpenAI", vision: true, supports_vision: true, priced: true, configured: true, available: true, reason: "", disabled_reason: null, levels: LEVELS, reasoning_levels: ["low", "high"] },
  { id: "gemini/gemini-4-argon", name: "gemini-4-argon", label: "gemini-4-argon", provider: "gemini", provider_name: "Gemini", vision: true, supports_vision: true, priced: true, configured: true, available: true, reason: "", disabled_reason: null, levels: [{ reasoning: "default", name: "Default" }], reasoning_levels: ["default"] },
];
const BY_PROVIDER = { deepseek: [CATALOG[0]!], openai: [CATALOG[1]!], gemini: [CATALOG[2]!] };
const AREAS = ["page", "assistant", "background", "rsi"] as const;

/** In-memory /assistant/models, /assistant/model and /wiki/setup/providers. */
function fakeServer(): { models: ModelPort; providers: ProviderKeyPort; sent: ModelIn[] } {
  const picks = new Map<string, [string, string]>(AREAS.map((a) => [a, ["deepseek/deepseek-v4-pro", "low"]]));
  const sent: ModelIn[] = [];
  const out = (): ModelsOut => ({ models: CATALOG, by_provider: BY_PROVIDER, current: picks.get("assistant")![0], reasoning: picks.get("assistant")![1],
    areas: AREAS.map((area) => ({ area, current: picks.get(area)![0], reasoning: picks.get(area)![1] })) });
  let keys: ProviderKeyOut[] = [{ id: "deepseek", provider_name: "DeepSeek", configured: true, key_tail: "…a1b2", status: "ok" }];
  return {
    sent,
    models: {
      listModels: () => Promise.resolve(out()),
      pickModel: (pick) => {
        sent.push(pick);
        const area = pick.area ?? "assistant";
        const [model, reasoning] = picks.get(area === "all" ? "assistant" : area)!;
        for (const a of area === "all" ? AREAS : [area]) picks.set(a, [pick.model ?? model, pick.reasoning ?? reasoning]);
        return Promise.resolve(out());
      },
    },
    providers: {
      listProviders: () => Promise.resolve({ providers: keys }),
      saveProvider: (body: ProviderKeyIn) => {
        keys = body.remove ? keys.filter((k) => k.id !== body.provider)
          : [...keys.filter((k) => k.id !== body.provider), { id: body.provider, provider_name: body.provider, configured: true, key_tail: "…test", status: "unchecked" }];
        return Promise.resolve({ providers: keys });
      },
      refreshModels: () => Promise.resolve(out()),
    },
  };
}

let settingsTab: EvoWikiSettingTab | null = null;
let modelSent: ModelIn[] = [];

/** Obsidian's settings modal around the tab: `.modal.mod-settings > .vertical-tab-content-container > .vertical-tab-content`. */
async function mountSettings(): Promise<void> {
  settingsTab?.hide();
  const s = setup({ configured: true });
  const c = s.c;
  const server = fakeServer();
  modelSent = server.sent;
  const data: { settings: EvoWikiSettings } = { settings: { ...DEFAULT_SETTINGS, serverUrl: "http://127.0.0.1:9", userId: "e2e" } };
  const host: SettingsHost = {
    currentSettings: () => data.settings,
    updateSettings: (patch) => { data.settings = { ...data.settings, ...patch }; return Promise.resolve(); },
    languageHost: () => ({ state: () => c.state, subscribe: (fn) => c.subscribe(fn), setLanguage: (l) => c.setLanguage(l), load: () => { void c.loadSettingsCatalog(); } }),
    pageLimitHost: () => ({ state: () => c.state, subscribe: (fn) => c.subscribe(fn), setPageLimit: (l) => c.setPageLimit(l), load: () => { void c.loadSettingsCatalog(); } }),
    reviewLimitHost: () => ({ state: () => c.state, subscribe: (fn) => c.subscribe(fn), setReviewPerDay: (n) => void c.setReviewPerDay(n), load: () => { void c.loadSettingsCatalog(); } }),
    teachHost: () => c.teachPort(),
    usageClient: () => new DemoUsageClient(),
    usageConfigured: () => true,
    modelClient: () => server.models,
    providerClient: () => server.providers,
    engineSettingsHost: () => ({ state: () => c.state, subscribe: (fn: () => void) => c.subscribe(fn), actions: wikiActions(() => c), load: (section) => { void c.loadSetting(section); } }),
  };
  const modal = div("modal-container mod-dim");
  const box = div("modal mod-settings mod-sidebar-layout");
  const content = div("vertical-tab-content-container");
  const tabEl = div("vertical-tab-content");
  content.append(tabEl); box.append(content); modal.append(box);
  stage().replaceChildren(modal);
  const tab = new EvoWikiSettingTab({} as App, host as unknown as EvoWikiPlugin & SettingsHost);
  tab.containerEl = tabEl;
  tab.display();
  settingsTab = tab;
  await tick(50);
}

/** 个性化 with 活动记录 open (render-engine.ts), redrawn on every state change like the sidebar. */
async function mountActivity(): Promise<void> {
  const s = setup({ configured: true });
  const c = s.c;
  const actions = wikiActions(() => c);
  const wrap = div("ew");
  const side = document.createElement("aside"); side.className = "ew-side";
  const slot = div("");
  side.append(slot); wrap.append(side);
  stage().replaceChildren(wrap);
  const draw = (): void => { slot.replaceChildren(renderEngine(c.state, actions)); };
  c.subscribe(draw);
  actions.loadEngine();
  actions.reloadRsi();
  actions.personalView({ log: true });
  draw();
  for (let i = 0; i < 20 && c.state.rsi.kind !== "ready"; i++) await tick(10);
  // the older rows too
  actions.personalView({ older: true });
  draw();
  await tick(20);
}

declare global { interface Window { e2e: unknown } }
window.e2e = {
  setTheme, setLang, mountComponent, frameRun, mountLecture, mountSettings, mountActivity,
  lecture: () => lectureRun, modelSent: () => modelSent,
};
