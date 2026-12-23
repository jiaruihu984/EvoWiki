import { describe, expect, it, vi } from "vitest";
import { ApiError, OfflineError } from "./errors";
import { EvoWikiClient, type HttpRequest, type JsonTransport, versionCheck } from "./client";

const cfg = () => ({ baseUrl: "http://127.0.0.1:8000", userId: "robin" });
const client = (t: JsonTransport): EvoWikiClient => new EvoWikiClient(cfg, t, "0.1.1", true);
function json(status: number, body: unknown): JsonTransport & { calls: HttpRequest[] } {
  const calls: HttpRequest[] = [];
  return { calls, request: vi.fn((r: HttpRequest) => { calls.push(r); return Promise.resolve({ status, text: JSON.stringify(body) }); }) };
}

describe("me", () => {
  it("GETs /me with the user header and returns the user", async () => {
    const user = { user_id: "robin", background: "b", condition: "S2", lang: "zh" };
    const t = json(200, user);
    expect(await client(t).me()).toEqual(user);
    expect(t.calls).toEqual([{ method: "GET", url: "http://127.0.0.1:8000/me", headers: { "X-EvoWiki-User": "robin" } }]);
  });

  it("POSTs /users with exactly the body as JSON and the user header", async () => {
    const t = json(201, { user_id: "robin", background: "none", condition: "S2", lang: "zh" });
    const body = { user_id: "robin", survey: { math: "none", ml: "none", dl: "none" }, lang: "zh" } as const;
    expect((await client(t).createUser(body)).lang).toBe("zh");
    expect(t.calls[0]).toMatchObject({ method: "POST", url: "http://127.0.0.1:8000/users",
      headers: { "X-EvoWiki-User": "robin", "Content-Type": "application/json" } });
    expect(JSON.parse(t.calls[0]!.body!)).toEqual(body);
  });

  it("maps non-2xx to ApiError with the server detail", async () => {
    await expect(client(json(404, { detail: "no such user" })).me()).rejects.toEqual(new ApiError(404, "no such user"));
  });

  it("lets OfflineError from the transport through unchanged", async () => {
    const t: JsonTransport = { request: vi.fn(() => Promise.reject(new OfflineError())) };
    await expect(client(t).me()).rejects.toBeInstanceOf(OfflineError);
  });
});

describe("server readiness before account access", () => {
  it("checks the release version and core readiness through the configured transport", async () => {
    const request = vi.fn((r: HttpRequest) => Promise.resolve({ status: 200,
      text: JSON.stringify(r.url.endsWith("/health") ? { protocol_version: 4, version: "0.1.1" } : { ok: true }) }));
    await client({ request }).checkServer();
    expect(request.mock.calls.map(([r]) => r.url)).toEqual([
      "http://127.0.0.1:8000/health", "http://127.0.0.1:8000/health/ready"]);
  });

  it.each([
    [{ version: "0.0.9" }, "EvoWiki 服务是 0.0.9，插件是 0.1.1。请右键托盘图标，点击「更新 EvoWiki」"],
    [{ version: "0.2.0" }, "插件是 0.1.1，EvoWiki 服务是 0.2.0。请右键托盘图标，点击「重启服务」，然后重启 Obsidian"],
    [{ version: "1.0.0-beta.1" }, "插件是 0.1.1，EvoWiki 服务是 1.0.0-beta.1。请右键托盘图标，点击「重启服务」，然后重启 Obsidian"],
    [{ protocol_version: 3 }, "EvoWiki 服务版本低于插件 0.1.1。请右键托盘图标，点击「停止服务并退出」，在 EvoWiki 目录运行 git pull --ff-only，然后重新打开 EvoWiki.exe"],
  ])("a service of another release (%j) names both versions and the fix, before readiness or account operations", async (health, detail) => {
    const t = json(200, health);
    await expect(client(t).checkServer()).rejects.toMatchObject({ status: 409, code: "version_mismatch", detail });
    expect(t.calls.map((r) => r.url)).toEqual(["http://127.0.0.1:8000/health"]);
  });

  it.each(["0.1.0", "0.1.10", "0.1.1-beta.2"])("a patch or prerelease of the same major.minor (%s) only hints at an update", async (version) => {
    const request = vi.fn((r: HttpRequest) => Promise.resolve({ status: 200, text: JSON.stringify(r.url.endsWith("/health") ? { version } : { ok: true }) }));
    await expect(client({ request }).checkServer()).resolves.toContain(version);
  });

  it("off Windows the fix names no tray or exe", () => {
    expect(versionCheck("0.0.9", "0.1.1", false)?.text).not.toMatch(/托盘|tray|\.exe/i);
    expect(versionCheck(undefined, "0.1.1", false)?.text).not.toMatch(/托盘|tray|\.exe/i);
  });

  it("an unready server retains its actionable reason and does not retry itself", async () => {
    const request = vi.fn((r: HttpRequest) => Promise.resolve(r.url.endsWith("/health")
      ? { status: 200, text: '{"version":"0.1.1"}' }
      : { status: 503, text: '{"detail":"正在核对删除记录","code":"memory_recovering"}' }));
    await expect(client({ request }).checkServer()).rejects.toMatchObject({
      status: 503, detail: "正在核对删除记录", code: "memory_recovering" });
    expect(request).toHaveBeenCalledTimes(2);
  });
});
