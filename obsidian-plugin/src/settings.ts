import { tr } from "./i18n/index";
import { validateNotesFolder } from "./notes/note-format";
import type { MemoryBaseline, MemoryBaselineStore } from "./wiki/memory-sync";

export interface EvoWikiSettings {
  serverUrl: string; userId: string; allowSelectionContext: boolean;
  /** Independent vault root for the active server/user identity. */
  notesFolder: string;
}
export const DEFAULT_SETTINGS: EvoWikiSettings =
  { serverUrl: "http://127.0.0.1:8002", userId: "me", allowSelectionContext: true, notesFolder: "EvoWiki" };
/** Reading assistant (F3o): key = JSON [serverUrl, userId, "page:<id>" | "note:<path>"], value = session id. Ids only. */
export const MAX_ASSISTANT_SESSIONS = 200;
export const MAX_SETUP_STEPS = 20;
/** The sidebar's red dots: the pending items already seen (wiki/dots.ts keys), the newest MAX_SEEN_DOTS kept. */
export const MAX_SEEN_DOTS = 200;
/**
 * The chat diagnoses of goals confirmed in the chat (assistant goal-run.ts): key = JSON [serverUrl, userId, the goal_new
 * row's id], value = the block
 * the run entered ("" before it entered one). A reloaded chat rebuilds only these. Ids only; the newest MAX_GOAL_RUNS kept.
 */
export const MAX_GOAL_RUNS = 50;
export interface PluginData {
  settings: EvoWikiSettings; assistantSessions: Record<string, string>;
  goalRuns: Record<string, string>;
  seenDots: string[];
  /** Startup display only. The connected account's WikiState.language is authoritative. */
  bootstrapLanguage?: "zh" | "en";
  /** JSON [serverUrl, userId] → independent vault root; never evicted while its files exist. */
  noteFolders?: Record<string, string>;
  /** The launcher's helper entry, kept as stored (parseLocalSetup checks it at use): never dropped on load. */
  localSetup?: unknown;
  /** UI bookmark per identity; no credentials or authoritative service settings. */
  setupSteps?: Record<string, string>;
  /** Last fully synced wiki event sequence per [serverUrl, userId]. */
  noteCursors?: Record<string, number>;
  /** Per [serverUrl, userId]: the pages that had a note in this vault. A changed page whose note is gone was deleted by the user. */
  notePages?: Record<string, string[]>;
  /** Per [serverUrl, userId]: the memory files as last in step with the server (memory-sync.ts). */
  memoryBaselines?: Record<string, Record<string, MemoryBaseline>>;
  /** The one-time rename of the old 「X（i-n）」 wiki files to the page titles and folders has run. */
  wikiFilesMigrated?: true;
  /**
   * Dev only, never shown in the settings UI: "demo" runs the real wiki controller, the assistant and the usage section
   * on fakes seeded with the approved demo's data (src/wiki/fixtures-demo.ts), for side-by-side screenshots. The key is
   * present only when valid.
   */
  fixture?: "demo";
}

const USER_ID = /^[A-Za-z0-9_.-]{1,64}$/; // CreateUserIn.user_id
/** The memory files' baselines of the identity in force now, kept in data.json. */
export function memoryBaselines(data: PluginData, persist: () => Promise<void>): MemoryBaselineStore {
  const key = JSON.stringify([data.settings.serverUrl, data.settings.userId]);
  return {
    load: (slug) => data.memoryBaselines?.[key]?.[slug],
    save: (slug, baseline) => {
      ((data.memoryBaselines ??= {})[key] ??= {})[slug] = baseline;
      void persist().catch(() => undefined);   // lost: the next start asks once more
    },
  };
}

/** The controller keeps the identity it started with, even if a later settings save switches accounts. */
export function noteCursor(data: PluginData, persist: () => Promise<void>) {
  const key = JSON.stringify([data.settings.serverUrl, data.settings.userId]);
  let had: Set<string> | null = null;
  const hadNote = (): Set<string> => (had ??= new Set(data.notePages?.[key] ?? []));
  return {
    load: () => data.noteCursors?.[key],
    save: async (seq: number) => {
      const cursors = data.noteCursors ??= {};
      const previous = cursors[key];
      cursors[key] = seq;
      try { await persist(); } catch (e) {
        if (previous === undefined) delete cursors[key]; else cursors[key] = previous;
        throw e;
      }
    },
    hadNote: (): ReadonlySet<string> => hadNote(),
    /** Pages that have a note now: kept across restarts, so a note the user deletes is never written back. */
    noteSeen: (ids: Iterable<string>): void => {
      const set = hadNote();
      const before = set.size;
      for (const id of ids) set.add(id);
      if (set.size === before) return;
      (data.notePages ??= {})[key] = [...set];
      void persist().catch((e: unknown) => console.warn("EvoWiki: could not save which pages have notes", e));
    },
  };
}

const LOOPBACK = new Set(["127.0.0.1", "localhost", "[::1]"]);

export const isValidUserId = (s: string): boolean => USER_ID.test(s);

