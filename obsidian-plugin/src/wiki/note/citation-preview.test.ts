import { afterEach, describe, expect, it, vi } from "vitest";
import { MarkdownRenderChild, type MarkdownPostProcessorContext } from "obsidian";
import { bindCitationPreview, citationImageLoader, citationPreviewPostProcessor, closeCitationPreview, decorateWikiCitations, PreviewError } from "./citation-preview";
import { citationsToMarkdown, bindCitationLabels } from "../../assistant/citations";
import type { PageOut, SectionOut } from "../schema";
import { renderWikiNote } from "./format";
import { toWikiNoteInput } from "../note-input";
import { NameBook } from "../names";

const mark = "〔讲义 p.2｜12〕";
const section = (): SectionOut => ({ id: "s", heading: "概念", role: "explain", cue: "回想", body: "正文" + mark,
  folded: false, fold_locked: false, foldable: true, pinned: false, changed: null, why: "", cells: [], lookups: [],
  note_body: null, check: null, artifact_id: "artifact", fingerprint: "fingerprint", keys: [], lecture_beats: [], lecture_targets: [],
  citations: [{ id: "cite", mark, passages: [{ source_id: "src", source_title: "讲义", page: 12, printed_page: "2",
    quote: "已经核对的原文", has_locator: false, deleted: false }] }],
});
const port = () => ({ open: vi.fn(() => Promise.resolve("opened" as const)), image: vi.fn(() => Promise.resolve(new Blob(["png"]))) });
const card = (): HTMLElement | null => document.querySelector(".evowiki-citation-preview");
const flush = async (): Promise<void> => { for (let i = 0; i < 10; i++) await Promise.resolve(); };
function anchor(): HTMLAnchorElement {
  const a = document.createElement("a"); a.textContent = "讲义 p.2"; a.href = "book.pdf#page=12";
  document.body.append(a); return a;
}
afterEach(() => { closeCitationPreview(); document.body.replaceChildren(); vi.useRealTimers(); vi.restoreAllMocks(); });

describe("citation preview card", () => {
  it("opens after a short hover, shows evidence and opens the cited page only from the action", async () => {
    vi.useFakeTimers();
    const a = anchor(), open = vi.fn(() => Promise.resolve("opened" as const));
    const off = bindCitationPreview(a, [{ title: "讲义 p.2", quote: "原文 <script>只是文字</script>", open }]);
    a.dispatchEvent(new MouseEvent("mouseenter"));
    expect(card()).toBeNull(); vi.advanceTimersByTime(160);
    expect(card()?.textContent).toContain("原文 <script>只是文字</script>"); expect(card()?.querySelector("script")).toBeNull();
    expect(card()?.textContent).toContain("打开原件"); expect(open).not.toHaveBeenCalled();
    card()!.querySelector("button")!.click(); await flush();
    expect(open).toHaveBeenCalledOnce(); expect(card()).toBeNull(); off();
  });
  it("focus opens, Esc closes, tap previews and one card is visible", () => {
    const a = anchor(), b = anchor();
    const off = bindCitationPreview(a, [{ title: "A", quote: "第一段" }]);
    const offB = bindCitationPreview(b, [{ title: "B", quote: "第二段" }]);
    a.focus(); expect(card()?.textContent).toContain("第一段");
    document.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape", bubbles: true })); expect(card()).toBeNull();
    b.click(); expect(card()?.textContent).toContain("第二段");
    a.click(); expect(document.querySelectorAll(".evowiki-citation-preview")).toHaveLength(1);
    off(); offB();
  });
  it("pointer can cross the gap into the card; leaving closes it", () => {
    vi.useFakeTimers(); const a = anchor();
    const off = bindCitationPreview(a, [{ title: "A", quote: "原文" }]);
    a.click(); a.dispatchEvent(new MouseEvent("mouseleave"));
    card()!.dispatchEvent(new MouseEvent("mouseenter")); vi.advanceTimersByTime(300); expect(card()).not.toBeNull();
    card()!.dispatchEvent(new MouseEvent("mouseleave")); vi.advanceTimersByTime(220); expect(card()).toBeNull(); off();
  });
  it("shows deleted and unreadable states without requesting a deleted source", async () => {
    const a = anchor(), image = vi.fn(() => Promise.resolve(new Blob()));
    const off = bindCitationPreview(a, [{ title: "资料", quote: "原文还在", deleted: true, image }]);
    a.click(); expect(card()?.textContent).toContain("资料已删除"); expect(image).not.toHaveBeenCalled(); off();
    const off2 = bindCitationPreview(a, [{ title: "资料", quote: "原文", image: () => Promise.reject(new PreviewError(false)) }]);
    a.click(); await flush(); expect(card()?.textContent).toContain("无法读取原件"); off2();
  });
  it("releases image URLs on close and ignores image responses after closing", async () => {
    const create = vi.fn(() => "blob:preview"), revoke = vi.fn();
    Object.defineProperty(URL, "createObjectURL", { configurable: true, value: create });
    Object.defineProperty(URL, "revokeObjectURL", { configurable: true, value: revoke });
    const a = anchor(); const off = bindCitationPreview(a, [{ title: "资料", quote: "原文", image: () => Promise.resolve(new Blob(["image"])) }]);
    a.click(); await flush(); expect(card()?.querySelector("img")?.src).toBe("blob:preview");
    closeCitationPreview(); expect(revoke).toHaveBeenCalledWith("blob:preview"); off();
    let resolve!: (blob: Blob) => void;
    const off2 = bindCitationPreview(a, [{ title: "资料", quote: "原文", image: () => new Promise<Blob>((r) => { resolve = r; }) }]);
    a.click(); await flush(); closeCitationPreview(); resolve(new Blob()); await flush();
    expect(create).toHaveBeenCalledTimes(1); off2();
  });
});

