/** The assistant renderer's composer: the model picker, the input row, typing, paste and drop. */
import { localizedAttribute, localizedText } from "../i18n/index";
import { el } from "../ui/ew";
import { COPY } from "../copy";
import { fillModelMenu, menuText } from "../ui/model-menu";
import { tr } from "../i18n";
import { openMenuAt } from "../ui/floating";
import type { AssistantState, Conversation } from "./controller";
import { canSend } from "./attachments";
import { ASSISTANT_COPY as C } from "./copy";
import { quoteIsQuestion, waitingAsk } from "./turn";
import { MAX_MESSAGE_CHARS } from "./types";
import { ACCEPT, GROW_MAX_PX, clipIcon, codePoints, chevIcon, sendIcon, stopIcon, visible, quoteLabelEl } from "./render-shared";
import type { RenderContext } from "./render-context";

export class ComposerView {
  private readonly box = el("div", "cbox");
  private readonly textarea: HTMLTextAreaElement;
  private readonly over = el("div", "muted");
  private readonly sendBtn: HTMLButtonElement;
  /** The send slot is the answer's stop (AssistantState.canStop). */
  private stopSlot = false;
  private readonly clipBtn: HTMLButtonElement;
  private readonly wait = el("span", "cwait");
  /** asst.js modelPicker: the current model's name + ▾, and its menu while open. Rebuilt when its key changes. */
  private readonly mpick = el("span", "mpickw");
  private mpickKey: string | null = null;
  private modelProvider: string | null = null;
  private modelMore = false;
  /** Stops placing the open model menu (floating-ui); `mpickFocus`: the next open came from the button, so its first item gets the focus. */
  private mpickStop: (() => void) | null = null;
  private mpickFocus = false;
  private readonly fileInput: HTMLInputElement;
  private readonly closeModels = (): void => this.ctx.actions.toggleModels?.(false);
  private readonly escModels = (e: KeyboardEvent): void => { if (e.key === "Escape") this.ctx.actions.toggleModels?.(false); };
  private chip: HTMLElement | null = null;
  private chipKey: string | null = null;
  private convKey: string | null = null;
  private focusTick = 0;

  /** The composer's box (attachments, input, hints, the bar), in ctx.composer; `inputId`: the textarea's id. */
  constructor(private readonly ctx: RenderContext, inputId: string) {
    const ta = el("textarea");
    ta.id = inputId;
    ta.rows = 1;
    localizedAttribute(ta, "placeholder", () => (C.placeholder));
    ta.oninput = () => { this.grow(); this.ctx.actions.setDraft(ta.value); };
    ta.onkeydown = (e) => this.onKey(e);
    ta.onpaste = (e) => this.onPaste(e);
    this.textarea = ta;
    this.over.hidden = true;
    const go = el("button", "send");
    go.type = "button"; localizedAttribute(go, "aria-label", () => (C.send));
    go.append(sendIcon());
    go.onclick = () => { if (this.stopSlot) this.ctx.actions.stopTurn?.(); else this.ctx.actions.send(); };
    this.sendBtn = go;
    // The empty left slot of the bar: 📎 (and, while a file is being read, why send is off).
    const input = el("input");
    input.type = "file"; input.multiple = true; input.accept = ACCEPT; input.hidden = true;
    input.onchange = () => { const files = [...(input.files ?? [])]; input.value = ""; if (files.length > 0) this.ctx.actions.addFiles(files); };
    this.fileInput = input;
    const clip = el("button", "clip");
    clip.type = "button"; localizedAttribute(clip, "aria-label", () => (C.attachTitle));
    clip.append(clipIcon());
    clip.onclick = () => input.click();
    this.clipBtn = clip;
    this.wait.hidden = true;
    const left = el("span", "cleft");
    this.mpick.hidden = true;
    left.append(clip, this.mpick, input);
    const cbar = el("div", "cbar");
    cbar.append(left, go);
    // the hint that send waits for an attachment has its own line above the bar: never squeezed beside the buttons
    this.box.append(this.ctx.cardView.atts, ta, this.over, this.wait, cbar);
    this.ctx.composer.append(this.box);
  }

  /** The language changed: the model picker and the quote chip are drawn again. */
  languageChanged(): void { this.mpickKey = null; this.chipKey = null; }

  /** The model menu's document listeners and placement go (the panel left the screen). */
  dispose(): void {
    const doc = this.ctx.root.ownerDocument;
    doc.removeEventListener("click", this.closeModels);
    doc.removeEventListener("keydown", this.escModels);
    this.mpickStop?.(); this.mpickStop = null;
    this.mpickKey = null;
    this.mpick.replaceChildren();
  }

