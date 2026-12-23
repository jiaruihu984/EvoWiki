import { afterEach, beforeEach, describe, expect, it } from "vitest";
import { clearEwNotices, ewNotices } from "../../test/ew-notices";
import { ApiError, OfflineError } from "../api/errors";
import type { WikiHttp, WikiHttpRequest } from "./api";
import { USAGE_COPY } from "./copy";
import { SETTINGS_FIXTURE, USAGE_FIXTURE, UsageClient, parseLimit } from "./usage";
import type { UsageSettingsOut } from "../generated/service";
import { renderUsageSection } from "./usage-section";

type Answer = { status: number; text: string };
type Res = Answer | Error | Promise<Answer>;

/** Answers by "METHOD /path" (a queued answer first, else a tiny in-memory server); records every request. */
function fakeHttp() {
  const log: string[] = [];
  const bodies: unknown[] = [];
  const next = new Map<string, Res[]>();
  let settings: UsageSettingsOut = structuredClone(SETTINGS_FIXTURE);
  const http: WikiHttp = {
    request(r: WikiHttpRequest) {
      const key = `${r.method} ${r.url.replace("http://h:1", "")}`;
      log.push(key);
      bodies.push(r.body === undefined ? undefined : JSON.parse(r.body as string));
      const queued = next.get(key)?.shift();
      if (queued instanceof Error) return Promise.reject(queued);
      if (queued !== undefined) return Promise.resolve(queued);
      if (key === "GET /usage") {
        const out = { ...USAGE_FIXTURE, daily_limit_usd: settings.daily_limit_usd, monthly_limit_usd: settings.monthly_limit_usd };
        return Promise.resolve({ status: 200, text: JSON.stringify(out) });
      }
      if (key === "GET /usage/settings") return Promise.resolve({ status: 200, text: JSON.stringify(settings) });
      if (key === "PATCH /usage/settings") {
        const b = JSON.parse((r.body as string | undefined) ?? "{}") as Partial<UsageSettingsOut> & { confirm_budget?: boolean };
        settings = { ...settings, ...b };
        if (b.confirm_budget) settings.budget_confirmed = true;
        return Promise.resolve({ status: 200, text: JSON.stringify(settings) });
      }
      return Promise.resolve({ status: 404, text: "" });
    },
  };
  const queue = (key: string, r: Res): void => { next.set(key, [...(next.get(key) ?? []), r]); };
  const useSettings = (value: UsageSettingsOut): void => { settings = structuredClone(value); };
  return { http, log, bodies, queue, useSettings };
}

const flush = async (): Promise<void> => { for (let i = 0; i < 10; i++) await Promise.resolve(); };
let el: HTMLElement;
beforeEach(() => { el = document.createElement("div"); document.body.append(el); });
afterEach(() => { el.remove(); clearEwNotices(); });

function open(configured = true, before: (f: ReturnType<typeof fakeHttp>) => void = () => undefined) {
  const f = fakeHttp();
  before(f);
  const client = new UsageClient(() => ({ baseUrl: "http://h:1", userId: "u" }), f.http);
  const sec = renderUsageSection(el, { client, configured: () => configured });
  return { ...f, sec };
}
const input = (label: string): HTMLInputElement => {
  const x = el.querySelector<HTMLInputElement>(`input[aria-label="${label}"]`);
  if (!x) throw new Error(`no input ${label}`);
  return x;
};
const change = (x: HTMLInputElement, v: string): void => { x.value = v; x.dispatchEvent(new Event("change")); };
const text = (): string => el.textContent ?? "";