it("decorates within the chosen section, never code, with every passage in the group", () => {
  const root = document.createElement("div"); root.replaceChildren(...new DOMParser().parseFromString('<p><a>讲义 p.2</a></p><pre><code><a>讲义 p.2</a>讲义 p.2</code></pre>', "text/html").body.childNodes);
  document.body.append(root);
  const s = section(); s.citations[0]!.passages.push({ ...s.citations[0]!.passages[0]!, quote: "另一处原文", deleted: true });
  const off = decorateWikiCitations(root, "p", s, port());
  (root.querySelector("p a") as HTMLElement).focus();
  expect(card()?.textContent).toContain("已经核对的原文"); expect(card()?.textContent).toContain("另一处原文");
  expect(card()?.textContent).toContain("资料已删除"); expect(root.querySelector("code a")?.getAttribute("tabindex")).toBeNull(); off();
});

it("chat uses the shared card, and the action reaches its existing delegated open handler", async () => {
  const root = document.createElement("div"); root.replaceChildren(...new DOMParser().parseFromString(citationsToMarkdown("〔讲义 p.2｜12｜src：「原文」〕", () => false), "text/html").body.childNodes);
  document.body.append(root); const open = vi.fn(); root.addEventListener("click", open); bindCitationLabels(root);
  root.querySelector<HTMLElement>("a")!.click(); expect(open).not.toHaveBeenCalled();
  expect(card()?.textContent).toContain("原文"); card()!.querySelector("button")!.click(); await flush();
  expect(open).toHaveBeenCalledOnce();
});

it("fetches images using the scoped wiki transport and surfaces deleted responses", async () => {
  const request = vi.fn(() => Promise.resolve({ status: 200, text: "", bytes: new ArrayBuffer(8) }));
  const load = citationImageLoader({ request }, () => ({ baseUrl: "http://localhost/", userId: "u" }));
  const address = { pageId: "p", sectionId: "s", citationId: "c", index: 1 };
  expect((await load(address)).type).toBe("image/png");
  expect(request).toHaveBeenCalledWith({ method: "GET", url: "http://localhost/wiki/pages/p/sections/s/citations/c/passages/1/image", headers: { "X-EvoWiki-User": "u" }, binary: true });
  request.mockResolvedValue({ status: 410, text: "", bytes: new ArrayBuffer(0) });
  await expect(load(address)).rejects.toThrow("资料已删除");
});

it("reading-view processor maps note line ranges to the current section and rejects stale text", () => {
  const s = section();
  const page = { page_id: "p", title: "概念", goal: "学概念", sections: [s], sources: [{ id: "src", title: "讲义", current_title: "讲义", kind: "pdf", origin: "book.pdf", deleted: false }], diff: null, collapsed: false, feedback: null, hand_edit: null } as unknown as PageOut;
  const md = renderWikiNote(toWikiNoteInput(page, new NameBook())).markdown;
  const line = md.split("\n").findIndex((x) => x.includes("#page=12"));
  page.sources[0]!.deleted = true; s.citations[0]!.passages[0]!.deleted = true;
  const root = document.createElement("div"); root.textContent = "正文讲义 p.2"; document.body.append(root);
  const children: MarkdownRenderChild[] = [];
  const ctx = { sourcePath: "wiki/p.md", getSectionInfo: () => ({ text: md, lineStart: line, lineEnd: line }), addChild: (child: MarkdownRenderChild) => children.push(child) } as unknown as MarkdownPostProcessorContext;
  const unsub = vi.fn();
  const process = citationPreviewPostProcessor({ owns: () => true, page: () => ({ page }), subscribe: () => unsub }, port());
  process(root, ctx); expect(root.querySelector(".evowiki-citation-anchor")).not.toBeNull();
  root.querySelector<HTMLElement>(".evowiki-citation-anchor")!.click(); expect(card()?.textContent).toContain("资料已删除");
  children.forEach((c) => c.unload()); expect(unsub).toHaveBeenCalledOnce();
  s.body = "改写后" + mark; process(root, ctx); expect(root.querySelector(".evowiki-citation-anchor")).toBeNull();
  children.forEach((c) => c.unload());
});


it("matches the note formatter's sanitized citation labels", () => {
  const root = document.createElement("div"), a = document.createElement("a");
  a.textContent = "讲义［预印本］ p.2"; root.append(a); document.body.append(root);
  const s = section(); s.citations[0]!.mark = "〔讲义[预印本] p.2｜12〕";
  const off = decorateWikiCitations(root, "p", s, port());
  a.focus(); expect(card()?.textContent).toContain("已经核对的原文"); off();
});