  /** Concrete model selection: browse a provider, choose its model, then the reasoning levels it supports.
   *  Reuses the composer's floating menu and its keyboard navigation. */
  private renderModels(m: AssistantState["models"]): void {
    if (!m?.open) this.modelProvider = null;
    const key = m ? JSON.stringify([m.list, m.current, m.reasoning, m.open, m.pending, m.error, this.modelProvider, this.modelMore]) : "";
    if (key === this.mpickKey) return;
    this.mpickKey = key;
    const doc = this.ctx.root.ownerDocument;
    doc.removeEventListener("click", this.closeModels);
    doc.removeEventListener("keydown", this.escModels);
    this.mpickStop?.(); this.mpickStop = null;
    this.mpick.replaceChildren();
    const cur = m ? m.list.find((x) => x.id === m.current) : undefined;
    this.mpick.hidden = !m || !this.ctx.actions.toggleModels;
    if (!m) return;
    const b = el("button", "mpick");
    b.type = "button";
    b.disabled = !!m.pending;
    if (m.error) {
      localizedText(b, () => m.error === "offline" ? `${COPY.offline} · ${C.retry}` : tr("runtime.modelsFailed"));
    } else {
      const lv = cur?.levels.find((x) => x.reasoning === m.reasoning);
      const label = cur ? (lv ? C.modelLabel(cur.name, lv.name) : cur.name) : tr("runtime.chooseModel");
      b.setAttribute("aria-haspopup", "menu");
      b.setAttribute("aria-expanded", String(m.open));
      localizedAttribute(b, "aria-label", () => (C.modelAria(label)));
      b.append(el("span", "", label), chevIcon());
    }
    b.onclick = (e) => { e.stopPropagation(); this.mpickFocus = !m.open; this.ctx.actions.toggleModels?.(); };
    this.mpick.append(b);
    if (!m.open) return;
    const menu = el("div", "mmenu");
    menu.setAttribute("role", "menu");
    menu.onclick = (e) => e.stopPropagation();
    this.mpickStop = openMenuAt(b, menu, (refocus) => {
      this.ctx.actions.toggleModels?.(false);
      if (refocus) this.mpick.querySelector<HTMLElement>(".ew-mpick")?.focus();
    }, this.mpickFocus, { placement: "top-start", gap: 6 });
    this.mpickFocus = false;
    fillModelMenu(menu, { list: m.list, current: m.current, reasoning: m.reasoning, provider: this.modelProvider, pending: !!m.pending,
      unconfiguredOpen: this.modelMore, feature: menuText("featureAssistant") }, {
      browse: (id) => { this.modelProvider = id; this.mpickFocus = true; this.renderModels(m); },
      pick: (x, reasoning) => { this.ctx.actions.pickModel?.({ model: x.id, reasoning }); this.textarea.focus(); },
      level: (l) => { this.ctx.actions.pickModel?.({ reasoning: l.reasoning }); this.textarea.focus(); },
      toggleUnconfigured: () => { this.modelMore = !this.modelMore; this.mpickFocus = true; this.renderModels(m); },
      ...(this.ctx.actions.openKeySetup ? { setupKey: () => { this.ctx.actions.toggleModels?.(false); this.ctx.actions.openKeySetup?.(); } } : {}),
    });
    this.mpick.append(menu);
    doc.addEventListener("click", this.closeModels);
    doc.addEventListener("keydown", this.escModels);
  }

  renderComposer(s: AssistantState, c: Conversation | null): void {
    const live = s.configured && c !== null;
    this.ctx.composer.hidden = !live;
    if (!c || !live) return;
    this.renderModels(s.models ?? null);
    // Quote chip, rebuilt only when the quote changes.
    const quote = c.quote;
    const chipKey = quote ? JSON.stringify([quote.heading, quote.text, quoteIsQuestion(quote)]) : "";
    if (chipKey !== this.chipKey) {
      this.chipKey = chipKey;
      this.chip?.remove();
      this.chip = null;
      if (quote) {
        const q = el("div", "qchip");
        const x = el("button", null, "×");
        x.type = "button"; localizedAttribute(x, "aria-label", () => (C.removeQuote));
        x.onclick = () => this.ctx.actions.removeQuote();
        q.append(quoteLabelEl("span", "", quote), x);
        this.chip = q;
        this.box.prepend(q);
      }
    }
    // Never overwrite what is being typed: write only when unfocused, after a send (draft ""), or on a note switch.
    const switched = c.key !== this.convKey;
    this.convKey = c.key;
    const ta = this.textarea;
    if (ta.value !== c.draft && (switched || c.draft === "" || ta.ownerDocument.activeElement !== ta)) {
      ta.value = c.draft;
      this.grow();
    }
    const n = codePoints(c.draft);
    const tooLong = n > MAX_MESSAGE_CHARS;
    localizedText(this.over, () => (tooLong ? C.tooLong(n) : ""));
    this.over.hidden = !tooLong;
    // app.js: disabled with no text and no quote (a quote alone asks the controller's quote-only question).
    const stopSlot = s.canStop === true;
    if (stopSlot !== this.stopSlot) {
      this.stopSlot = stopSlot;
      this.sendBtn.replaceChildren(stopSlot ? stopIcon() : sendIcon());
      localizedAttribute(this.sendBtn, "aria-label", () => (stopSlot ? C.stop : C.send));
    }
    this.sendBtn.disabled = !stopSlot && !canSend(c);
    // 📎 only when the composer takes files; while one is being read the reason send is off sits beside it.
    this.clipBtn.hidden = !s.canAttach;
    this.ctx.cardView.renderAttachments(s.canAttach ? c.attachments : []);
    this.wait.hidden = !c.attachments.some((d) => d.status === "uploading" || d.status === "reading");
    localizedText(this.wait, () => (this.wait.hidden ? "" : C.attachWait));
    // The last turn ended on a question (ask_user): what he sends answers it (the composer is the normal one).
    localizedAttribute(ta, "placeholder", () => (waitingAsk(c.turns) !== null ? C.askPlaceholder : c.target.kind === "free" ? C.placeholderNoPage : C.placeholder));
    // Only a panel the reader can see takes the focus (another open host of the same conversation may be hidden).
    if (s.focusTick > this.focusTick && visible(ta)) ta.focus();
    this.focusTick = s.focusTick;
  }

