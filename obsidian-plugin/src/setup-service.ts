import { jsonCall } from "./api/client";
import type { ModelsOut } from "./generated/assistant";
import type { WikiConfig, WikiHttp } from "./wiki/api";
interface ForgePermissions {
  tool: boolean; patch: boolean; requested_tool: boolean; requested_patch: boolean; global_allowed: boolean; blockers: string[];
}
export interface SetupSnapshot {
  model_configured: boolean;
  rsi: { on: boolean; available: boolean; blockers: string[] };
  forge: ForgePermissions;
  background: { paused: boolean; includes_memory: boolean; idle_write: boolean };
  backup: { enabled: boolean; directory: string | null; keep: number; every_seconds: number };
  usage_timezone: string;
}
/** Contract C2: one provider as GET /wiki/setup/providers lists it. `key_tail` is masked (`AIza...x9K2`), null without a key. */
export interface ProviderKeyOut {
  id: string; provider_name: string; configured: boolean; key_tail: string | null;
  /** Connectivity: `ok` reachable, `rejected` 401/403, `unreachable` network/5xx, `unchecked` not probed yet, `incomplete` missing model/fields, `response_error` truncated/parse_error/empty/refusal. */
  status: "ok" | "rejected" | "unreachable" | "unchecked" | "incomplete" | "response_error";
  status_detail?: string | null; base_url?: string | null; model?: string | null;
}
/** Contract C2: POST /wiki/setup/providers adds / changes (`api_key`, `base_url`, `model`) or removes (`remove`) one provider's key. */
export interface ProviderKeyIn { provider: string; api_key?: string; base_url?: string; model?: string; remove?: boolean }
interface ProviderKeysOut { providers: ProviderKeyOut[]; persisted?: boolean; persist_warning?: string | null }
/** What the settings 「API Key 与模型厂商」 panel needs of the server (contracts C2 / C3). */
export interface ProviderKeyPort {
  listProviders(): Promise<ProviderKeysOut>;
  saveProvider(body: ProviderKeyIn): Promise<ProviderKeysOut>;
  /** Re-reads the model catalog after a key changed (contract C3). */
  refreshModels(): Promise<ModelsOut>;
}

export class SetupService implements Omit<ProviderKeyPort, "refreshModels"> {
  constructor(private readonly config: () => WikiConfig, private readonly http: WikiHttp) {}
  get(): Promise<SetupSnapshot> { return jsonCall(this.http, this.config(), "GET", "/wiki/setup"); }
  forge(body: { tool: boolean; patch: boolean }): Promise<ForgePermissions> { return jsonCall(this.http, this.config(), "PUT", "/wiki/setup/forge", body); }
  listProviders(): Promise<ProviderKeysOut> { return jsonCall(this.http, this.config(), "GET", "/wiki/setup/providers"); }
  saveProvider(body: ProviderKeyIn): Promise<ProviderKeysOut> { return jsonCall(this.http, this.config(), "POST", "/wiki/setup/providers", body); }
}