export function normalizeServerUrl(input: string):
  { ok: true; url: string; loopback: boolean } | { ok: false; reason: string } {
  let u: URL;
  try { u = new URL(input.trim()); } catch { return { ok: false, reason: tr("settings.reason.1") }; }
  if (u.protocol !== "http:" && u.protocol !== "https:") return { ok: false, reason: tr("settings.reason.2") };
  // A reverse-proxy path prefix (https://host/evowiki) is part of the address; only trailing slashes go.
  return { ok: true, url: `${u.protocol}//${u.host}${u.pathname.replace(/\/+$/, "")}`, loopback: LOOPBACK.has(u.hostname) || u.hostname === "::1" };
}

const obj = (x: unknown): Record<string, unknown> =>
  x !== null && typeof x === "object" && !Array.isArray(x) ? (x as Record<string, unknown>) : {};

/** E1: a stored folder survives only if it validates (stored normalised); anything else is the default. */
function notesFolder(v: unknown): string {
  if (typeof v !== "string") return DEFAULT_SETTINGS.notesFolder;
  const r = validateNotesFolder(v);
  return r.ok ? r.folder : DEFAULT_SETTINGS.notesFolder;
}

/** Only known keys with the right type survive; everything else falls back to defaults. */
/** data.json's text as an object (a leading BOM is no damage); throws on anything else: never read as "no settings yet". */
export function parsePluginData(text: string): Record<string, unknown> {
  const raw: unknown = JSON.parse(text.replace(/^\uFEFF/, ""));
  if (typeof raw !== "object" || raw === null || Array.isArray(raw)) throw new Error("data.json is not an object");
  return raw as Record<string, unknown>;
}

export function loadPluginData(raw: unknown): PluginData {
  const r = obj(raw); const s = obj(r.settings);
  const noteFolders = recentStrings(r.noteFolders, Number.MAX_SAFE_INTEGER);
  const setupSteps = recentStrings(r.setupSteps, MAX_SETUP_STEPS);
  const noteCursors = Object.fromEntries(Object.entries(obj(r.noteCursors))
    .filter((entry): entry is [string, number] => typeof entry[1] === "number" && Number.isSafeInteger(entry[1]) && entry[1] >= 0));
  const notePages = Object.fromEntries(Object.entries(obj(r.notePages))
    .filter((entry): entry is [string, unknown[]] => Array.isArray(entry[1]))
    .map(([k, ids]) => [k, ids.filter((x): x is string => typeof x === "string")] as const));
  const isBaseline = (x: unknown): x is MemoryBaseline => {
    const b = obj(x);
    return typeof b.version === "number" && typeof b.title === "string" && typeof b.sha256 === "string";
  };
  const memoryBaselines = Object.fromEntries(Object.entries(obj(r.memoryBaselines))
    .map(([k, files]) => [k, Object.fromEntries(Object.entries(obj(files)).filter((e): e is [string, MemoryBaseline] => isBaseline(e[1])))] as const));
  const settings: EvoWikiSettings = {
    serverUrl: typeof s.serverUrl === "string" ? s.serverUrl : DEFAULT_SETTINGS.serverUrl,
    userId: typeof s.userId === "string" ? s.userId : DEFAULT_SETTINGS.userId,
    allowSelectionContext: typeof s.allowSelectionContext === "boolean" ? s.allowSelectionContext : DEFAULT_SETTINGS.allowSelectionContext,
    notesFolder: notesFolder(s.notesFolder),
  };
  // Keys of the retired concept-era UI (showLegacy, viewSource / showDemoView, its session ids) are dropped here.
  return { settings, assistantSessions: recentStrings(r.assistantSessions, MAX_ASSISTANT_SESSIONS),
    ...(r.bootstrapLanguage === "zh" || r.bootstrapLanguage === "en" ? { bootstrapLanguage: r.bootstrapLanguage } : {}),
    ...(Object.keys(noteFolders).length ? { noteFolders } : {}),
    ...(r.localSetup !== undefined ? { localSetup: r.localSetup } : {}),
    ...(Object.keys(setupSteps).length ? { setupSteps } : {}),
    ...(Object.keys(noteCursors).length ? { noteCursors } : {}),
    ...(Object.keys(notePages).length ? { notePages } : {}),
    ...(Object.keys(memoryBaselines).length ? { memoryBaselines } : {}),
    goalRuns: recentStrings(r.goalRuns, MAX_GOAL_RUNS),
    seenDots: Array.isArray(r.seenDots) ? r.seenDots.filter((x): x is string => typeof x === "string").slice(-MAX_SEEN_DOTS) : [],
    // Only the one known fixture; anything else (a typo, another type) is dropped and the plugin runs as usual.
    ...(r.wikiFilesMigrated === true ? { wikiFilesMigrated: true as const } : {}),
    ...(r.fixture === "demo" ? { fixture: "demo" as const } : {}) };
}

/** Insertion order = recency (session-store.ts re-appends on use): the newest `max` string entries, others dropped. */
function recentStrings(raw: unknown, max: number): Record<string, string> {
  const out: Record<string, string> = {};
  const kept = Object.entries(obj(raw)).filter(([, v]) => typeof v === "string").slice(-max);
  // defineProperty, not `[k] =`: a "__proto__" key would otherwise be dropped.
  for (const [k, v] of kept) Object.defineProperty(out, k, { value: v, writable: true, enumerable: true, configurable: true });
  return out;
}
