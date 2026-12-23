import { App, Modal } from "obsidian";
import { tr } from "../i18n";
import { btn, el } from "./ew";
import type { MemoryLimitInfo } from "../wiki/memory-sync";

/** Modal presenting a server-proposed merge diff when a memory file exceeds its capacity limit. */
export class MemoryMergeModal extends Modal {
  private applying = false;
  constructor(app: App, private readonly info: MemoryLimitInfo, private readonly onDone?: (saved: boolean) => void) {
    super(app);
  }

  override onOpen(): void {
    this.titleEl.textContent = tr("wiki.memory.mergeModalTitle", { v0: this.info.slug });
    this.contentEl.classList.add("ew");
    const desc = el("div", "muted", tr("wiki.memory.mergeModalDesc"));
    const stats = el("div", "muted", tr("wiki.memory.limitExceeded", {
      v0: this.info.slug,
      v1: this.info.mergeDiff.current_lines,
      v2: this.info.mergeDiff.max_lines,
      v3: this.info.mergeDiff.pinned_entries,
      v4: this.info.mergeDiff.max_pinned_entries,
    }));
    const pre = el("pre", "pz-diff", this.info.mergeDiff.diff || this.info.mergeDiff.proposed_content);
    const err = el("div", "muted");
    err.hidden = true;
    const row = el("div", "row");
    const cancel = btn(() => tr("wiki.memory.mergeCancel"), "", () => {
      this.onDone?.(false);
      this.close();
    });
    const confirm = btn(() => tr("wiki.memory.mergeConfirm"), "primary", () => {
      if (this.applying) return;
      this.applying = true;
      confirm.disabled = true;
      cancel.disabled = true;
      err.hidden = true;
      void this.info.applyMerge().then((saved) => {
        this.onDone?.(saved !== null);
        this.close();
      }, (e: unknown) => {
        this.applying = false;
        confirm.disabled = false;
        cancel.disabled = false;
        err.textContent = e instanceof Error ? e.message : String(e);
        err.hidden = false;
      });
    });
    confirm.dataset.action = "memory-merge-confirm";
    cancel.dataset.action = "memory-merge-cancel";
    row.append(cancel, confirm);
    this.contentEl.append(desc, stats, pre, err, row);
  }

  override onClose(): void {
    this.contentEl.replaceChildren();
  }
}
