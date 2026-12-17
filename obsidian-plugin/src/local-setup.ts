import { spawn } from "node:child_process";
import { realpath } from "node:fs/promises";
import { isAbsolute, join, normalize } from "node:path";
import type { UiLanguage } from "./i18n";

export interface LocalSetupMetadata { root: string; executable: string; args: string[] }
export interface ProviderStatus { id: string; provider_name: string; configured: boolean; base_url: string; model: string; models: string[] }
export interface LocalSetupResult {
  ok: boolean; code: string; revision: string; providers: ProviderStatus[]; selected_provider: string | null;
  errors: { field: string; code: string }[]; restart: { state: string; port: number | null };
  local_options?: { forge_enabled: boolean; backup_directory: string; backup_keep: number };
  model_catalog?: { provider: string; models: string[]; levels: Record<string, string[]> };
}
export interface LocalSetupRequest {
  op: "status" | "check" | "apply" | "models"; language: UiLanguage; expected_revision?: string;
  provider?: string; api_key?: string; clear_key?: boolean; base_url?: string;
  model?: string; models?: string[]; prices_file?: string;
  forge_enabled?: boolean; backup_directory?: string; backup_keep?: number;
}
/** Safety invariants only: absolute paths, the instance's own scripts/evowiki_run.py, the `setup` subcommand last. */
export function parseLocalSetup(value: unknown): LocalSetupMetadata | null {
  if (!value || typeof value !== "object") return null;
  const m = value as Record<string, unknown>;
  if (typeof m.root !== "string" || typeof m.executable !== "string" || !isAbsolute(m.root) || !isAbsolute(m.executable)
    || !Array.isArray(m.args) || !m.args.every((arg) => typeof arg === "string")) return null;
  const args = m.args;
  if (args[args.length - 1] !== "setup" || setupScript(m.root, args) === null) return null;
  return { root: m.root, executable: m.executable, args };
}
const setupScript = (root: string, args: string[]): string | null =>
  args.find((arg) => isAbsolute(arg) && normalize(arg) === normalize(join(root, "scripts", "evowiki_run.py"))) ?? null;

/** A helper failure: `message` is the code; `detail` is the redacted end of the helper's stderr (console and 详情 only). */
export class LocalSetupError extends Error {
  constructor(code: string, readonly detail = "", readonly path = "") { super(code); }
}
const STDERR_TAIL = 4096;
// Short operations get a short deadline; apply waits for the backend restart (the helper allows it 600 s).
const TIMEOUT_MS: Record<LocalSetupRequest["op"], number> = { status: 90_000, check: 90_000, models: 90_000, apply: 660_000 };
export function redactSetupLog(text: string, secrets: string[] = []): string {
  let out = text;
  for (const secret of secrets) if (secret.length >= 4) out = out.split(secret).join("[REDACTED]");
  return out
    .replace(/((?:api[_-]?key|token|secret|password|authorization)["']?\s*[:=]\s*["']?)(?:Bearer\s+)?[^\s"',]+/gi, "$1[REDACTED]")
    .replace(/\b(?:sk|ak|pk)-[A-Za-z0-9_-]{8,}/g, "[REDACTED]");
}

const runningInstances = new Set<string>();

/** Native desktop pipe only. Keys never enter argv or plugin storage; stderr is kept only redacted. */
export class LocalSetupClient {
  constructor(private readonly metadata: LocalSetupMetadata) {}
  async request(request: LocalSetupRequest): Promise<LocalSetupResult> {
    const m = parseLocalSetup(this.metadata);
    if (!m) throw new LocalSetupError("local_setup_invalid_instance");
    const scriptArg = setupScript(m.root, m.args)!;
    let root: string, script: string;
    try { [root, script] = await Promise.all([realpath(m.root), realpath(scriptArg)]); } catch { throw new LocalSetupError("local_setup_missing_instance", "", m.root); }
    if (normalize(script).toLowerCase() !== normalize(join(root, "scripts", "evowiki_run.py")).toLowerCase()) throw new LocalSetupError("local_setup_invalid_instance");
    const instance = normalize(root).toLowerCase();
    if (runningInstances.has(instance)) throw new LocalSetupError("local_setup_in_progress");
    runningInstances.add(instance);
    const secrets = request.api_key ? [request.api_key] : [];
    return new Promise((resolve, reject) => {
      const child = spawn(m.executable, m.args, { cwd: root, shell: false, windowsHide: true, stdio: ["pipe", "pipe", "pipe"], env: { ...process.env, PYTHONUTF8: "1", PYTHONIOENCODING: "utf-8" } });
      let output = ""; let stderr = ""; let settled = false;
      const tail = (): string => redactSetupLog(stderr, secrets).slice(-STDERR_TAIL);
      const fail = (code: string, path = ""): void => {
        if (settled) return;
        settled = true; window.clearTimeout(timeout);
        const detail = tail();
        if (detail) console.warn(`EvoWiki: local setup helper failed (${code})\n${detail}`);
        reject(new LocalSetupError(code, detail, path));
      };
      const timeout = window.setTimeout(() => { fail("local_setup_timeout"); child.kill(); runningInstances.delete(instance); }, TIMEOUT_MS[request.op]);
      child.on("error", () => { runningInstances.delete(instance); fail("local_setup_could_not_start", m.executable); });
      child.stdin.on("error", () => fail("local_setup_pipe_failed"));
      child.stdout.setEncoding("utf8");
      child.stdout.on("data", (chunk: string) => { output += chunk; if (output.length > 1_000_000) { child.kill(); fail("local_setup_invalid_response"); } });
      child.stderr.setEncoding("utf8");
      child.stderr.on("data", (chunk: string) => { stderr = (stderr + chunk).slice(-4 * STDERR_TAIL); });
      child.on("close", () => {
        runningInstances.delete(instance);
        if (settled) return;
        try {
          const result = JSON.parse(output) as LocalSetupResult;
          if (typeof result.ok !== "boolean" || typeof result.code !== "string" || !Array.isArray(result.errors)) throw new Error();
          const catalog = result.model_catalog;
          if (catalog && (!result.ok || catalog.provider !== request.provider
            || !Array.isArray(catalog.models) || !catalog.models.every(model => typeof model === "string" && model.length > 0)
            || !catalog.levels || typeof catalog.levels !== "object" || Array.isArray(catalog.levels)
            || !Object.values(catalog.levels).every(levels => Array.isArray(levels) && levels.every(level => typeof level === "string")))) throw new Error();
          settled = true; window.clearTimeout(timeout); resolve(result);
        } catch { fail("local_setup_invalid_response"); }
      });
      child.stdin.end(JSON.stringify(request));
    });
  }
}