describe("用量 section", () => {
  it("open: two GETs, today and month totals, per-group lines", async () => {
    const f = open();
    await flush();
    expect(f.log).toEqual(["GET /usage", "GET /usage/settings"]);
    // app.js: the totals line (plain div), then one .ew-muted line per group that spent something.
    expect(el.querySelector(".ew-muted")?.previousElementSibling?.textContent).toBe("今日花费 $0.12 · 本月 $3.40");
    expect([...el.querySelectorAll(".ew-muted")].map((x) => x.textContent).filter((t) => t !== "")).toEqual(
      ["页面：今日 $0.10 · 本月 $3.00", "助手：今日 不足 $0.01 · 本月 $0.38", "复习：今日 $0.02 · 本月 $0.02"]);
    expect(text()).toContain("页面：今日 $0.10 · 本月 $3.00");
    expect(text()).toContain("助手：今日 不足 $0.01 · 本月 $0.38");
    expect(text()).not.toContain("知识图谱：");          // no spend → no line
    expect(input(USAGE_COPY.daily).value).toBe("2");
    expect(input(USAGE_COPY.monthly).value).toBe("");
    expect(input(USAGE_COPY.daily).type).toBe("text");
    expect(el.querySelector("select")).toBeNull();
    const rows = [...el.querySelectorAll(".ew-srow")];
    expect(rows.map((r) => [r.querySelector(".ew-n")?.textContent, r.querySelector(".ew-d")?.textContent])).toEqual([
      ["每日费用上限（美元）", undefined], ["每月费用上限（美元）", undefined]]);
    for (const r of rows) expect(r.lastElementChild?.matches("input")).toBe(true);
    expect(text()).not.toMatch(/token|调用次数|calls/i);
  });

  it("no spend at all → 暂无费用", async () => {
    open(true, (f) => f.queue("GET /usage", { status: 200, text: JSON.stringify({ ...USAGE_FIXTURE,
      today: { ...USAGE_FIXTURE.today, total_usd: 0, by_group: {} }, month: { ...USAGE_FIXTURE.month, total_usd: 0, by_group: {} } }) }));
    await flush();
    expect(text()).toContain("暂无费用");
    expect(text()).toContain("今日花费 $0 · 本月 $0");
  });

  it("a daily limit change → one PATCH with only that field", async () => {
    const f = open();
    await flush();
    change(input(USAGE_COPY.daily), "3");
    await flush();
    expect(f.log.slice(2)).toEqual(["PATCH /usage/settings", "GET /usage"]);
    expect(f.bodies[2]).toEqual({ daily_limit_usd: 3 });
    expect(input(USAGE_COPY.daily).value).toBe("3");
    expect(ewNotices()).toEqual(["已保存。"]);
  });

  it("an empty limit removes it (null); non-numbers are flagged and not sent", async () => {
    const f = open();
    await flush();
    const daily = input(USAGE_COPY.daily);
    change(daily, "abc");
    await flush();
    expect(f.log).toHaveLength(2);
    expect(daily.getAttribute("aria-invalid")).toBe("true");
    expect(text()).toContain("费用上限须填写 0 或更大的数字。");
    expect(ewNotices()).toEqual(["费用上限须填写 0 或更大的数字。"]);
    change(daily, "");
    await flush();
    expect(f.log.slice(2)).toEqual(["PATCH /usage/settings", "GET /usage"]);
    expect(f.bodies[2]).toEqual({ daily_limit_usd: null });
    expect(daily.hasAttribute("aria-invalid")).toBe(false);
    expect(daily.value).toBe("");
  });

  it("a failed PATCH: the reason, the old value back, no retry", async () => {
    const f = open();
    await flush();
    f.queue("PATCH /usage/settings", { status: 503, text: '{"detail":"预算保存失败，请重试"}' });
    const daily = input(USAGE_COPY.daily);
    change(daily, "5");
    await flush();
    expect(f.log.slice(2)).toEqual(["PATCH /usage/settings"]);
    expect(daily.value).toBe("2");
    expect(text()).toContain("预算保存失败，请重试");
    expect(text()).not.toContain("切换模型");
    expect(ewNotices()).toEqual(["预算保存失败，请重试"]);
    expect(daily.disabled).toBe(false);
    const monthly = input(USAGE_COPY.monthly);
    f.queue("PATCH /usage/settings", new ApiError(500, "x"));
    change(monthly, "30");
    await flush();
    expect(f.log.slice(2)).toEqual(["PATCH /usage/settings", "PATCH /usage/settings"]);
    expect(monthly.value).toBe("");
  });

  it("offline PATCH: 未连接到服务器", async () => {
    const f = open();
    await flush();
    f.queue("PATCH /usage/settings", new OfflineError());
    change(input(USAGE_COPY.monthly), "10");
    await flush();
    expect(f.log.slice(2)).toEqual(["PATCH /usage/settings"]);
    expect(text()).toContain("未连接到服务器");
    expect(input(USAGE_COPY.monthly).value).toBe("");
  });

  it("a change made while a PATCH runs is queued after it, never reverted", async () => {
    const f = open();
    await flush();
    let release: (r: Answer) => void = () => undefined;
    f.queue("PATCH /usage/settings", new Promise<Answer>((r) => { release = r; }));
    change(input(USAGE_COPY.daily), "4");
    await flush();
    for (const c of el.querySelectorAll<HTMLInputElement>("input")) expect(c.disabled).toBe(false);
    expect(text()).toContain("正在保存…");
    change(input(USAGE_COPY.monthly), "9");
    await flush();
    expect(f.log.slice(2)).toEqual(["PATCH /usage/settings"]);
    expect(input(USAGE_COPY.monthly).value).toBe("9");
    f.queue("PATCH /usage/settings", { status: 200, text: JSON.stringify({ ...SETTINGS_FIXTURE, daily_limit_usd: 4, monthly_limit_usd: 9 }) });
    release({ status: 200, text: JSON.stringify({ ...SETTINGS_FIXTURE, daily_limit_usd: 4 }) });
    await flush();
    expect(f.bodies.filter((_, i) => f.log[i] === "PATCH /usage/settings")).toEqual([{ daily_limit_usd: 4 }, { monthly_limit_usd: 9 }]);
    expect(input(USAGE_COPY.daily).value).toBe("4");
    expect(input(USAGE_COPY.monthly).value).toBe("9");
  });

  it("a failed read: the reason and 重新读取 (one click, one read)", async () => {
    const f = open(true, (x) => x.queue("GET /usage", new OfflineError()));
    await flush();
    expect(text()).toContain("未连接到服务器");
    expect(f.log).toEqual(["GET /usage", "GET /usage/settings"]);
    const btn = [...el.querySelectorAll("button")].find((b) => b.textContent === "重试");
    if (!btn) throw new Error("no 重新读取");
    btn.click();
    await flush();
    expect(f.log.slice(2)).toEqual(["GET /usage", "GET /usage/settings"]);
    expect(text()).toContain("今日花费 $0.12 · 本月 $3.40");
  });

  it("unconfigured: no request", async () => {
    const f = open(false);
    await flush();
    expect(f.log).toEqual([]);
    expect(text()).toContain("请先在上方填写服务器地址和用户名。");
    expect(el.querySelector("input, select")).toBeNull();
  });

  it("dispose: a late answer draws nothing", async () => {
    const f = open();
    f.sec.dispose();
    await flush();
    expect(f.log).toEqual(["GET /usage", "GET /usage/settings"]);
    expect(el.querySelector("input")).toBeNull();
  });

  it("a first budget remains unconfirmed while editing, and requires its explicit confirmation", async () => {
    const f = open(true, (x) => x.useSettings({ ...SETTINGS_FIXTURE, budget_confirmed: false,
      daily_limit_usd: 5, monthly_limit_usd: 30 }));
    await flush();
    const confirm = [...el.querySelectorAll("button")].find((b) => b.textContent === USAGE_COPY.confirmBudget)!;
    expect(confirm.hidden).toBe(false);
    expect(input(USAGE_COPY.daily).value).toBe("5");
    expect(input(USAGE_COPY.monthly).value).toBe("30");
    change(input(USAGE_COPY.daily), "6");
    await flush();
    expect(confirm.hidden).toBe(false);
    confirm.click();
    await flush();
    expect(f.bodies.filter((_, i) => f.log[i] === "PATCH /usage/settings")).toEqual([
      { daily_limit_usd: 6 }, { confirm_budget: true }]);
    expect(confirm.hidden).toBe(true);
  });

  it("a failed first confirmation keeps the budget form and enables an explicit retry", async () => {
    const f = open(true, (x) => x.useSettings({ ...SETTINGS_FIXTURE, budget_confirmed: false }));
    await flush();
    const confirm = [...el.querySelectorAll("button")].find((b) => b.textContent === USAGE_COPY.confirmBudget)!;
    f.queue("PATCH /usage/settings", new OfflineError());
    confirm.click();
    await flush();
    expect(confirm.hidden).toBe(false);
    expect(confirm.disabled).toBe(false);
    expect(text()).toContain("未连接到服务器");
    expect(f.log.filter((x) => x === "PATCH /usage/settings")).toHaveLength(1);
    confirm.click();
    await flush();
    expect(confirm.hidden).toBe(true);
  });

  it("shows unpriced calls even when their recorded dollar cost is zero", async () => {
    const usage = structuredClone(USAGE_FIXTURE);
    for (const period of [usage.today, usage.month]) {
      period.total_usd = 0;
      for (const group of Object.values(period.by_group)) group.cost_usd = 0;
    }
    usage.month.by_group.assistant!.unpriced_calls = 2;
    usage.month.by_group.assistant!.cost_usd = 0;
    open(true, (f) => f.queue("GET /usage", { status: 200, text: JSON.stringify(usage) }));
    await flush();
    expect(text()).toContain(USAGE_COPY.unpriced(2));
    expect(text()).not.toContain(USAGE_COPY.noSpend);
  });

  it("T03 #36 (A->B): closing settings and switching to B stops queued budget item 2 from sending with B's X-EvoWiki-User header", async () => {
    let currentUser = "alice";
    const requests: { method: string; url: string; user: string | undefined; body: unknown }[] = [];
    let releaseFirstPatch!: (r: Answer) => void;
    let patchIndex = 0;
    const http: WikiHttp = {
      request(r: WikiHttpRequest) {
        const body = r.body === undefined ? undefined : JSON.parse(r.body as string);
        requests.push({ method: r.method, url: r.url, user: r.headers["X-EvoWiki-User"], body });
        if (r.method === "GET" && r.url.endsWith("/usage")) return Promise.resolve({ status: 200, text: JSON.stringify(USAGE_FIXTURE) });
        if (r.method === "GET" && r.url.endsWith("/usage/settings")) return Promise.resolve({ status: 200, text: JSON.stringify(SETTINGS_FIXTURE) });
        if (r.method === "PATCH") {
          patchIndex++;
          if (patchIndex === 1) return new Promise<Answer>((res) => { releaseFirstPatch = res; });
          return Promise.resolve({ status: 200, text: JSON.stringify({ ...SETTINGS_FIXTURE, daily_limit_usd: 4, monthly_limit_usd: 9 }) });
        }
        return Promise.resolve({ status: 404, text: "" });
      },
    };
    const client = new UsageClient(() => ({ baseUrl: "http://h:1", userId: currentUser }), http);
    const sec = renderUsageSection(el, { client, configured: () => true });
    await flush();

    // Queue item 1 (paused) and item 2 for A
    change(input(USAGE_COPY.daily), "4");
    await flush();
    change(input(USAGE_COPY.monthly), "9");
    await flush();

    // Close settings and switch to B
    sec.dispose();
    currentUser = "bob";

    // Release item 1
    releaseFirstPatch({ status: 200, text: JSON.stringify({ ...SETTINGS_FIXTURE, daily_limit_usd: 4 }) });
    await flush();

    const patches = requests.filter((r) => r.method === "PATCH");
    expect(patches).toEqual([
      { method: "PATCH", url: "http://h:1/usage/settings", user: "alice", body: { daily_limit_usd: 4 } },
    ]);
    expect(requests.filter((r) => r.user === "bob")).toEqual([]);
  });

  it("T03 #36 (A->B->A): old disposed section's queued item 2 never sends or overwrites fresh A section", async () => {
    let currentUser = "alice";
    const requests: { method: string; user: string | undefined; body: unknown }[] = [];
    let releaseFirstPatch!: (r: Answer) => void;
    let patchIndex = 0;
    const http: WikiHttp = {
      request(r: WikiHttpRequest) {
        const body = r.body === undefined ? undefined : JSON.parse(r.body as string);
        requests.push({ method: r.method, user: r.headers["X-EvoWiki-User"], body });
        if (r.method === "GET" && r.url.endsWith("/usage")) return Promise.resolve({ status: 200, text: JSON.stringify(USAGE_FIXTURE) });
        if (r.method === "GET" && r.url.endsWith("/usage/settings")) return Promise.resolve({ status: 200, text: JSON.stringify(SETTINGS_FIXTURE) });
        if (r.method === "PATCH") {
          patchIndex++;
          if (patchIndex === 1) return new Promise<Answer>((res) => { releaseFirstPatch = res; });
          return Promise.resolve({ status: 200, text: JSON.stringify({ ...SETTINGS_FIXTURE, monthly_limit_usd: 99 }) });
        }
        return Promise.resolve({ status: 404, text: "" });
      },
    };
    const client = new UsageClient(() => ({ baseUrl: "http://h:1", userId: currentUser }), http);
    const sec1 = renderUsageSection(el, { client, configured: () => true });
    await flush();
    change(input(USAGE_COPY.daily), "4");
    await flush();
    change(input(USAGE_COPY.monthly), "9");
    await flush();

    // A -> B -> A
    sec1.dispose();
    currentUser = "bob";
    currentUser = "alice";
    el.replaceChildren();
    const sec2 = renderUsageSection(el, { client, configured: () => true });
    await flush();

    releaseFirstPatch({ status: 200, text: JSON.stringify({ ...SETTINGS_FIXTURE, daily_limit_usd: 4 }) });
    await flush();

    const patches = requests.filter((r) => r.method === "PATCH");
    expect(patches).toHaveLength(1);
    expect(patches[0]).toEqual({ method: "PATCH", user: "alice", body: { daily_limit_usd: 4 } });
    expect(input(USAGE_COPY.daily).value).toBe("2");
    sec2.dispose();
  });

  it("typing only '$' or whitespace + '$' is rejected as invalid and never sends a PATCH removing the spending limit", async () => {
    expect(parseLimit("$")).toBeUndefined();
    expect(parseLimit("  $  ")).toBeUndefined();
    expect(parseLimit("0")).toBe(0);
    expect(parseLimit("$0")).toBe(0);
    expect(parseLimit("$5")).toBe(5);
    expect(parseLimit("")).toBeNull();
    expect(parseLimit("   ")).toBeNull();

    const f = open();
    await flush();
    const daily = input(USAGE_COPY.daily);
    for (const bad of ["$", "  $  ", "$$", "$abc"]) {
      clearEwNotices();
      change(daily, bad);
      await flush();
      expect(f.log.filter((x) => x.startsWith("PATCH")), bad).toEqual([]);
      expect(daily.getAttribute("aria-invalid"), bad).toBe("true");
      expect(ewNotices(), bad).toEqual([USAGE_COPY.invalidLimit]);
    }
    // Contrast: 0 is valid and sent; empty string explicitly removes limit
    clearEwNotices();
    change(daily, "0");
    await flush();
    expect(f.bodies[f.log.indexOf("PATCH /usage/settings")]).toEqual({ daily_limit_usd: 0 });
    change(daily, "");
    await flush();
    expect(f.bodies[f.log.lastIndexOf("PATCH /usage/settings")]).toEqual({ daily_limit_usd: null });
  });

  it("typing a new limit (11) while an earlier limit (7) is saving is not overwritten by the earlier response", async () => {
    const f = open();
    await flush();
    let releaseFirst!: (r: Answer) => void;
    f.queue("PATCH /usage/settings", new Promise<Answer>((resolve) => { releaseFirst = resolve; }));

    const daily = input(USAGE_COPY.daily);
    change(daily, "7");
    await flush();

    // User re-focuses and types 11 before the response for 7 returns
    daily.focus();
    daily.value = "11";
    daily.dispatchEvent(new Event("input"));

    // Earlier response for 7 arrives
    releaseFirst({ status: 200, text: JSON.stringify({ ...SETTINGS_FIXTURE, daily_limit_usd: 7 }) });
    await flush();

    expect(daily.value).toBe("11");

    // Committing 11 saves 11 cleanly
    daily.dispatchEvent(new Event("change"));
    await flush();
    expect(daily.value).toBe("11");
    expect(f.bodies.filter((_, i) => f.log[i] === "PATCH /usage/settings")).toEqual([
      { daily_limit_usd: 7 },
      { daily_limit_usd: 11 },
    ]);
  });

  it("failed earlier PATCH (7) also does not overwrite newly typed value (11)", async () => {
    const f = open();
    await flush();
    let rejectFirst!: (err: Error) => void;
    f.queue("PATCH /usage/settings", new Promise<Answer>((_, reject) => { rejectFirst = reject; }));

    const daily = input(USAGE_COPY.daily);
    change(daily, "7");
    await flush();

    daily.focus();
    daily.value = "11";
    daily.dispatchEvent(new Event("input"));

    rejectFirst(new OfflineError());
    await flush();

    expect(daily.value).toBe("11");
  });
});
