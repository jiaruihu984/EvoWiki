/**
 * 个性化 (tab id "engine"): its reads (engine, the teaching spec, prompts), 提示词设置's 保存 / 恢复默认, and 活动记录's
 * RSI changes (results in rsiNote: 撤销, 采用 / 不要 a code change). The preference writes are controller/personal.ts.
 */
import { ApiError, OfflineError, validationText } from "../../api/errors";
import { WIKI_COPY } from "../copy";
import { PROMPT_COPY } from "../prompt-copy";
import { errorText } from "../format";
import { ENGINE_COPY } from "../engine-copy";
import { rsiErrorText, undoneNotice } from "../rsi-changes";
import type { PromptStepOut } from "../schema";
import type { ResultNote, WikiState } from "../state";
import { refreshText, bad } from "./helpers";
import type { WikiCore } from "./core";
import type { Reads } from "./reads";

/** The Bot's, 资料's, and memory's parts of 个性化, and the materials drafts (the facade wires them). */
interface EngineHooks {
  botLoadEngine(): Promise<void>;
  botLoadActions(): Promise<void>;
  sourcesLoad(): Promise<void>;
  memoryLoad(): Promise<void>;
  reviseRow(id: string): { pageId: string | null } | null;
  reviseDecide(actionId: string, op: "approve" | "reject" | "undo"): Promise<void>;
}

export type SettingSection =
  | "engine"
  | "prompts"
  | "rsiSwitch"
  | "rsiInboxPref"
  | "botSettings";

const LAB_404_SECTIONS = new Set<Exclude<SettingSection, "botSettings">>([
  "rsiSwitch",
  "rsiInboxPref",
]);

export class Engine {
  constructor(private readonly core: WikiCore, private readonly reads: Reads, private readonly h: EngineHooks) {}

  /** Bumped by every 个性化 read: an older read's answer is dropped. */
  private settingSeq = {
    engine: 0,
    prompts: 0,
    rsiSwitch: 0,
    rsiInboxPref: 0,
  };
  private rsiSwitchWriteSeq = 0;
  private rsiInboxWriteSeq = 0;
  private readonly promptStepSeq = new Map<string, number>();

  /** Read only the setting being opened or retried. Concurrent reads of other sections finish independently. */
  async loadSetting(section: Exclude<SettingSection, "botSettings">, keepLoaded = false): Promise<void> {
    if (this.core.disposed) return;
    const seq = ++this.settingSeq[section];
    const live = (): boolean => !this.core.disposed && this.settingSeq[section] === seq;
    if (!this.core.deps.configured()) {
      this.core.set({ [section]: { kind: "error", message: WIKI_COPY.needsSettings } });
      return;
    }
    if (!keepLoaded || this.core.state[section].kind !== "ready") this.core.set({ [section]: { kind: "loading" } });
    const api = this.core.deps.api;
    try {
      const patch = await this.core.call(async (): Promise<Partial<WikiState>> => {
        switch (section) {
          case "engine": return { engine: { kind: "ready", value: await api.engine() } };
          case "prompts": return { prompts: { kind: "ready", value: await api.prompts() } };
          case "rsiSwitch": return { rsiSwitch: { kind: "ready", value: (await api.rsiSwitch()).on } };
          case "rsiInboxPref": return { rsiInboxPref: { kind: "ready", value: await api.rsiInboxPreferences() } };
        }
      });
      if (live()) this.core.set(patch);
    } catch (e) {
      if (!live()) return;
      if (e instanceof ApiError && e.status === 404 && LAB_404_SECTIONS.has(section)) {
        this.core.set({ [section]: { kind: "unavailable" } });
      } else if (this.core.state[section].kind !== "ready") {
        this.core.set({ [section]: { kind: "error", message: errorText(e) } });
      }
    }
  }

