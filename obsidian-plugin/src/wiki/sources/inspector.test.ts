import type { App } from "obsidian";
import { expect, it, vi } from "vitest";
import type { SourcePreview } from "../../generated/sources";
import { SourceInspector } from "./inspector";

it("keeps the latest search visible when the initial preview arrives late", async () => {
  let resolvePreview!: (page: SourcePreview) => void;
  const api = {
    previewSource: vi.fn(() => new Promise<SourcePreview>((resolve) => { resolvePreview = resolve; })),
    searchSource: vi.fn().mockResolvedValue({
      hits: [{ page: 4, text: "retrieved passage" }],
      diagnostics: { chunk_count: 8, vector_hits: 3, lexical_hits: 1, cache_hit: true, elapsed_ms: 2 },
    }),
  };
  const modal = new SourceInspector({} as App, "source1", "Book", api);
  modal.onOpen();
  const content = modal.contentEl;
  content.querySelector("input")!.value = " term ";
  content.querySelector("form")!.dispatchEvent(new Event("submit", { cancelable: true }));
  await vi.waitFor(() => expect(content.textContent).toContain("retrieved passage"));
  expect(api.searchSource).toHaveBeenCalledWith("source1", "term");
  resolvePreview({ chunks: [], next_offset: null });
  await Promise.resolve();
  expect(content.textContent).toContain("retrieved passage");
  expect(content.querySelector('[role="status"]')?.textContent).toBe("");
});
