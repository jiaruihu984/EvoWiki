import { afterEach, describe, expect, it } from "vitest";
import { setUiLanguage } from "../../i18n";
import { fromNoteBlock, renderWikiBody } from "./format";
import type { PageSourceOut } from "../schema";
import type { WikiNoteInput } from "./types";

const src = (over: Partial<PageSourceOut> = {}): PageSourceOut =>
  ({ id: "s1", title: "讲义", current_title: "讲义", kind: "pdf", origin: "EvoWiki/资料/讲义.pdf", deleted: false, page_offset: null, ...over });
const page = (body: string, sources: PageSourceOut[]): WikiNoteInput => ({ pageId: "p1", title: "T", goal: "", diffText: null, collapsed: false, sources,
  sections: [{ id: "a", heading: "H", role: "explain", cue: "", body, folded: false, fingerprint: "f" }] });
const written = (body: string, sources: PageSourceOut[]): string => renderWikiBody(page(body, sources));
/** The section text again, from the note's block (without the heading line the note adds). */
const back = (note: string, sources: PageSourceOut[]): string => fromNoteBlock(note, sources).replace(/^## H\n\n/, "").trimEnd();
afterEach(() => { setUiLanguage("zh"); });

describe("note markers go through tr() and read back in either language", () => {
  const mark = "样本方差除以 n − 1";
  const stored = `方差见⟦待查证：${mark}⟧，来源〔讲义 p.12〕`;
  it("writes the pill and the 已删除 suffix in the UI language", () => {
    const gone = [src({ deleted: true })];
    setUiLanguage("zh");
    expect(written(stored, gone)).toContain(">待查证</span>");
    expect(written(stored, gone)).toContain("讲义 p.12（已删除）");
    setUiLanguage("en");
    const en = written(stored, gone);
    expect(en).toContain(">To verify</span>");
    expect(en).toContain("讲义 p.12 (deleted)");
    expect(en).not.toMatch(/待查证|已删除/);
  });
  it.each([["zh", "en"], ["en", "zh"]] as const)("a note written in %s parses back to the stored marks when the UI is %s", (wrote, reads) => {
    const gone = [src({ deleted: true })];
    setUiLanguage(wrote);
    const note = written(stored, gone);
    setUiLanguage(reads);
    expect(back(note, gone)).toBe(stored);
  });
});

describe("PageSourceOut.page_offset", () => {
  const web = (over: Partial<PageSourceOut> = {}) => src({ kind: "url", origin: "https://example.com/x", ...over });
  const stored = "公式见〔讲义 p.12｜14〕与〔讲义 p.20–21｜22〕。";
  it("round-trips the 「｜PDF页」 of a citation to a material with no file in the vault, and of a deleted one", () => {
    for (const s of [web({ page_offset: 2 }), src({ deleted: true, page_offset: 2 })]) {
      const note = written(stored, [s]);
      expect(note).not.toContain("｜");
      expect(back(note, [s])).toBe(stored);
    }
  });
  it("without the field (or null) the printed page alone comes back, as before", () => {
    for (const s of [web(), web({ page_offset: null }), src({ deleted: true })]) {
      expect(back(written(stored, [s]), [s])).toBe("公式见〔讲义 p.12〕与〔讲义 p.20–21〕。");
    }
  });
});