  /**
   * 个性化: GET /wiki/engine, prompts, rsiSwitch, rsiInboxPref, memory files, Bot, and sources in parallel.
   * Unconfigured: nothing is sent.
   */
  async loadEngine(): Promise<void> {
    if (this.core.disposed) return;
    if (!this.core.deps.configured()) {
      const error = { kind: "error" as const, message: WIKI_COPY.needsSettings };
      this.core.set({ engine: error, prompts: error, memory: error });
      return;
    }
    await Promise.all([
      this.loadSetting("engine", true),
      this.loadSetting("prompts", true),
      this.loadSetting("rsiSwitch", true),
      this.loadSetting("rsiInboxPref", true),
      this.h.memoryLoad(),
      this.h.botLoadEngine(),
      this.h.sourcesLoad(),
    ]);
  }

  /** A failed save's notice: a 422 says its own plain reason (its list of messages joined), anything else the usual line. */
  private promptFailure(e: unknown): string {
    return e instanceof ApiError && e.status === 422 && e.detail.trim() !== "" ? validationText(e.detail) : errorText(e);
  }

  /** After a prompt / rules write: 活动记录's changes and the Bot's actions are read again together, quietly (the new ledger row). */
  rereadChanges(): void {
    void Promise.all([this.rereadRsi(), this.h.botLoadActions()]);
  }

  /** Puts one step's answer into the shown list (a list not read yet stays as it is). */
  private setPromptStep(out: PromptStepOut): void {
    const p = this.core.state.prompts;
    if (p.kind !== "ready") return;
    this.core.set({ prompts: { kind: "ready", value: p.value.map((x) => (x.step === out.step ? out : x)) } });
  }

  /**
   * 保存 on a step: PUT. Success: 「已保存。以后这一步按这个写。」 and the step in the list. Failure (a 422 with its reason,
   * offline, ...): the reason as a notice; nothing changes, the typed text stays in the editor. True when saved.
   */
  async savePrompt(step: string, text: string): Promise<boolean> {
    if (this.core.disposed) return false;
    const blocked = this.core.blocked();
    if (blocked) { this.core.deps.notice?.(blocked); return false; }
    const stepSeq = (this.promptStepSeq.get(step) ?? 0) + 1;
    this.promptStepSeq.set(step, stepSeq);
    this.settingSeq.prompts++;
    try {
      const out = await this.core.call(() => this.core.deps.api.putPrompt(step, text));
      if (this.core.disposed) return false;
      this.settingSeq.prompts++;
      if (this.promptStepSeq.get(step) === stepSeq) this.setPromptStep(out);
      this.core.deps.notice?.(PROMPT_COPY.saved);
      this.rereadChanges();
      return true;
    } catch (e) {
      if (!this.core.disposed) this.core.deps.notice?.(this.promptFailure(e));
      return false;
    }
  }

  /** 恢复默认 on a step: DELETE. The default text on success (the editor shows it), else null with the reason as a notice. */
  async resetPrompt(step: string): Promise<string | null> {
    if (this.core.disposed) return null;
    const blocked = this.core.blocked();
    if (blocked) { this.core.deps.notice?.(blocked); return null; }
    const stepSeq = (this.promptStepSeq.get(step) ?? 0) + 1;
    this.promptStepSeq.set(step, stepSeq);
    this.settingSeq.prompts++;
    try {
      const out = await this.core.call(() => this.core.deps.api.resetPrompt(step));
      if (this.core.disposed) return null;
      this.settingSeq.prompts++;
      if (this.promptStepSeq.get(step) === stepSeq) this.setPromptStep(out);
      this.core.deps.notice?.(PROMPT_COPY.resetDone);
      this.rereadChanges();
      return out.text;
    } catch (e) {
      if (!this.core.disposed) this.core.deps.notice?.(this.promptFailure(e));
      return null;
    }
  }

  // ---------------- 最近为你改了什么 (RSI changes; results in rsiNote) ----------------