  /** app.js grow(): height follows the text, at most 160 px. */
  private grow(): void {
    const ta = this.textarea;
    ta.classList.add("ew-u-measure-h");   // height:auto while its text's height is read
    const h = ta.scrollHeight;
    ta.classList.remove("ew-u-measure-h");
    ta.style.height = `${Math.min(h, GROW_MAX_PX)}px`;
  }

  private onKey(e: KeyboardEvent): void {
    if (e.key !== "Enter" || e.shiftKey || e.isComposing) return;
    e.preventDefault();
    if (!this.sendBtn.disabled) this.ctx.actions.send();
  }

  /**
   * Pasted files / images (a screenshot) become attachments. Pasted text is left to the textarea, unless the message
   * would then be over MAX_MESSAGE_CHARS: then it goes along as a text attachment (never refused, never cut).
   */
  private onPaste(e: ClipboardEvent): void {
    if (this.clipBtn.hidden) return;
    const files = [...(e.clipboardData?.files ?? [])];
    if (files.length > 0) {
      e.preventDefault();
      this.ctx.actions.addFiles(files);
      return;
    }
    const text = e.clipboardData?.getData?.("text/plain") ?? "";
    const ta = this.textarea;
    const kept = ta.value.length - Math.max(0, (ta.selectionEnd ?? 0) - (ta.selectionStart ?? 0));
    if (!this.ctx.actions.addPastedText || text.trim() === "" || kept + [...text].length <= MAX_MESSAGE_CHARS) return;
    e.preventDefault();
    this.ctx.actions.addPastedText(text);
  }

  /**
   * Files dragged over the panel show 「拖放到此处」 and are added on drop. Text dragged from Obsidian's file explorer (a
   * library file) goes to the host to read; text dropped on the textarea stays the browser's own.
   */
  dropTarget(w: HTMLElement): void {
    let depth = 0;
    const hasFiles = (e: DragEvent): boolean => [...(e.dataTransfer?.types ?? [])].includes("Files");
    const wanted = (e: DragEvent): boolean => {
      if (this.clipBtn.hidden) return false;
      if (hasFiles(e)) return true;
      const types = [...(e.dataTransfer?.types ?? [])];
      return e.target !== this.textarea && (types.includes("text/plain") || types.includes("text/uri-list"));
    };
    const off = (): void => { depth = 0; w.classList.remove("ew-drop"); };
    w.ondragenter = (e) => {
      if (!wanted(e)) return;
      e.preventDefault(); depth++;
      if (hasFiles(e)) w.classList.add("ew-drop");
    };
    w.ondragover = (e) => { if (wanted(e)) e.preventDefault(); };
    w.ondragleave = () => { if (--depth <= 0) off(); };
    w.ondrop = (e) => {
      if (!wanted(e)) return;
      e.preventDefault(); off();
      const dt = e.dataTransfer;
      const files = [...(dt?.files ?? [])];
      if (files.length > 0) { this.ctx.actions.addFiles(files); return; }
      const text = dt?.getData("text/uri-list") || dt?.getData("text/plain") || "";
      if (text.trim() !== "") this.ctx.actions.dropLibrary(text);
    };
    // The overlay's words are copy (CSS reads them from here), not CSS content.
    localizedAttribute(w, "data-drop", () => C.dropHere);
  }
}
