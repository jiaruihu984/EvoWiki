/** The learn view's 上传附件 and material cards: uploads, the 目录 and its edits. */
import { localizedText, localizedAttribute } from "../../i18n/index";
import { btn, el } from "../../ui/ew";
import { ewNotice } from "../../ui/ew-notice";
import type { SectionEditIn, SourceOut } from "../schema";
import { type SourceUpdate } from "../sources/sources-controller";
import { EXT_KIND, SOURCES_COPY } from "../sources/sources-copy";
import { canShift, canStart, shiftDepth, tocOf } from "./attach";
import { LEARN_COPY } from "./copy";
import { startOver } from "./learn-flow";
import { attachErrorText, type MatCard, MAX_UPLOAD_BYTES, TOC_INDENT_PX, tocErrorText } from "./learn-view-shared";
import type { LearnContext } from "./learn-context";

export class GoalMaterials {
  constructor(private readonly ctx: LearnContext) {}

  /* ---------- 上传附件: the material card (full demo goalCard / drawMat) ---------- */

  /** 📎 上传附件 (a hidden file picker) or the material card; a file dropped on the card is the same as picking it. */
  attachArea(c: HTMLElement): void {
    const pick = el("input"); pick.type = "file"; pick.hidden = true;
    // the kinds the sources take; a file over 50 MB is refused here with the same line the sources page gives
    pick.accept = Object.keys(EXT_KIND).map((e) => `.${e}`).join(",");
    pick.onchange = () => { const f = pick.files?.[0]; pick.value = ""; if (f) void this.attach(f); };
    c.append(pick);
    if (this.ctx.mat === null) {
      const at = el("button", "attach", () => (LEARN_COPY.attach)); at.type = "button";
      at.onclick = () => { pick.click(); };
      c.append(at);
    } else {
      const slot = el("div"); c.append(slot);
      this.ctx.matSlot = slot; this.drawMat();
    }
    const on = (e: Event): void => { e.preventDefault(); c.classList.add("ew-dragover"); };
    c.addEventListener("dragenter", on); c.addEventListener("dragover", on);
    c.addEventListener("dragleave", (e) => { if (!c.contains(e.relatedTarget as Node | null)) c.classList.remove("ew-dragover"); });
    c.addEventListener("drop", (e) => {
      e.preventDefault(); c.classList.remove("ew-dragover");
      const f = e.dataTransfer?.files?.[0];
      if (f) void this.attach(f);
    });
  }

  /** Uploads `f` (a new material replaces the one on the card); a refusal says 「无法打开该文件」 and the card is plain again. */
  private async attach(f: File): Promise<void> {
    const src = this.ctx.host.sources;
    if (!src || this.ctx.flow?.state.stage !== "goal") return;
    if (f.size > MAX_UPLOAD_BYTES) { ewNotice(SOURCES_COPY.tooBig(f.name)); return; }
    this.dropMat();
    const m: MatCard = { a: { id: "", title: f.name, pages: null, status: "reading", progress: null }, stop: null, open: false, toc: null, edit: -1, editSeq: 0 };
    this.ctx.mat = m;
    this.ctx.panel.render();
    let out: SourceOut;
    try { out = await src.upload(f); } catch (e) {
      if (this.ctx.mat === m) this.failMat(attachErrorText(e));
      return;
    }
    if (this.ctx.mat !== m) return;
    m.a = { ...m.a, id: out.id, pages: out.pages, status: out.status, progress: out.progress };
    if (out.status === "failed") { this.failMat(); return; }
    if (out.status === "reading") m.stop = src.follow(out.id, (u) => { this.matUpdate(m, u); });
    this.refreshMat();
  }

  private matUpdate(m: MatCard, u: SourceUpdate): void {
    if (this.ctx.mat !== m) return;
    const was = m.a.status;
    m.a = { ...m.a, status: u.status, progress: u.progress };
    // A failed import is the file's own refusal; a lost connection says so in the plugin's words.
    if (u.status === "failed") { this.failMat(u.error === SOURCES_COPY.streamLost ? u.error : LEARN_COPY.attachFailed); return; }
    if (u.status !== was) this.refreshMat();
  }

  /** The material leaves the card with a notice: 「无法打开该文件」 for the file's own refusal, else the state's line. */
  private failMat(text: string = LEARN_COPY.attachFailed): void {
    this.dropMat();
    this.ctx.panel.render();
    ewNotice(text);
  }

  /** The material leaves the card (✕, a new one, a fresh flow); its progress stream stops. The source stays in 资料. */
  dropMat(): void {
    this.ctx.mat?.stop?.();
    this.ctx.mat = null;
  }

  /** A progress tick: only the material card and 开始 are redrawn. */
  private refreshMat(): void {
    if (this.ctx.matSlot?.isConnected) this.drawMat();
    this.syncStart();
  }

