import { ApiError, apiErrorOf } from "../api/errors";
import type { WikiConfig, WikiHttp, WikiHttpRequest } from "./api";

export interface MemoryFileOut {
  slug: string;
  kind: "index" | "topic";
  title: string;
  version: number;
  sha256: string;
  updated_by: string;
  updated_at: string;
  content?: string | null;
}

export interface AutoDreamStateOut {
  last_run_at: string | null;
  watermark_seq: number;
  watermark_at: string | null;
  watermark_session_id: string;
  last_status: string;
  running: boolean;
}

export interface MemoryFilesOut {
  migrated: boolean;
  autodream: AutoDreamStateOut;
  files: MemoryFileOut[];
}

export interface MemoryFilePutIn {
  content: string;
  expected_version: number;
  title?: string;
  force?: boolean;
}

export interface MemoryMergeDiff {
  proposed_content: string;
  diff: string;
  current_lines: number;
  max_lines: number;
  pinned_entries: number;
  max_pinned_entries: number;
  pinned_tokens: number;
  max_pinned_tokens: number;
}

export interface UnknownSectionOut {
  heading: string;
  lines: string[];
}

export interface MemoryMigrationPreviewOut {
  /** Local-only read-only preview. Never sent before the user confirms. */
  localPreview?: string;
  user_id: string;
  vault_id: string;
  migrated: boolean;
  migration_status: string;
  has_legacy_data: boolean;
  uses_autodream: boolean;
  source_version: string;
  target_baseline_sha: string;
  mapped_pinned_lines: string[];
  unknown_sections: UnknownSectionOut[];
  skipped_derived_sections: string[];
  conflicts: string[];
  candidate_content: string;
  candidate_sha256: string;
  parity_ok: boolean;
}

export interface MemoryMigrationExecuteIn {
  vault_id?: string;
  legacy_markdown?: string;
  expected_baseline_sha?: string;
  mode?: "auto" | "migrate" | "initialize_new_user";
}

export interface MemoryMigrationResultOut {
  status: "completed" | "already_completed" | "conflict";
  user_id: string;
  vault_id: string;
  migrated: boolean;
  memory_sha256: string;
  conflicts: string[];
  unknown_sections: UnknownSectionOut[];
}

export class MemoryVersionConflictError extends ApiError {
  readonly current: MemoryFileOut | null;
  constructor(detail: string, current: MemoryFileOut | null) {
    super(409, detail, "version_conflict");
    this.name = "MemoryVersionConflictError";
    this.current = current;
  }
}

export class MemoryLimitExceededError extends ApiError {
  readonly reason: string | undefined;
  readonly mergeDiff: MemoryMergeDiff;
  constructor(detail: string, mergeDiff: MemoryMergeDiff, reason?: string) {
    super(409, detail, "memory_limit_exceeded");
    this.name = "MemoryLimitExceededError";
    this.reason = reason;
    this.mergeDiff = mergeDiff;
  }
}

export interface MemoryApi {
  listFiles(opts?: { includeContent?: boolean; kind?: "index" | "topic"; slug?: string }): Promise<MemoryFilesOut>;
  getFile(slug: string): Promise<MemoryFileOut>;
  putFile(slug: string, body: MemoryFilePutIn): Promise<MemoryFileOut>;
  getMigration(vaultId?: string): Promise<MemoryMigrationPreviewOut>;
  executeMigration(body?: MemoryMigrationExecuteIn): Promise<MemoryMigrationResultOut>;
}

const enc = encodeURIComponent;

function parseObject(text: string): Record<string, unknown> | null {
  try {
    const raw: unknown = JSON.parse(text);
    return raw !== null && typeof raw === "object" && !Array.isArray(raw) ? (raw as Record<string, unknown>) : null;
  } catch {
    return null;
  }
}

/** Unwraps either top-level `{ code, ... }` or FastAPI's `{ detail: { code, ... } }`. */
function unwrapConflictPayload(text: string): Record<string, unknown> | null {
  const top = parseObject(text);
  if (!top) return null;
  if (typeof top.code === "string") return top;
  if (top.detail !== null && typeof top.detail === "object" && !Array.isArray(top.detail)) {
    const nested = top.detail as Record<string, unknown>;
    if (typeof nested.code === "string") return nested;
  }
  return null;
}

function isMergeDiff(x: unknown): x is MemoryMergeDiff {
  if (x === null || typeof x !== "object" || Array.isArray(x)) return false;
  const o = x as Record<string, unknown>;
  return typeof o.proposed_content === "string" && typeof o.diff === "string";
}

function isMemoryFileOut(x: unknown): x is MemoryFileOut {
  if (x === null || typeof x !== "object" || Array.isArray(x)) return false;
  const o = x as Record<string, unknown>;
  return typeof o.slug === "string" && typeof o.version === "number";
}

