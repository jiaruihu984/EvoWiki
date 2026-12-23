import { type ItemView, MarkdownView, type TFile } from "obsidian";
import { describe, expect, it, vi } from "vitest";
import { WorkspaceEvents } from "./events";
import type { PluginHost } from "./host";

type Mode = "source" | "preview";

/** One tab over a few files; Obsidian opens each file in Editing view (its default). */
function tab() {
  let mode: Mode = "source", opening = false;
  const leaf = {
    view: null as unknown,
    getViewState: () => ({ type: "markdown", state: { mode } }),
    setViewState: (s: { state: { mode: Mode } }) => { if (!opening) mode = s.state.mode; return Promise.resolve(); },
  };
  const view = Object.assign(Object.create(MarkdownView.prototype) as object, { leaf, file: null as TFile | null, getMode: () => mode });
  leaf.view = view;
  const pages: Record<string, unknown> = { "a.md": { evowiki_page_id: "p1" }, "b.md": { evowiki_page_id: "p2" }, "mine.md": {} };
  const file = (path: string): TFile => ({ path, extension: "md" }) as TFile;
  const files: Record<string, TFile> = { a: file("a.md"), b: file("b.md"), mine: file("mine.md") };
  const host = { app: {
    workspace: { getActiveViewOfType: () => view as unknown as ItemView },
    metadataCache: { getFileCache: (f: TFile) => ({ frontmatter: pages[f.path] }) },
  } } as unknown as PluginHost;
  const events = new WorkspaceEvents(host) as unknown as { readWikiPage(f: TFile | null): void; readActivePage(): void };
  return {
    pages,
    open(name: string): Mode { view.file = files[name]!; mode = "source"; events.readWikiPage(view.file); return mode; },
    /** The same event without a new opening: he came back to the tab, or the note's properties were read. */
    again(): Mode { events.readWikiPage(view.file); return mode; },
    /** The note opened in another tab while it is already the active file: Obsidian sends no file-open. */
    second(name: string): Mode { view.file = files[name]!; mode = "source"; view.leaf = { ...leaf, view }; view.leaf.view = view; events.readActivePage(); return mode; },
    choose(m: Mode): void { mode = m; },
    opening(on: boolean): void { opening = on; },
    mode: () => mode,
  };
}

describe("a page note opens in Reading view (讲课 and 要点 live there)", () => {
  it("every time a tab goes to it, not only the first time in a session", () => {
    const t = tab();
    expect([t.open("a"), t.open("b"), t.open("a"), t.open("mine"), t.open("a")]).toEqual(["preview", "preview", "preview", "source", "preview"]);
  });

  it("in a second tab of the same note too", () => {
    const t = tab();
    t.open("a");
    expect(t.second("a")).toBe("preview");
    t.choose("source");
    expect(t.again()).toBe("source");
  });

  it("keeps the mode he chose while the tab stays on the note", () => {
    const t = tab();
    t.open("a"); t.choose("source");
    expect(t.again()).toBe("source");
  });

  it("a mode change Obsidian drops while the tab is still opening the note is asked again (a click in the file tree)", async () => {
    const t = tab();
    t.opening(true);
    expect(t.open("a")).toBe("source");
    t.opening(false);
    await vi.waitFor(() => { expect(t.mode()).toBe("preview"); });
    t.choose("source");                     // it held once: his own choice is kept from here
    await new Promise((r) => setTimeout(r, 250));
    expect(t.mode()).toBe("source");
  });

  it("a page just written is switched once Obsidian has read its properties", () => {
    const t = tab(), props = t.pages["a.md"];
    t.pages["a.md"] = undefined;
    expect(t.open("a")).toBe("source");
    t.pages["a.md"] = props;
    expect(t.again()).toBe("preview");
  });
});

it("words selected in a note's Reading view become the composer's quote", () => {
  const root = document.createElement("div");
  const title = document.createElement("h2"), text = document.createElement("p");
  title.dataset.heading = title.textContent = "均值";
  text.textContent = "先加起来再除以个数";
  root.append(title, text);
  document.body.append(root);
  const file = { path: "a.md", extension: "md", basename: "a" } as TFile;
  const view = Object.assign(Object.create(MarkdownView.prototype) as object, { file, contentEl: root, getMode: () => "preview",
    editor: { getSelection: () => "", getValue: () => "正文", getCursor: () => ({ line: 0, ch: 0 }) } });
  const got: unknown[] = [];
  const host = { data: { settings: { allowSelectionContext: true } }, wiki: null, assistant: { selectionChanged: (q: unknown) => { got.push(q); } }, app: {
    workspace: { getActiveViewOfType: () => view }, metadataCache: { getFileCache: () => ({ frontmatter: { evowiki: { concept_id: "mean" } } }) } } } as unknown as PluginHost;
  const events = new WorkspaceEvents(host) as unknown as { selectionToChat(): void };
  const p = text.firstChild!;
  document.getSelection()!.setBaseAndExtent(p, 0, p, 4);
  events.selectionToChat();
  expect(got).toEqual([expect.objectContaining({ text: "先加起来", heading: "均值" })]);
  root.remove();
});