  syncStart(): void {
    const m = this.ctx.mat;
    const over = startOver(this.ctx.goalText, this.ctx.bgText, m !== null ? [m.a] : []);
    if (this.ctx.overLine) { this.ctx.overLine.hidden = over === 0; localizedText(this.ctx.overLine, () => (over === 0 ? "" : LEARN_COPY.tooLong(over))); }
    if (this.ctx.startBtn) this.ctx.startBtn.disabled = over > 0 || (m !== null && (m.a.id === "" || !canStart([m.a])));
  }

  private drawMat(): void {
    const slot = this.ctx.matSlot, m = this.ctx.mat;
    if (!slot || !m) return;
    slot.replaceChildren();
    const card = el("div", "mat"), t = el("div", "mt");
    const x = el("button", "x", "✕"); x.type = "button"; localizedAttribute(x, "aria-label", () => (LEARN_COPY.removeMaterial));
    x.onclick = () => { this.dropMat(); this.ctx.panel.render(); };
    const read = m.a.id !== "" && canStart([m.a]);
    t.append(el("span", "mn", m.a.title), el("span", "ms", () => (read ? "" : LEARN_COPY.parsing)), x);
    card.append(t);
    if (read) {
      const tg = btn(() => (m.open ? LEARN_COPY.tocFold : LEARN_COPY.toc), "link", () => { void this.toggleToc(m); });
      tg.classList.add("ew-u-self-start", "ew-u-fs-125"); tg.setAttribute("aria-expanded", String(m.open));
      if (m.open && m.toc !== null) card.append(this.tocList(m));
      card.append(tg);
    }
    slot.append(card);
  }

  /** 目录 / 收起: the sections are read once, when first opened; a failed read folds it again with a notice. */
  private async toggleToc(m: MatCard): Promise<void> {
    m.open = !m.open; m.edit = -1;
    this.drawMat();
    if (!m.open || m.toc !== null || !this.ctx.host.sources) return;
    try {
      const d = await this.ctx.host.sources.detail(m.a.id);
      if (this.ctx.mat !== m) return;
      m.toc = tocOf(d);
    } catch (e) {
      if (this.ctx.mat !== m) return;
      m.open = false;
      ewNotice(tocErrorText(e));
    }
    this.drawMat();
  }

  private tocList(m: MatCard): HTMLElement {
    const ul = el("ul", "toc");
    m.toc!.forEach((r, i) => {
      const li = el("li"); li.style.paddingLeft = r.depth * TOC_INDENT_PX + "px";
      if (m.edit === i) {
        const inp = el("input"); inp.type = "text"; inp.value = r.title; localizedAttribute(inp, "aria-label", () => (LEARN_COPY.tocNameLabel));
        inp.classList.add("ew-u-grow");
        let ended = false;
        const end = (save: boolean): void => {
          if (ended) return;
          ended = true; m.edit = -1;
          const v = inp.value.trim();
          if (save && v !== "" && v !== r.title) {
            const old = r.title;
            r.title = v;
            void this.sendEdit(m, { id: r.id, title: v }, () => { r.title = old; });
          }
          this.drawMat();
        };
        inp.onkeydown = (e) => { if (e.key === "Enter" && !e.isComposing) end(true); if (e.key === "Escape") end(false); };
        inp.onblur = () => { end(true); };
        li.append(inp);
        window.setTimeout(() => { inp.focus(); }, 0);
      } else {
        const n = el("button", "tn", r.title); n.type = "button";
        n.onclick = () => { m.edit = i; this.drawMat(); };
        li.append(n);
      }
      const mv = (d: -1 | 1): HTMLButtonElement => {
        const b = el("button", "lv", d < 0 ? "←" : "→"); b.type = "button";
        localizedAttribute(b, "aria-label", () => (d < 0 ? LEARN_COPY.tocUp(r.title) : LEARN_COPY.tocDown(r.title)));
        b.disabled = !canShift(r, d);
        b.onclick = () => {
          const old = r.depth;
          r.depth = shiftDepth(r, d);
          this.drawMat();
          void this.sendEdit(m, { id: r.id, depth: r.depth }, () => { r.depth = old; });
        };
        return b;
      };
      if (r.page !== null) li.append(el("span", "pg", () => (LEARN_COPY.tocPage(r.page!))));
      li.append(mv(-1), mv(1));
      ul.append(li);
    });
    return ul;
  }

  /**
   * One 目录 edit, shown at once and sent; the server's sections replace the rows (only the latest answer is used). A
   * refusal undoes it with a notice. A row being renamed is never redrawn under the caret.
   */
  private async sendEdit(m: MatCard, edit: SectionEditIn, undo: () => void): Promise<void> {
    const src = this.ctx.host.sources;
    if (!src) return;
    const seq = ++m.editSeq;
    try {
      const d = await src.editSections(m.a.id, [edit]);
      if (this.ctx.mat !== m || seq !== m.editSeq) return;
      m.toc = tocOf(d);
    } catch (e) {
      if (this.ctx.mat !== m) return;
      undo();
      ewNotice(tocErrorText(e));
    }
    if (m.edit === -1) this.drawMat();
  }
}
