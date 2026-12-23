import { expect, it, vi } from "vitest";
import { SettingsSide } from "./bootstrap/settings";
import type { PluginHost } from "./bootstrap/host";
import { SettingsUpdater } from "./settings-updater";
import { DEFAULT_SETTINGS, isValidUserId, loadPluginData, MAX_ASSISTANT_SESSIONS, noteCursor, parsePluginData, normalizeServerUrl } from "./settings";

it("defaults to loopback, user me (a valid id the account check registers), selection context allowed, notes folder EvoWiki", () => {
  expect(DEFAULT_SETTINGS).toEqual({ serverUrl: "http://127.0.0.1:8002", userId: "me", allowSelectionContext: true, notesFolder: "EvoWiki" });
});

it("the retired concept-era keys (showLegacy, viewSource / showDemoView, session ids) are dropped on load", () => {
  expect(loadPluginData({ settings: { showLegacy: true, viewSource: "demo", showDemoView: true }, sessions: { robin: "ses_1" } }))
    .toEqual({ settings: DEFAULT_SETTINGS, assistantSessions: {}, goalRuns: {}, seenDots: [] });
});

it("keeps a stored notes folder only if validateNotesFolder accepts it (normalised), else the default", () => {
  const nf = (v: unknown) => loadPluginData({ settings: { notesFolder: v } }).settings.notesFolder;
  expect(nf("Study//Concepts/")).toBe("Study/Concepts");
  expect(nf("Notes")).toBe("Notes");
  for (const bad of ["../x", "/abs", "C:/x", "a\\b", ".obsidian", ".evowiki/backups", ".EvoWiki", 5, null]) expect(nf(bad), String(bad)).toBe("EvoWiki");
  expect(nf("")).toBe("EvoWiki");
});

it("loads stored data defensively and drops unknown or mistyped fields", () => {
  expect(loadPluginData(null)).toEqual({ settings: DEFAULT_SETTINGS, assistantSessions: {}, goalRuns: {}, seenDots: [] });
  expect(loadPluginData({ settings: { serverUrl: "http://localhost:9000", userId: 7, allowSelectionContext: "no", mastery: 1 } }))
    .toEqual({ settings: { serverUrl: "http://localhost:9000", userId: "me", allowSelectionContext: true, notesFolder: "EvoWiki" },
      assistantSessions: {}, goalRuns: {}, seenDots: [] });
  expect(loadPluginData({ settings: { allowSelectionContext: false } }).settings.allowSelectionContext).toBe(false);
  expect(loadPluginData({ settings: { allowSelectionContext: 0 } }).settings.allowSelectionContext).toBe(true);
});

it("normalises server URLs and flags non-loopback hosts", () => {
  expect(normalizeServerUrl(" http://127.0.0.1:8000/ ")).toEqual({ ok: true, url: "http://127.0.0.1:8000", loopback: true });
  expect(normalizeServerUrl("http://[::1]:8000")).toEqual({ ok: true, url: "http://[::1]:8000", loopback: true });
  expect(normalizeServerUrl("https://evo.example.com")).toEqual({ ok: true, url: "https://evo.example.com", loopback: false });
  expect(normalizeServerUrl("https://host.example/evowiki/")).toEqual({ ok: true, url: "https://host.example/evowiki", loopback: false });
  expect(normalizeServerUrl("ftp://x")).toMatchObject({ ok: false });
  expect(normalizeServerUrl("not a url")).toMatchObject({ ok: false });
});

it("accepts the server's user id pattern only", () => {
  expect(isValidUserId("robin_1.x-y")).toBe(true);
  expect(isValidUserId("")).toBe(false);
  expect(isValidUserId("a:b")).toBe(false);
  expect(isValidUserId("x".repeat(65))).toBe(false);
});