  /** 设置 · 自动改进: the switch shows only what the server answered (a refused write leaves it as it was, with the notice). */
  async setRsiSwitch(on: boolean): Promise<void> {
    if (this.core.disposed || this.core.state.rsiSwitch.kind === "unavailable") return;
    const writeSeq = ++this.rsiSwitchWriteSeq;
    this.settingSeq.rsiSwitch++;
    try {
      const out = await this.core.call(() => this.core.deps.api.putRsiSwitch(on));
      if (this.core.disposed || writeSeq !== this.rsiSwitchWriteSeq) return;
      this.settingSeq.rsiSwitch++;
      this.core.set({ rsiSwitch: { kind: "ready", value: out.on } });
    } catch (e) {
      if (this.core.disposed || writeSeq !== this.rsiSwitchWriteSeq) return;
      this.settingSeq.rsiSwitch++;
      if (e instanceof ApiError && e.status === 404) {
        this.core.set({ rsiSwitch: { kind: "unavailable" } });
        return;
      }
      const missing = e instanceof ApiError && e.code === "rsi_setup_incomplete";
      this.core.deps.notice?.(missing ? ENGINE_COPY.rsiSetupIncomplete : errorText(e));
      this.core.set({ rsiSwitch: { ...this.core.state.rsiSwitch } });
    }
  }

  /** 设置 · 静默收件箱: permanently mute a failure_class via POST /wiki/rsi/inbox/mute. */
  async muteRsiFailureClass(failureClass: string): Promise<boolean> {
    const clean = failureClass.trim();
    if (!clean || this.core.disposed || this.core.deps.demo || this.core.state.rsiInboxPref.kind === "unavailable") return false;
    const blocked = this.core.blocked();
    if (blocked) { this.core.deps.notice?.(blocked); return false; }
    const writeSeq = ++this.rsiInboxWriteSeq;
    this.settingSeq.rsiInboxPref++;
    try {
      const out = await this.core.call(() => this.core.deps.api.muteRsiFailureClass(clean));
      if (this.core.disposed || writeSeq !== this.rsiInboxWriteSeq) return false;
      this.settingSeq.rsiInboxPref++;
      this.core.set({ rsiInboxPref: { kind: "ready", value: out } });
      this.core.deps.notice?.(ENGINE_COPY.rsiInboxMutedNotice(clean));
      return true;
    } catch (e) {
      if (this.core.disposed || writeSeq !== this.rsiInboxWriteSeq) return false;
      this.settingSeq.rsiInboxPref++;
      if (e instanceof ApiError && e.status === 404) {
        this.core.set({ rsiInboxPref: { kind: "unavailable" } });
        return false;
      }
      this.core.deps.notice?.(errorText(e));
      return false;
    }
  }

  /** 设置 · 静默收件箱: remove a failure_class from permanent mute via DELETE /wiki/rsi/inbox/mute/{failure_class}. */
  async unmuteRsiFailureClass(failureClass: string): Promise<boolean> {
    const clean = failureClass.trim();
    if (!clean || this.core.disposed || this.core.deps.demo || this.core.state.rsiInboxPref.kind === "unavailable") return false;
    const blocked = this.core.blocked();
    if (blocked) { this.core.deps.notice?.(blocked); return false; }
    const writeSeq = ++this.rsiInboxWriteSeq;
    this.settingSeq.rsiInboxPref++;
    try {
      const out = await this.core.call(() => this.core.deps.api.unmuteRsiFailureClass(clean));
      if (this.core.disposed || writeSeq !== this.rsiInboxWriteSeq) return false;
      this.settingSeq.rsiInboxPref++;
      this.core.set({ rsiInboxPref: { kind: "ready", value: out } });
      this.core.deps.notice?.(ENGINE_COPY.rsiInboxUnmutedNotice(clean));
      return true;
    } catch (e) {
      if (this.core.disposed || writeSeq !== this.rsiInboxWriteSeq) return false;
      this.settingSeq.rsiInboxPref++;
      if (e instanceof ApiError && e.status === 404) {
        this.core.set({ rsiInboxPref: { kind: "unavailable" } });
        return false;
      }
      this.core.deps.notice?.(errorText(e));
      return false;
    }
  }

  /** 重试 under a failed list: one GET /wiki/rsi/changes (loading, then the list or the error). */
  async reloadRsi(): Promise<void> {
    if (this.core.disposed || this.core.state.rsi.kind === "loading" || this.core.state.busy?.what === "rsi") return;
    this.core.set({ rsiNote: null });
    await this.reads.loadRsi(null);
  }