/** Client for `/assistant/memory/*` (MEMORY.md, topics/*.md, migration, manual AutoDream). */
export class MemoryFilesClient implements MemoryApi {
  constructor(private readonly config: () => WikiConfig, private readonly http: WikiHttp) {}

  listFiles(opts: { includeContent?: boolean; kind?: "index" | "topic"; slug?: string } = {}): Promise<MemoryFilesOut> {
    const q = new URLSearchParams();
    q.set("include_content", String(opts.includeContent ?? true));
    if (opts.kind !== undefined) q.set("kind", opts.kind);
    if (opts.slug !== undefined) q.set("slug", opts.slug);
    return this.requestJson<MemoryFilesOut>("GET", `/assistant/memory/files?${q.toString()}`);
  }

  getFile(slug: string): Promise<MemoryFileOut> {
    return this.requestJson<MemoryFileOut>("GET", `/assistant/memory/files/${enc(slug)}`);
  }

  async putFile(slug: string, body: MemoryFilePutIn): Promise<MemoryFileOut> {
    const wire: Record<string, unknown> = { content: body.content };
    wire.expected_version = body.expected_version;
    if (body.title !== undefined) wire.title = body.title;
    if (body.force === true) wire.force = true;
    const res = await this.raw("PUT", `/assistant/memory/files/${enc(slug)}`, wire);
    if (res.status >= 200 && res.status < 300) return this.parseJson<MemoryFileOut>(res.status, res.text);
    if (res.status === 409) {
      const payload = unwrapConflictPayload(res.text);
      if (payload?.code === "version_conflict") {
        const detail = typeof payload.detail === "string" ? payload.detail : "Version conflict";
        const current = isMemoryFileOut(payload.current) ? payload.current : null;
        throw new MemoryVersionConflictError(detail, current);
      }
      if (payload?.code === "memory_limit_exceeded" && isMergeDiff(payload.merge_diff)) {
        const detail = typeof payload.detail === "string" ? payload.detail : "Memory limit exceeded";
        const reason = typeof payload.reason === "string" ? payload.reason : undefined;
        throw new MemoryLimitExceededError(detail, payload.merge_diff, reason);
      }
    }
    throw apiErrorOf(res.status, res.text);
  }

  getMigration(vaultId?: string): Promise<MemoryMigrationPreviewOut> {
    const qs = vaultId ? `?vault_id=${enc(vaultId)}` : "";
    return this.requestJson<MemoryMigrationPreviewOut>("GET", `/assistant/memory/migration${qs}`);
  }

  async executeMigration(body: MemoryMigrationExecuteIn = {}): Promise<MemoryMigrationResultOut> {
    const wire: Record<string, unknown> = {};
    if (body.vault_id !== undefined) wire.vault_id = body.vault_id;
    if (body.legacy_markdown !== undefined) wire.legacy_markdown = body.legacy_markdown;
    if (body.expected_baseline_sha !== undefined) wire.expected_baseline_sha = body.expected_baseline_sha;
    wire.mode = body.mode ?? "auto";
    const res = await this.raw("POST", "/assistant/memory/migration", wire);
    if (res.status >= 200 && res.status < 300) return this.parseJson<MemoryMigrationResultOut>(res.status, res.text);
    if (res.status === 409) {
      const parsed = parseObject(res.text);
      if (parsed?.status === "conflict") return parsed as unknown as MemoryMigrationResultOut;
    }
    throw apiErrorOf(res.status, res.text);
  }


  private async requestJson<T>(method: WikiHttpRequest["method"], path: string, body?: unknown, timeoutMs?: number): Promise<T> {
    const res = await this.raw(method, path, body, timeoutMs);
    if (res.status < 200 || res.status >= 300) throw apiErrorOf(res.status, res.text);
    return this.parseJson<T>(res.status, res.text);
  }

  private raw(method: WikiHttpRequest["method"], path: string, body?: unknown, timeoutMs?: number) {
    const cfg = this.config();
    const headers: Record<string, string> = { "X-EvoWiki-User": cfg.userId };
    let wireBody: string | undefined;
    if (body !== undefined) {
      headers["Content-Type"] = "application/json";
      wireBody = JSON.stringify(body);
    }
    return this.http.request({
      method,
      url: cfg.baseUrl + path,
      headers,
      ...(wireBody !== undefined ? { body: wireBody } : {}),
      ...(timeoutMs !== undefined ? { timeoutMs } : {}),
    });
  }

  private parseJson<T>(status: number, text: string): T {
    try {
      return JSON.parse(text) as T;
    } catch {
      throw new ApiError(status, `invalid JSON response: ${text.slice(0, 200)}`);
    }
  }
}
