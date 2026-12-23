/** The assistant controller's model picker. */
import { tr } from "../../i18n";
import { ApiError, OfflineError } from "../../api/errors";
import type { ModelPort } from "../client";
import type { ModelIn, ModelsOut } from "../types";
import { ewNotice } from "../../ui/ew-notice";
import { ASSISTANT_COPY } from "../copy";
import type { ControllerContext } from "./context";

export class ModelPicker {
  constructor(private readonly ctx: ControllerContext) {}

  /** Reads the picker's models (each open re-reads them: a key topped up or refused since shows as it is now). */
  async loadModels(): Promise<void> {
    const api = this.ctx.deps.api;
    if (!this.ctx.sessions.live() || !api.listModels || this.ctx.modelPicking) return;
    const seq = ++this.ctx.modelsSeq;
    const who = this.ctx.sessions.whoKey();
    const gen = this.ctx.sessions.accountGen();
    this.ctx.modelsLoading = true;
    try {
      const out = await api.listModels();
      if (seq === this.ctx.modelsSeq && this.ctx.sessions.sameAccount(who, gen) && this.ctx.sessions.live()) {
        this.ctx.models = out;
        this.ctx.modelsError = undefined;
      }
    } catch (error) {
      if (seq !== this.ctx.modelsSeq || !this.ctx.sessions.sameAccount(who, gen) || !this.ctx.sessions.live()) return;
      if (this.ctx.models) ewNotice(tr("runtime.modelsFailed"));
      else {
        this.ctx.modelsError = error instanceof OfflineError ? "offline" : "failed";
        this.ctx.modelsOpen = false;
      }
    } finally {
      if (seq === this.ctx.modelsSeq) {
        this.ctx.modelsLoading = false;
        if (this.ctx.sessions.sameAccount(who, gen) && this.ctx.sessions.live()) this.ctx.notify();
      }
    }
  }

  /** Refreshes the open panel's model catalog (e.g. after API keys change in settings). Accepts an already-fetched catalog or reloads from the server. */
  async refreshModels(out?: ModelsOut): Promise<void> {
    if (!this.ctx.sessions.live() || this.ctx.modelPicking) return;
    if (out !== undefined) {
      this.ctx.modelsSeq++;
      this.ctx.modelsLoading = false;
      this.ctx.models = out;
      this.ctx.modelsError = undefined;
      this.ctx.notify();
      return;
    }
    await this.loadModels();
  }

  /** The picker's menu: open (re-reading the models) or closed; no argument toggles. */
  toggleModels(open?: boolean): void {
    const next = open ?? !this.ctx.modelsOpen;
    if (next === this.ctx.modelsOpen) return;
    this.ctx.modelsOpen = next;
    if (next) void this.loadModels();
    this.ctx.notify();
  }

  /** A model or a thinking level picked in the menu: the next turn uses it. A refused pick says why and keeps what was. */
  async pickModel(pick: ModelIn): Promise<void> {
    const client = this.modelClient();
    if (this.ctx.modelPicking) return;
    this.ctx.modelsOpen = false;
    this.ctx.notify();
    const m = this.ctx.models;
    const same = (pick.model === undefined || pick.model === null || pick.model === m?.current)
      && (pick.reasoning === undefined || pick.reasoning === null || pick.reasoning === m?.reasoning);
    if (!this.ctx.sessions.live() || !client || same) return;
    const chosen = m?.models.find((x) => x.id === (pick.model ?? m.current));
    if (!chosen?.available || (pick.reasoning != null && !chosen.levels.some((l) => l.reasoning === pick.reasoning))) return;
    const who = this.ctx.sessions.whoKey();
    try {
      await client.pickModel(pick);
    } catch (e) {
      if (who === this.ctx.sessions.whoKey() && this.ctx.sessions.live()) ewNotice(e instanceof ApiError && e.status === 409 && e.detail.trim() !== "" ? e.detail : ASSISTANT_COPY.modelPickFailed);
    }
  }

  /** Both settings and the composer publish the server-confirmed assistant pick to open panels. */
  modelClient(): ModelPort | null {
    const api = this.ctx.deps.api;
    if (!api.listModels || !api.pickModel) return null;
    const post = api.pickModel.bind(api);
    return {
      listModels: api.listModels.bind(api),
      pickModel: async (pick) => {
        // A different area's response describes that area's pick at the top level.
        if (pick.area && pick.area !== "assistant" && pick.area !== "all") return post(pick);
        const seq = ++this.ctx.modelsSeq;
        const who = this.ctx.sessions.whoKey();
        this.ctx.modelPicking = true;
        this.ctx.modelsLoading = false;
        this.ctx.notify();
        try {
          const out = await post(pick);
          if (seq === this.ctx.modelsSeq && who === this.ctx.sessions.whoKey() && this.ctx.sessions.live()) this.ctx.models = out;
          return out;
        } finally {
          if (seq === this.ctx.modelsSeq) { this.ctx.modelPicking = false; this.ctx.notify(); }
        }
      },
    };
  }
}
