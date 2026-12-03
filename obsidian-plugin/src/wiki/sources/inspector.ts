import { App, Modal } from "obsidian";
import { tr } from "../../i18n";
import { h } from "../../ui/dom";
import type { HttpWikiClient } from "../api";

export class SourceInspector extends Modal {
  private revision = 0;

  constructor(app: App, private id: string, private title: string,
    private api: Pick<HttpWikiClient, "previewSource" | "searchSource">) { super(app); }

  override onClose(): void { this.revision++; this.contentEl.replaceChildren(); }

  override onOpen(): void {
    this.titleEl.textContent = this.title;
    const form = h("form");
    const input = h("input", { type: "search" });
    input.placeholder = tr("sources.inspector.placeholder");
    input.setAttribute("aria-label", input.placeholder);
    input.maxLength = 2000;
    const browse = h("button", { type: "button" }, tr("sources.inspector.browse"));
    form.append(input, h("button", { type: "submit" }, tr("sources.inspector.search")), browse);
    const status = h("p", { role: "status" });
    const list = h("div");
    const nav = h("div");
    this.contentEl.replaceChildren(form, status, list, nav);
    const start = () => {
      list.replaceChildren();
      nav.replaceChildren();
      status.textContent = tr("sources.inspector.loading");
      return ++this.revision;
    };
    const show = (context: string, text: string) => {
      const body = h("p", {}, text);
      body.classList.add("ew-u-pre-wrap");
      list.append(h("article", {}, h("strong", {}, context), body));
    };
    const page = (n: number | null) => n === null ? "" : tr("sources.inspector.page", { n });
    const fail = (rev: number, e: unknown) => {
      if (rev === this.revision) status.textContent = e instanceof Error ? e.message : tr("sources.inspector.loadFailed");
    };
    const preview = async (offset: number): Promise<void> => {
      const rev = start();
      try {
        const result = await this.api.previewSource(this.id, offset);
        if (rev !== this.revision) return;
        status.textContent = result.chunks.length ? "" : tr("sources.inspector.noPassages");
        for (const chunk of result.chunks) show([chunk.section_title, page(chunk.page)].filter(Boolean).join(" · "), chunk.text);
        if (offset > 0) nav.append(h("button", { onclick: () => void preview(Math.max(0, offset - 10)) }, tr("sources.inspector.previous")));
        const next = result.next_offset;
        if (next !== null) nav.append(h("button", { onclick: () => void preview(next) }, tr("sources.inspector.next")));
      } catch (e) { fail(rev, e); }
    };
    const search = async (query: string) => {
      const rev = start();
      try {
        const { hits } = await this.api.searchSource(this.id, query);
        if (rev !== this.revision) return;
        status.textContent = hits.length ? "" : tr("sources.inspector.noHits");
        hits.forEach((hit, i) => show([`#${i + 1}`, page(hit.page)].filter(Boolean).join(" · "), hit.text));
      } catch (e) { fail(rev, e); }
    };
    browse.onclick = () => { input.value = ""; void preview(0); };
    form.onsubmit = (event) => {
      event.preventDefault();
      const query = input.value.trim();
      if (query) void search(query); else void preview(0);
    };
    void preview(0);
  }
}