it("assistantSessions: ids only, mistyped entries dropped, missing field → {}", () => {
  expect(loadPluginData(null).assistantSessions).toEqual({});
  expect(loadPluginData({ assistantSessions: "x" }).assistantSessions).toEqual({});
  expect(loadPluginData({ assistantSessions: { a: "ses_a", b: 3, c: null, d: { x: 1 } } }).assistantSessions).toEqual({ a: "ses_a" });
});

it("assistantSessions keeps the 200 most recent entries in order (oldest first dropped)", () => {
  const raw: Record<string, string> = {};
  for (let i = 0; i < 250; i++) raw[`k${i}`] = `s${i}`;
  const got = Object.keys(loadPluginData({ assistantSessions: raw }).assistantSessions);
  expect(MAX_ASSISTANT_SESSIONS).toBe(200);
  expect(got).toHaveLength(200);
  expect(got[0]).toBe("k50");
  expect(got[199]).toBe("k249");
});

it("assistantSessions keeps a __proto__ key as an own property", () => {
  const raw = JSON.parse('{"assistantSessions":{"__proto__":"ses_p"}}') as unknown;
  const a = loadPluginData(raw).assistantSessions;
  expect(Object.prototype.hasOwnProperty.call(a, "__proto__")).toBe(true);
  expect(Object.getOwnPropertyDescriptor(a, "__proto__")?.value).toBe("ses_p");
});

it("fixture (dev only): exactly \"demo\" is kept at the top level; anything else, or nothing, leaves no key", () => {
  const raw = { settings: { serverUrl: "http://127.0.0.1:8001", userId: "regression" }, fixture: "demo" };
  expect(loadPluginData(raw).fixture).toBe("demo");
  // Never a setting: the settings object is the same with or without it.
  expect(loadPluginData(raw).settings).toEqual(loadPluginData({ ...raw, fixture: undefined }).settings);
  for (const v of ["Demo", "live", true, 1, null, {}, ["demo"]]) expect("fixture" in loadPluginData({ fixture: v }), JSON.stringify(v)).toBe(false);
  expect("fixture" in loadPluginData({ settings: { fixture: "demo" } })).toBe(false);
  expect(loadPluginData(null)).not.toHaveProperty("fixture");
});

it("parsePluginData: a BOM is no damage; broken text or a non-object throws (never read as no settings)", () => {
  expect(parsePluginData('\uFEFF{"settings":{"userId":"a"}}')).toEqual({ settings: { userId: "a" } });
  for (const bad of ["{broken", "", "[]", "null", '"x"']) expect(() => parsePluginData(bad)).toThrow();
});

it("the pages that had a note are kept with the note cursor, per identity, across a reload", async () => {
  const data = loadPluginData({ settings: { serverUrl: "http://s", userId: "u1" } });
  let saves = 0;
  const cursor = noteCursor(data, () => { saves++; return Promise.resolve(); });
  cursor.noteSeen(["p1", "p2"]);
  cursor.noteSeen(["p1"]);                          // nothing new: not saved again
  await cursor.save(4);
  expect(saves).toBe(2);
  const back = loadPluginData(JSON.parse(JSON.stringify(data)));
  expect([...noteCursor(back, () => Promise.resolve()).hadNote()].sort()).toEqual(["p1", "p2"]);
  const other = loadPluginData({ ...JSON.parse(JSON.stringify(data)), settings: { serverUrl: "http://s", userId: "u2" } });
  expect(noteCursor(other, () => Promise.resolve()).hadNote().size).toBe(0);
});

