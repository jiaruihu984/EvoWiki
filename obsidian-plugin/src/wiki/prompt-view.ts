import { localizedAttribute } from "../i18n/index";
/**
 * 提示词设置 editors: a main-area tab per step (app.js renderPrompt). `div.ew` > `div.ew-scroll` > `div.ew-set`: h1 (its
 * name), its `format_note` as a `.ew-muted` line when it has one (its wording may not fit the step's new output),
 * `textarea.ew-ped#prompt-edit` (aria-label 「<名>的提示词」), a row with 保存 (primary) and 恢复默认. The texts live in the
 * wiki controller (GET /wiki/prompts); saving and resetting go through it, which says the result in a notice. A failed save
 * keeps what is typed. The view draws again only when its data first arrives, so typing is never replaced by a re-read.
 * `key` is the step key (kept in the leaf's state). The teaching rules are edited in 个性化 · 管理偏好.
 */
import { ItemView, type ViewStateResult, type WorkspaceLeaf } from "obsidian";
import { btn, el } from "../ui/ew";
import type { WikiController } from "./controller";
import { WIKI_COPY } from "./copy";
import { PROMPT_COPY } from "./prompt-copy";

export const PROMPT_VIEW_TYPE = "evowiki-prompt";
interface PromptHost {
  /** The wiki controller in force now (read at call time). */
  controller(): WikiController;
}

export class PromptView extends ItemView {
  private key = "";
  private unsub: (() => void) | null = null;
  /** Whether the editor (not the loading / failed line) is drawn. */
  private drawn = false;
  private working = false;
  /** The editor's textarea and the text it was last filled with from the controller (an edit shows as a difference). */
  private ta: HTMLTextAreaElement | null = null;
  private shown = "";
  private headed = false;
  private noteEl: HTMLElement | null = null;

  constructor(leaf: WorkspaceLeaf, private readonly host: PromptHost) { super(leaf); }

  getViewType(): string { return PROMPT_VIEW_TYPE; }
  /** The step key this editor is for. */
  get stepKey(): string { return this.key; }
  getDisplayText(): string { return this.name() ?? PROMPT_COPY.title; }
  override getIcon(): string { return "file-pen-line"; }

  /** Test hook: the key without a workspace (setState needs Obsidian's View). */
  setStateKey(key: string): void { this.key = key; }

  override getState(): Record<string, unknown> { return { key: this.key }; }
  override async setState(state: unknown, result: ViewStateResult): Promise<void> {
    const k = (state as { key?: unknown } | null)?.key;
    if (typeof k === "string" && k !== "") this.key = k;
    await super.setState(state, result);
    if (this.contentEl.isConnected && this.unsub !== null) this.draw();
  }

  override onOpen(): Promise<void> {
    this.draw();
    this.unsub = this.host.controller().subscribe(() => this.onState());
    const c = this.host.controller();
    if (c.state.prompts.kind === "idle" || c.state.prompts.kind === "error") void c.loadSetting("prompts");
    return Promise.resolve();
  }

  override onClose(): Promise<void> {
    this.unsub?.();
    this.unsub = null;
    this.contentEl.replaceChildren();
    return Promise.resolve();
  }

  /** The step's learner-facing name (null until the list is read). */
  private name(): string | null {
    const p = this.host.controller().state.prompts;
    const step = p.kind === "ready" ? p.value.find((x) => x.step === this.key) : undefined;
    return step ? PROMPT_COPY.name(step.step) : null;
  }

  /** A controller change: draw when the data first arrives; later, bring in a text that changed elsewhere (an undo) unless it is being edited. */
  private onState(): void {
    if (!this.drawn) this.draw(); else this.refreshText();
    if (!this.headed && this.name() !== null) { this.headed = true; (this.leaf as WorkspaceLeaf & { updateHeader?: () => void }).updateHeader?.(); }
  }

  /** The text the controller holds for this editor now (null while it is not read). */
  private current(): string | null {
    const s = this.host.controller().state;
    return s.prompts.kind === "ready" ? (s.prompts.value.find((x) => x.step === this.key)?.text ?? null) : null;
  }

  private refreshText(): void {
    // the note about the text's format follows the step as the server last said it
    const p = this.host.controller().state.prompts;
    const note = p.kind === "ready" ? p.value.find((x) => x.step === this.key)?.format_note ?? "" : null;
    if (this.noteEl !== null && note !== null && note !== "" && this.noteEl.textContent !== note) this.noteEl.textContent = note;
    const now = this.current();
    if (this.ta === null || now === null || now === this.shown) return;
    if (this.ta.value === this.shown) this.ta.value = now;      // not edited: show the new text
    this.shown = now;
  }

  private draw(): void {
    const root = el("div");
    root.className = "ew";
    const scroll = root.appendChild(el("div", "scroll"));
    const page = scroll.appendChild(el("div", "set"));
    this.contentEl.replaceChildren(root);
    this.drawn = false;
    this.ta = null;
    this.noteEl = null;
    this.drawStep(page);
  }

  private line(page: HTMLElement, text: string): HTMLElement {
    const line = el("div", "muted", text);
    page.append(el("h1", "", () => PROMPT_COPY.title), line);
    return line;
  }

  private drawStep(page: HTMLElement): void {
    const c = this.host.controller();
    const p = c.state.prompts;
    if (p.kind !== "ready") {
      const line = this.line(page, p.kind === "error" ? p.message : PROMPT_COPY.loading);
      if (p.kind === "error") line.append(" ", btn(() => WIKI_COPY.retry, "link", () => { void c.loadSetting("prompts"); }));
      return;
    }
    const step = p.value.find((x) => x.step === this.key);
    if (step === undefined) { this.line(page, PROMPT_COPY.gone); return; }
    this.drawn = true;
    const ta = el("textarea", "ped");
    ta.id = "prompt-edit";
    ta.value = step.text;
    this.ta = ta;
    this.shown = step.text;
    localizedAttribute(ta, "aria-label", () => (PROMPT_COPY.promptLabel(PROMPT_COPY.name(step.step))));
    const row = el("div", "row u-mt12");
    const save = btn(() => (PROMPT_COPY.save), "primary", () => {
      void this.guard(save, reset, async () => {
        const typed = ta.value;
        const ok = await c.savePrompt(this.key, typed);
        // the server may have stored the text in its own form: the box shows what is stored, unless he typed on meanwhile
        const stored = this.current();
        if (ok !== false && stored !== null && ta.value === typed) { ta.value = stored; this.shown = stored; }
        return ok;
      });
    });
    const reset = btn(() => (PROMPT_COPY.reset), "", () => {
      void this.guard(save, reset, async () => { const before = ta.value; const t = await c.resetPrompt(this.key); if (t !== null && (ta.value === before || ta.value === t)) { ta.value = t; this.shown = t; } return t !== null; });
    });
    row.append(save, reset);
    page.append(el("h1", "", () => PROMPT_COPY.name(step.step)));
    if (step.format_note) { const n = el("div", "muted", step.format_note); n.dataset.role = "format-note"; this.noteEl = n; page.append(n); }
    page.append(ta, row);
  }

  /** One write at a time: the buttons are off while it is out (the controller's calls never reject; they notice their failure). */
  private async guard(a: HTMLButtonElement, b: HTMLButtonElement | null, run: () => Promise<unknown>): Promise<void> {
    if (this.working) return;
    this.working = true;
    a.disabled = true;
    if (b) b.disabled = true;
    try { await run(); } finally {
      this.working = false;
      a.disabled = false;
      if (b) b.disabled = false;
    }
  }
}
