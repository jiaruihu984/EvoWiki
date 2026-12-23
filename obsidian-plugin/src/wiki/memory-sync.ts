import { createHash } from "node:crypto";
import { ApiError } from "../api/errors";
import {
  MemoryLimitExceededError,
  MemoryVersionConflictError,
  type MemoryApi,
  type MemoryFileOut,
  type MemoryFilesOut,
  type MemoryMergeDiff,
} from "./memory-files";

/** Debounce interval before pushing a hand-edited memory file back to the server (ms). */
export const MEMORY_SAVE_MS = 1500;

/** Vault port implemented by `obsidianMemoryVault` (memory-vault.ts). */
export interface MemoryVault {
  read(path: string): Promise<string | null>;
  create(path: string, text: string): Promise<void>;
  /** Replaces the file only while it still reads `expected`; returns false if edited meanwhile. */
  replace(path: string, expected: string, text: string): Promise<boolean>;
}

/** The version of a file last in step with the server, and the hash of its text (never the text: he may have it forgotten). */
export interface MemoryBaseline { version: number; title: string; sha256: string }

/** Keeps the baselines over a restart: without them every change made on the server meanwhile would read as his own edit. */
export interface MemoryBaselineStore {
  load(slug: string): MemoryBaseline | undefined;
  save(slug: string, baseline: MemoryBaseline): void;
}

const sha256 = (text: string): string => createHash("sha256").update(text, "utf8").digest("hex");

export interface MemoryConflictInfo {
  slug: string;
  localContent: string;
  current: MemoryFileOut | null;
  detail: string;
  reloadServer: () => Promise<MemoryFileOut | null>;
  forceSave: () => Promise<MemoryFileOut | null>;
}

export interface MemoryLimitInfo {
  slug: string;
  localContent: string;
  detail: string;
  reason?: string;
  mergeDiff: MemoryMergeDiff;
  applyMerge: () => Promise<MemoryFileOut | null>;
}

export interface MemorySyncHooks {
  timers?: { set: (fn: () => void, ms: number) => number; clear: (id: number) => void };
  onSynced?: (out: MemoryFilesOut) => void;
  onSaved?: (file: MemoryFileOut) => void;
  onConflict?: (info: MemoryConflictInfo) => void;
  onLimitExceeded?: (info: MemoryLimitInfo) => void;
  onError?: (slug: string, error: unknown) => void;
}

const trimSlashes = (folder: string): string => folder.replace(/^\/+|\/+$/g, "");

export const memoryRoot = (notesFolder: string): string => `${trimSlashes(notesFolder)}/memory`;

export function memoryFilePath(notesFolder: string, slug: string): string {
  const root = memoryRoot(notesFolder);
  return slug === "MEMORY" ? `${root}/MEMORY.md` : `${root}/topics/${slug}.md`;
}

export function slugFromMemoryPath(notesFolder: string, path: string): string | null {
  const root = memoryRoot(notesFolder);
  if (path === `${root}/MEMORY.md`) return "MEMORY";
  const prefix = `${root}/topics/`;
  if (path.startsWith(prefix) && path.endsWith(".md")) {
    const slug = path.slice(prefix.length, -3);
    if (slug !== "" && !slug.includes("/")) return slug;
  }
  return null;
}

/** Read-only legacy profile note paths inspected during one-click migration (never created or written). */
export function legacyProfilePaths(notesFolder: string): string[] {
  const base = trimSlashes(notesFolder);
  return [`${base}/我的背景.md`, `${base}/My background.md`];
}

/**
 * Bidirectional Vault sync for canonical Markdown memory files (`<notes>/memory/MEMORY.md` and
 * `<notes>/memory/topics/<slug>.md`). Never generates legacy `我的背景.md`.
 */
export class MemoryVaultSync {
  private readonly baselines = new Map<string, MemoryBaseline>();
  private readonly pending = new Map<string, symbol>();
  private readonly timersMap = new Map<string, number>();
  private queue: Promise<unknown> = Promise.resolve();
  private gen = 0;
  private readonly timers: { set: (fn: () => void, ms: number) => number; clear: (id: number) => void };

  constructor(
    private readonly api: MemoryApi,
    private readonly port: MemoryVault,
    private readonly notesFolder: () => string,
    private readonly hooks: MemorySyncHooks = {},
    private readonly store: MemoryBaselineStore | null = null,
  ) {
    this.timers = hooks.timers ?? {
      set: (fn, ms) => window.setTimeout(fn, ms),
      clear: (id) => window.clearTimeout(id),
    };
  }

