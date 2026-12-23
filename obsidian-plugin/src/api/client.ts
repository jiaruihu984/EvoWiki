import { ApiError, apiErrorOf } from "./errors";
import type { CreateUserIn, UserOut } from "../generated/service";
import { tr } from "../i18n";

export interface HttpRequest { method: "GET" | "POST" | "DELETE"; url: string; headers: Record<string, string>; body?: string }
interface HttpResponse { status: number; text: string }
/** Resolves with any HTTP status; throws OfflineError only when the server is unreachable. */
export interface JsonTransport { request(req: HttpRequest): Promise<HttpResponse> }
/** Calls onChunk with decoded text for 2xx bodies; for other statuses resolves with the body as `text`. */
export interface StreamTransport {
  stream(req: HttpRequest & { signal?: AbortSignal }, onChunk: (text: string) => void): Promise<HttpResponse>;
}
export interface ClientConfig { baseUrl: string; userId: string }
/** Any transport that sends a JSON request with one of the methods `M` (JsonTransport, wiki/api.ts WikiHttp). */
interface JsonRequester<M extends string> {
  request(req: { method: M; url: string; headers: Record<string, string>; body?: string; timeoutMs?: number }): Promise<HttpResponse>;
}

/**
 * One JSON request, the one every client makes: X-EvoWiki-User, a JSON body when given; non-2xx → ApiError (apiErrorOf),
 * 204 → undefined, a body that is not JSON → `badJson` (default ApiError). Unreachable → the transport's OfflineError.
 */
export async function jsonCall<T, M extends string>(http: JsonRequester<M>, config: ClientConfig, method: M, path: string,
  body?: unknown, badJson: (status: number, text: string) => Error = (s, t) => new ApiError(s, `invalid JSON response: ${t.slice(0, 200)}`),
  timeoutMs?: number): Promise<T> {
  const headers: Record<string, string> = { "X-EvoWiki-User": config.userId };
  if (body !== undefined) headers["Content-Type"] = "application/json";
  const res = await http.request({ method, url: config.baseUrl + path, headers, ...(body === undefined ? {} : { body: JSON.stringify(body) }),
    ...(timeoutMs === undefined ? {} : { timeoutMs }) });
  if (res.status < 200 || res.status >= 300) throw apiErrorOf(res.status, res.text);
  if (res.status === 204) return undefined as T;
  try { return JSON.parse(res.text) as T; } catch { throw badJson(res.status, res.text); }
}

/**
 * The account calls: GET /me with the configured user (X-EvoWiki-User) and POST /users (the account check registers an
 * unknown user id). The wiki, the assistant and 用量 have their own clients (wiki/api.ts, assistant/client.ts,
 * wiki/usage.ts) on the transports above.
 */
export class EvoWikiClient {
  /** `pluginVersion`: this plugin's manifest version; the service must report the same major.minor release. */
  constructor(private readonly config: () => ClientConfig, private readonly http: JsonTransport, private readonly pluginVersion: string,
    private readonly windows = process.platform === "win32") {}

  me(): Promise<UserOut> { return this.call("GET", "/me"); }
  /** Throws for an incompatible service; resolves with a mild update hint when only the patch release differs. */
  async checkServer(): Promise<string | null> {
    const health = await this.call<{ version?: string; protocol_version?: unknown; code_version?: unknown }>("GET", "/health");
    this.onBuild?.(buildOf(health));
    const check = versionCheck(health.version, this.pluginVersion, this.windows);
    if (check?.blocking) throw new ApiError(409, check.text, "version_mismatch");
    await this.call("GET", "/health/ready");
    return check?.text ?? null;
  }
  /** GET /health's build (C1: protocol_version, code_version). Absent fields stay absent (an older service). */
  async build(): Promise<{ protocol_version?: number; code_version?: string }> {
    return buildOf(await this.call<{ protocol_version?: unknown; code_version?: unknown }>("GET", "/health"));
  }
  /** Told every build the account check's /health reports (main.ts: the connection monitor remembers the first). */
  onBuild: ((b: { protocol_version?: number; code_version?: string }) => void) | null = null;
  createUser(body: CreateUserIn): Promise<UserOut> { return this.call("POST", "/users", body); }
  /** His window is in front of him: the Bot works only for someone who is there (contracts.bot_settings.bot_serves). */
  seen(): Promise<void> { return this.call("POST", "/me/seen"); }

  private call<T>(method: "GET" | "POST", path: string, body?: unknown): Promise<T> {
    return jsonCall<T, "GET" | "POST">(this.http, this.config(), method, path, body);
  }
}

function buildOf(h: { protocol_version?: unknown; code_version?: unknown }): { protocol_version?: number; code_version?: string } {
  return { ...(typeof h.protocol_version === "number" ? { protocol_version: h.protocol_version } : {}),
    ...(typeof h.code_version === "string" ? { code_version: h.code_version } : {}) };
}

type Version = { core: number[]; pre: string };
function parseVersion(v: string): Version | null {
  const m = /^v?(\d+)\.(\d+)\.(\d+)(?:-([0-9A-Za-z.-]+))?(?:\+[0-9A-Za-z.-]+)?$/.exec(v.trim());
  return m ? { core: [Number(m[1]), Number(m[2]), Number(m[3])], pre: m[4] ?? "" } : null;
}
/** < 0: a is older. A prerelease is older than its release; prereleases compare as text. */
function compareVersions(a: Version, b: Version): number {
  const d = a.core.map((n, i) => n - b.core[i]!).find((x) => x !== 0);
  if (d !== undefined) return d;
  if (a.pre === b.pre) return 0;
  if (!a.pre || !b.pre) return a.pre ? -1 : 1;
  return a.pre < b.pre ? -1 : 1;
}

/**
 * Null when both are the same release. Another major.minor (or an unreadable or missing version) blocks with the fix; another
 * patch or prerelease of the same major.minor only hints at an update. The fix names the tray only on Windows.
 */
export function versionCheck(service: string | undefined, plugin: string, windows: boolean): { blocking: boolean; text: string } | null {
  if (service === plugin) return null;
  const os = windows ? "" : ".other";
  const a = typeof service === "string" ? parseVersion(service) : null, b = parseVersion(plugin);
  if (a === null || b === null) return { blocking: true, text: tr(`api.version.serviceUnknown${os}`, { plugin }) };
  const order = compareVersions(a, b);
  if (order === 0) return null;
  if (a.core[0] === b.core[0] && a.core[1] === b.core[1]) return { blocking: false, text: tr("api.version.patch", { service, plugin }) };
  return { blocking: true, text: tr(`${order < 0 ? "api.version.serviceOlder" : "api.version.pluginOlder"}${os}`, { service, plugin }) };
}