  /** A quiet re-read for the Bot (the list stays shown; a failure keeps it). One at a time: a request made meanwhile re-runs once after it. */
  private rsiQuiet: Promise<void> | null = null;
  private rsiAgain = false;
  rereadRsi(): Promise<void> {
    if (this.core.disposed) return Promise.resolve();
    this.core.watcher?.kick();   // a decided action (approve, confirm...) may have started a write
    if (this.rsiQuiet !== null) { this.rsiAgain = true; return this.rsiQuiet; }
    this.rsiQuiet = (async () => {
      do { this.rsiAgain = false; await this.reads.loadRsi(() => undefined); } while (this.rsiAgain && !this.core.disposed);
    })().finally(() => { this.rsiQuiet = null; });
    return this.rsiQuiet;
  }

  /** 撤销 (only offered when can_undo): POST undo, then re-read the list. */
  async undoPatch(patchId: string): Promise<void> {
    // a confirmed materials draft (its change row's id is the ledger row's): the ledger's undo, then the note follows
    if (this.h.reviseRow(patchId) !== null) { await this.h.reviseDecide(patchId, "undo"); return; }
    const r = this.core.state.rsi;
    const was = r.kind === "ready" ? r.value.find((c) => c.patch_id === patchId) : undefined;
    await this.decidePatch(patchId, (id) => this.core.deps.api.undoPatch(id), undoneNotice(was));
  }

  /** 采用 a code change waiting for review: POST approve (it goes live later), then re-read the list. */
  async approvePatch(patchId: string): Promise<void> {
    await this.decidePatch(patchId, (id) => this.core.deps.api.approvePatch(id), WIKI_COPY.rsiAdopted);
  }

  /** 不要 a code change waiting for review: POST discard (it never goes live), then re-read the list. */
  async discardPatch(patchId: string): Promise<void> {
    await this.decidePatch(patchId, (id) => this.core.deps.api.discardPatch(id), WIKI_COPY.rsiDiscarded);
  }

  /**
   * One 撤销: nothing while any write is in flight or in the demo; offline / unconfigured → the text in the row, nothing
   * sent. Otherwise one POST. Success: `done` is a Notice and the list is re-read; failure: its plain sentence
   * (rsiErrorText: never the server's detail) stays in the row (a round in progress: only a Notice), and the list
   * is re-read too (a 404 / 409 means it moved on) unless the server could not be reached. A failed re-read says so.
   */
  private async decidePatch(patchId: string, send: (id: string) => Promise<unknown>, done: string): Promise<void> {
    if (this.core.disposed || this.core.state.busy || this.core.deps.demo) return;
    const err = this.core.blocked();
    if (err) { this.core.set({ rsiNote: { patchId, note: bad(err) } }); return; }
    this.core.set({ busy: { what: "rsi", sid: patchId, abortable: false }, rsiNote: null });
    let note: ResultNote | null = null;
    let busy = false;
    let reread = true;
    try {
      await this.core.call(() => send(patchId));
    } catch (e) {
      const text = rsiErrorText(e, patchId);
      busy = text === WIKI_COPY.rsiBusy;
      if (busy) this.core.deps.notice?.(text);
      else note = bad(text);
      reread = !(e instanceof OfflineError);
    }
    if (this.core.disposed) return;
    if (busy) { /* said in a notice: nothing stays on the row */ } else if (note === null) {
      this.core.deps.notice?.(done);
      // A decided change may change the θ_infer rows: re-read them once they were read.
      if (this.core.state.engine.kind !== "idle") void this.loadEngine();
    } else {
      this.core.set({ rsiNote: { patchId, note } });
    }
    if (reread) {
      await this.reads.loadRsi((e) => {
        const cur = this.core.state.rsiNote;
        if (cur !== null) this.core.set({ rsiNote: { ...cur, note: { ...cur.note, sub: refreshText(e) } } });
        else this.core.set({ rsiNote: { patchId: null, note: bad(refreshText(e)) } });
      });
    }
    this.core.set({ busy: null });
  }
}