  /** Resets all account-scoped caches, pending debounce timers, and invalidates in-flight work. */
  reset(): void {
    this.gen++;
    for (const id of this.timersMap.values()) this.timers.clear(id);
    this.timersMap.clear();
    this.baselines.clear();
    this.pending.clear();
    this.queue = Promise.resolve();
  }

  pathFor(slug: string): string {
    return memoryFilePath(this.notesFolder(), slug);
  }

  /** Reads legacy `我的背景.md` / `My background.md` if present on disk (strictly read-only). */
  async readLegacyProfileMarkdown(): Promise<string | null> {
    for (const path of legacyProfilePaths(this.notesFolder())) {
      const content = await this.port.read(path);
      if (content !== null && content.trim() !== "") return content;
    }
    return null;
  }

  /** Pulls `MEMORY.md` and `topics/*.md` from the server and syncs them into the Vault. */
  pullAll(): Promise<MemoryFilesOut> {
    const gen = this.gen;
    return this.enqueue(async () => {
      if (gen !== this.gen) throw new Error("Account changed during memory sync");
      const out = await this.api.listFiles({ includeContent: true });
      if (gen !== this.gen) return out;
      for (const file of out.files) {
        if (file.content != null) await this.syncDownFile(gen, file);
      }
      if (gen === this.gen) this.hooks.onSynced?.(out);
      return out;
    });
  }

  /** Pulls a single memory file and ensures it exists in the Vault before opening it. */
  pullFile(slug: string): Promise<MemoryFileOut> {
    const gen = this.gen;
    return this.enqueue(async () => {
      if (gen !== this.gen) throw new Error("Account changed during memory pull");
      const file = await this.api.getFile(slug);
      if (gen !== this.gen) return file;
      if (file.content != null) await this.syncDownFile(gen, file);
      return file;
    });
  }

  /** Called by Obsidian `vault.on("modify")`: schedules a debounced PUT when a managed memory file changes. */
  edited(path: string): void {
    const slug = slugFromMemoryPath(this.notesFolder(), path);
    if (slug === null) return;
    const prev = this.timersMap.get(slug);
    if (prev !== undefined) this.timers.clear(prev);
    const gen = this.gen;
    const id = this.timers.set(() => {
      this.timersMap.delete(slug);
      if (gen === this.gen) void this.pushFile(slug).catch((e: unknown) => {
        if (gen === this.gen) this.hooks.onError?.(slug, e);
      });
    }, MEMORY_SAVE_MS);
    this.timersMap.set(slug, id);
  }

  /** Push only against a version whose content reached the Vault. */
  pushFile(slug: string): Promise<MemoryFileOut | null> {
    const gen = this.gen;
    return this.enqueue(() => this.doPushFile(gen, slug));
  }

  /**
   * One edit made in 个性化: on the server's newest text, then in the Vault. A hand edit not sent yet goes first; null =
   * it waits for his answer to a conflict, or `edit` found nothing to change.
   */
  update(slug: string, edit: (content: string) => string | null): Promise<MemoryFileOut | null> {
    const gen = this.gen;
    return this.enqueue(async () => {
      await this.doPushFile(gen, slug);
      if (gen !== this.gen || this.pending.has(slug)) return null;
      const file = await this.api.getFile(slug);
      await this.syncDownFile(gen, file);
      if (gen !== this.gen || this.pending.has(slug) || file.content == null) return null;
      const next = edit(file.content);
      if (next === null) return null;
      const saved = await this.api.putFile(slug, { content: next, expected_version: file.version, title: file.title });
      if (gen !== this.gen) return null;
      const out = { ...saved, content: saved.content ?? next };
      if (await this.port.replace(this.pathFor(slug), file.content, out.content) && gen === this.gen) this.accept(out, out.content);
      return out;
    });
  }

  private enqueue<T>(fn: () => Promise<T>): Promise<T> {
    const next = this.queue.then(fn, fn);
    this.queue = next.then(() => undefined, () => undefined);
    return next;
  }

  private accept(file: MemoryFileOut, content: string): void {
    const next: MemoryBaseline = { version: file.version, title: file.title, sha256: sha256(content) };
    const old = this.baseline(file.slug);
    this.baselines.set(file.slug, next);
    if (old?.version !== next.version || old.sha256 !== next.sha256) this.store?.save(file.slug, next);
    this.pending.delete(file.slug);
  }

  private baseline(slug: string): MemoryBaseline | undefined {
    return this.baselines.get(slug) ?? this.store?.load(slug);
  }