it("failed disk save keeps in-memory identity, noteFolders, and controllers rolled back, and retrying the same target account still switches", async () => {
  const initial = loadPluginData({ settings: { serverUrl: "http://127.0.0.1:8002", userId: "alice", notesFolder: "EvoWiki" } });
  let persisted = structuredClone(initial);
  let failSave = true;
  const resetWiki = vi.fn();
  const closeOtherUsersNotes = vi.fn();
  const accountInit = vi.fn(() => Promise.resolve());
  const identityChanged = vi.fn();
  const openWikiOnStart = vi.fn(() => Promise.resolve());
  const host = {
    data: initial,
    fixture: null,
    app: { vault: { getAbstractFileByPath: () => null } },
    saveData: vi.fn((d: typeof initial) => {
      if (failSave) return Promise.reject(new Error("disk write failed"));
      persisted = structuredClone(d);
      return Promise.resolve();
    }),
    wikiHost: { resetWiki, closeOtherUsersNotes },
    account: { state: { kind: "ready" }, init: accountInit },
    viewOpeners: { openWikiOnStart },
    assistant: { identityChanged },
  } as unknown as PluginHost;

  const side = new SettingsSide(host);
  const updater = side.makeSettingsUpdater();

  await expect(updater.update({ userId: "bob" })).rejects.toThrow("disk write failed");
  expect(host.data.settings.userId).toBe("alice");
  expect(host.data.settings.notesFolder).toBe("EvoWiki");
  expect(persisted.settings.userId).toBe("alice");
  expect(host.data.noteFolders?.[JSON.stringify(["http://127.0.0.1:8002", "bob"])]).toBeUndefined();
  expect(resetWiki).not.toHaveBeenCalled();
  expect(accountInit).not.toHaveBeenCalled();
  expect(identityChanged).not.toHaveBeenCalled();

  failSave = false;
  await updater.update({ userId: "bob" });
  expect(host.data.settings.userId).toBe("bob");
  expect(persisted.settings.userId).toBe("bob");
  expect(resetWiki).toHaveBeenCalledTimes(1);
  expect(accountInit).toHaveBeenCalledTimes(1);
  expect(identityChanged).toHaveBeenCalledTimes(1);
});

it("SettingsUpdater still triggers reinit on retry if a custom save throws after mutating in-memory settings", async () => {
  let current = { ...DEFAULT_SETTINGS, userId: "alice" };
  let failOnce = true;
  const reinit = vi.fn(() => Promise.resolve());
  const updater = new SettingsUpdater({
    get: () => current,
    prepare: (s) => Promise.resolve(s),
    save: (s) => {
      current = s;
      if (failOnce) { failOnce = false; return Promise.reject(new Error("disk")); }
      return Promise.resolve();
    },
    reinit,
  });
  await expect(updater.update({ userId: "bob" })).rejects.toThrow("disk");
  expect(reinit).not.toHaveBeenCalled();
  await updater.update({ userId: "bob" });
  expect(reinit).toHaveBeenCalledTimes(1);
});

it("SettingsSide.reconnect waits for account re-initialization after prepareUser failed offline", async () => {
  const { AccountCheck } = await import("./account");
  const { ConnectionMonitor } = await import("./connection");
  const { OfflineError } = await import("./api/errors");

  let prepareOffline = true;
  const user = { user_id: "alice", background: "none", condition: "S2", lang: "zh" as const };
  const conn = new ConnectionMonitor(
    () => Promise.resolve(),
    { set: () => 1, clear: () => undefined },
  );
  const prepareUser = vi.fn(async () => {
    await Promise.resolve();
    if (prepareOffline) throw new OfflineError();
  });
  const account = new AccountCheck({
    me: () => Promise.resolve(user),
    createUser: () => Promise.resolve(user),
    conn,
    registerFailed: vi.fn(),
    uiLocale: () => "zh",
    prepareUser,
    settings: () => ({ ...DEFAULT_SETTINGS, userId: "alice" }),
  });

  await account.init();
  expect(account.state.kind).toBe("error");
  expect(prepareUser).toHaveBeenCalledTimes(1);

  const host = {
    conn,
    account,
    fixture: null,
    data: loadPluginData({ settings: { ...DEFAULT_SETTINGS, userId: "alice" } }),
  } as unknown as PluginHost;
  const side = new SettingsSide(host);

  prepareOffline = false;
  await side.reconnect();

  expect(account.state).toEqual({ kind: "ready", user });
  expect(prepareUser).toHaveBeenCalledTimes(2);
  conn.stop();
  account.dispose();
});