  private async syncDownFile(gen: number, file: MemoryFileOut): Promise<void> {
    if (gen !== this.gen || file.content == null) return;
    const path = this.pathFor(file.slug);
    const mine = await this.port.read(path);
    if (gen !== this.gen) return;
    const base = this.baseline(file.slug);
    if (mine === null) {
      await this.port.create(path, file.content);
    } else if (mine !== file.content) {
      if (sha256(mine) !== base?.sha256) {
        if (base?.version !== file.version || this.pending.has(file.slug)) this.conflict(gen, file.slug, mine, file);
        else this.edited(path);   // his edit alone (made while the plugin was off, or not sent yet)
        return;
      }
      if (!await this.port.replace(path, mine, file.content)) return;
    }
    if (gen === this.gen) this.accept(file, file.content);
  }

  private async latest(slug: string): Promise<MemoryFileOut | null> {
    try {
      return await this.api.getFile(slug);
    } catch (e) {
      if (e instanceof ApiError && e.status === 404) return null;
      throw e;
    }
  }

  private conflict(gen: number, slug: string, local: string, current: MemoryFileOut | null, detail = "Version conflict"): void {
    const ticket = Symbol();
    this.pending.set(slug, ticket);
    const version = current?.version ?? 0;
    this.hooks.onConflict?.({
      slug, localContent: local, current, detail,
      reloadServer: () => this.enqueue(async () => {
        if (gen !== this.gen || this.pending.get(slug) !== ticket) return null;
        const latest = await this.latest(slug);
        if (gen !== this.gen) return null;
        const path = this.pathFor(slug);
        const disk = await this.port.read(path);
        if (gen !== this.gen || disk == null) return null;
        if (disk !== local || latest?.content == null || latest.version !== version) {
          this.conflict(gen, slug, disk, latest);
          return null;
        }
        if (!await this.port.replace(path, local, latest.content) || gen !== this.gen) return null;
        this.accept(latest, latest.content);
        return latest;
      }),
      forceSave: () => this.enqueue(() => this.doPushFile(gen, slug, {
        ticket, local, version, content: local, force: true,
      })),
    });
  }

  private async doPushFile(
    gen: number,
    slug: string,
    confirmation?: { ticket: symbol; local: string; version: number; content: string; force?: boolean },
  ): Promise<MemoryFileOut | null> {
    if (gen !== this.gen || (confirmation && this.pending.get(slug) !== confirmation.ticket)) return null;
    const path = this.pathFor(slug);
    const disk = await this.port.read(path);
    if (gen !== this.gen || disk == null) return null;
    const base = this.baseline(slug);
    const version = confirmation?.version ?? base?.version;
    if (!confirmation && sha256(disk) === base?.sha256 && !this.pending.has(slug)) return null;

    // A cold Vault copy may predate erasure. Never infer authorization to recreate it from a 404.
    if (version === undefined || (confirmation ? disk !== confirmation.local : this.pending.has(slug))) {
      const remote = await this.latest(slug);
      if (gen !== this.gen) return null;
      if (remote?.content === disk) this.accept(remote, disk);
      else this.conflict(gen, slug, disk, remote);
      return null;
    }
    const content = confirmation?.content ?? disk;
    try {
      const saved = await this.api.putFile(slug, {
        content, expected_version: version,
        ...(base && !confirmation?.force ? { title: base.title } : {}),
        ...(confirmation?.force ? { force: true } : {}),
      });
      if (gen !== this.gen) return null;
      const canonical = saved.content ?? content;
      if (disk !== canonical && !await this.port.replace(path, disk, canonical)) return null;
      if (gen !== this.gen) return null;
      this.accept(saved, canonical);
      this.hooks.onSaved?.(saved);
      return saved;
    } catch (e) {
      if (gen !== this.gen) return null;
      if (e instanceof MemoryVersionConflictError) {
        this.conflict(gen, slug, disk, e.current, e.detail);
        return null;
      }
      if (e instanceof MemoryLimitExceededError) {
        const ticket = Symbol();
        this.pending.set(slug, ticket);
        this.hooks.onLimitExceeded?.({
          slug, localContent: content, detail: e.detail, reason: e.reason, mergeDiff: e.mergeDiff,
          applyMerge: () => this.enqueue(() => this.doPushFile(gen, slug, {
            ticket, local: disk, content: e.mergeDiff.proposed_content, version,
          })),
        });
        return null;
      }
      throw e;
    }
  }
}
