// TODO(remove-after-v1-migration): goes with migrate-embedded-html.ts.
import { describe, expect, it } from "vitest";
import { EMBED_FENCE, parseEmbedBlock, parseEvouiSource } from "../evoui/block";
import { validateBlock } from "../evoui/frame/validate";
import { writtenFrom } from "./edit-diff";
import { noteBlock, parseWikiFile, renderWikiNote, WIKI_END, WIKI_START, wikiHash } from "./format";
import { planHandEdit } from "./hand-edit";
import { embeddedHtmlFences, migrateEmbeddedHtmlBlocks, UNREADABLE_INFO } from "./migrate-embedded-html";
import { syncWithVault, type WikiNoteVault } from "./sync";
import type { WikiNoteInput, WikiNoteSection } from "./types";
import { loadWritten } from "./written";

/** A library component exactly as deep/contracts.py embed_block writes it, and the evoui form the note writer gives it. */
const EMBED = "```embedded-html\ntype: embedded-html\nid: z-steps\nsrc: assets/demo-z-steps.html\ntitle: 点一下: 看 z\nheight: 400\n```";
const EVOUI_HTML = "```evoui\nasset: demo-z-steps\nkind: html\nid: z-steps\ntitle: 点一下: 看 z\nheight: 400\n```";
const BARE_HTML = "<!-- 我写的 -->\n<div id=\"a\">50%% 拖一拖</div>\n<script>document.getElementById('a').textContent = 'ok';</script>";
const BARE = `\`\`\`embedded-html\n${BARE_HTML}\n\`\`\``;
const BROKEN = "```embedded-html\ntype: embedded-html\nid: z-steps\nsrc: ../outside.html\ntitle: 坏的\nheight: 99\n```";
const inner = (fence: string): string => fence.split("\n").slice(1, -1).join("\n");

describe("migrateEmbeddedHtmlBlocks", () => {
  it("a library component becomes the evoui `kind: html` reference with the same fields", () => {
    expect(migrateEmbeddedHtmlBlocks(`前文\n\n${EMBED}\n\n后文`)).toBe(`前文\n\n${EVOUI_HTML}\n\n后文`);
    expect(parseEvouiSource(inner(EVOUI_HTML))).toEqual({ kind: "html", block: parseEmbedBlock(inner(EMBED)) });
  });

  it("a hand-written bare block becomes an evoui block with one app node holding exactly its HTML, through the note writer too", () => {
    const out = migrateEmbeddedHtmlBlocks(BARE);
    expect(out.split("\n")[0]).toBe("```evoui");
    const block = (s: string) => {
      const src = parseEvouiSource(inner(s));
      if (src.kind !== "block") throw new Error(src.kind);
      return src.block as { type: string; body: { kind: string; id: string; html: string }; fallback: string; state: object; derived: object };
    };
    expect(block(out)).toMatchObject({ type: "evoui", state: {}, derived: {}, body: { kind: "app", id: "embedded-html", html: BARE_HTML } });
    expect(block(out).fallback).not.toBe("");
    // the frame's own validator (the spec's rules + the guard) draws it
    expect(validateBlock(block(out))).toMatchObject({ ok: true });
    // `<!--` and `%%` are escaped in the JSON, so the note writer (which escapes them outside JSON) leaves the HTML whole
    expect(block(noteBlock(BARE)).body.html).toBe(BARE_HTML);
  });

  it("a block that cannot be read stays: the same lines in a plain fence whose info string says why", () => {
    const out = migrateEmbeddedHtmlBlocks(`a\n\n${BROKEN}\n\nb`);
    const lines = out.split("\n");
    expect(lines[2]).toBe(`\`\`\`${UNREADABLE_INFO}`);
    expect(lines.slice(3).join("\n")).toBe(`${inner(BROKEN)}\n\`\`\`\n\nb`);
    expect(out).not.toMatch(new RegExp(`^\`\`\`${EMBED_FENCE}`, "m"));
    expect(migrateEmbeddedHtmlBlocks("```embedded-html\n```")).toBe(`\`\`\`${UNREADABLE_INFO}\n\`\`\``);
  });

  it("left as it is: another src, another key order, an unclosed fence, a fence inside another fence, plain text", () => {
    for (const md of [
      EMBED.replace("assets/demo-z-steps.html", "mine/x.html"),
      EMBED.replace("id: z-steps\nsrc: assets/demo-z-steps.html", "src: assets/demo-z-steps.html\nid: z-steps"),
      EMBED.slice(0, -4),
      `\`\`\`\`md\n${EMBED}\n\`\`\`\``,
      "embedded-html 只是一个词",
    ]) {
      expect(migrateEmbeddedHtmlBlocks(md), md).toBe(md);
      expect(embeddedHtmlFences(md), md).toEqual([]);
    }
  });

  it("idempotent, and every block changed is listed as its exact text", () => {
    const md = `x\n\n${EMBED}\n\ny\n\n${BARE}\n\n${BROKEN}\n\n${EMBED}\n`;
    const once = migrateEmbeddedHtmlBlocks(md);
    expect(migrateEmbeddedHtmlBlocks(once)).toBe(once);
    expect(noteBlock(noteBlock(md))).toBe(noteBlock(md));
    expect(embeddedHtmlFences(md)).toEqual([EMBED, BARE, BROKEN, EMBED]);
    expect(embeddedHtmlFences(once)).toEqual([]);
  });
});

/** The vault in memory: what sync.ts reads and writes (the note, its backup, its written copy). */
class MemoryVault implements WikiNoteVault {
  files = new Map<string, string>();
  folders = new Set<string>();
  list(p: string) {
    const direct = (paths: Iterable<string>) => [...paths].filter((f) => f.startsWith(`${p}/`) && !f.slice(p.length + 1).includes("/"));
    return Promise.resolve({ files: direct(this.files.keys()), folders: direct(this.folders) });
  }
  removeFile(p: string) { this.files.delete(p); return Promise.resolve(); }
  removeEmptyDir(p: string) { this.folders.delete(p); return Promise.resolve(); }
  occupied(path: string) { return Promise.resolve(this.files.has(path) || this.folders.has(path)); }
  read(path: string) { const t = this.files.get(path); return t === undefined ? Promise.reject(new Error(path)) : Promise.resolve(t); }
  readHidden(path: string) { return Promise.resolve(this.files.get(path) ?? null); }
  create(path: string, text: string) {
    if (this.files.has(path)) return Promise.reject(new Error("exists"));
    this.files.set(path, text);
    return Promise.resolve();
  }
  process(path: string, fn: (d: string) => string) { const out = fn(this.files.get(path)!); this.files.set(path, out); return Promise.resolve(out); }
  rename() { return Promise.reject(new Error("no rename")); }
  trash(p: string) { this.files.delete(p); return Promise.resolve(); }
  ensureFolder(path: string) { this.folders.add(path); return Promise.resolve(); }
  listMarkdown(folder: string) { return [...this.files.keys()].filter((p) => p.startsWith(`${folder}/`) && p.endsWith(".md")).sort(); }
  backups(): string[] { return [...this.files.keys()].filter((p) => p.startsWith(".evowiki/backups/")); }
}

const NOW = new Date("2026-12-18T08:00:00.000Z");
let n = 0;
const deps = (v: MemoryVault) => ({ store: v, now: () => NOW, rand: () => `r${String(++n)}` });
const sec = (id: string, body: string, o: Partial<WikiNoteSection> = {}): WikiNoteSection =>
  ({ id, heading: `标题${id}`, role: "explain", cue: "", body, folded: false, fingerprint: `fp-${id}`, ...o });
/** The page as the server still sends it until T-16: its interactives as embedded-html. */
const page = (body = `先看图。\n\n${EMBED}\n\n再看一句。`): WikiNoteInput => ({
  pageId: "p_mig", title: "迁移", goal: "", diffText: null, collapsed: false, sections: [sec("s1", "开头。"), sec("s2", body)],
});
const PATH = "EvoWiki/迁移.md";
const bodyOf = (note: string): string => note.slice(note.indexOf(`${WIKI_START}\n`) + WIKI_START.length + 1, note.indexOf(WIKI_END));

/** A note exactly as the writer before this release left it: the interactive as embedded-html, its hash over that body. */
function oldNote(input: WikiNoteInput): string {
  const { markdown, hash } = renderWikiNote(input, NOW);
  const body = bodyOf(markdown);
  const oldBody = body.split(EVOUI_HTML).join(EMBED);
  const note = markdown.replace(body, oldBody).replace(hash.slice("sha256:".length), wikiHash(input.pageId, oldBody).slice("sha256:".length));
  const p = parseWikiFile(note);
  if (p.kind !== "one" || p.edited || !note.includes(EMBED)) throw new Error("not an unedited old note");
  return note;
}

describe("the migration on the note sync path", () => {
  it("an unedited old note: backed up, rewritten with evoui, never flagged edited, its written copy kept for the new hash", async () => {
    const v = new MemoryVault();
    const old = oldNote(page());
    v.files.set(PATH, old);
    expect(await syncWithVault(deps(v), "EvoWiki", page())).toBe("updated");
    const note = v.files.get(PATH)!;
    expect(note).toContain(EVOUI_HTML);
    expect(note).not.toContain("embedded-html");
    const p = parseWikiFile(note);
    expect(p.kind === "one" && !p.edited).toBe(true);
    expect(v.backups().map((b) => v.files.get(b))).toEqual([old]);
    const w = p.kind === "one" ? await loadWritten(v, "p_mig", p.hash) : null;
    expect(w?.body).toBe(bodyOf(note));
  });

  it("no loop with a server that still sends embedded-html: the next syncs are unchanged (no write, no backup)", async () => {
    const v = new MemoryVault();
    v.files.set(PATH, oldNote(page()));
    await syncWithVault(deps(v), "EvoWiki", page());
    const after = v.files.get(PATH)!, backups = v.backups().length;
    for (let i = 0; i < 3; i++) expect(await syncWithVault(deps(v), "EvoWiki", page())).toBe("unchanged");
    expect(v.files.get(PATH)).toBe(after);
    expect(v.backups()).toHaveLength(backups);
  });

  it("once the server writes the evoui form itself, the migrated note is already current", async () => {
    const v = new MemoryVault();
    v.files.set(PATH, oldNote(page()));
    await syncWithVault(deps(v), "EvoWiki", page());
    expect(await syncWithVault(deps(v), "EvoWiki", page(`先看图。\n\n${EVOUI_HTML}\n\n再看一句。`))).toBe("unchanged");
  });

  it("a note the user edited by hand is not touched: it keeps its embedded-html block byte for byte", async () => {
    const v = new MemoryVault();
    const mine = oldNote(page()).replace("再看一句。", "再看一句，我加了一句。");
    v.files.set(PATH, mine);
    expect(await syncWithVault(deps(v), "EvoWiki", page())).toBe("user_edited");
    expect(v.files.get(PATH)).toBe(mine);
    expect(v.backups()).toEqual([]);
  });

  it("a new note is written with evoui at once", async () => {
    const v = new MemoryVault();
    expect(await syncWithVault(deps(v), "EvoWiki", page(`${BARE}\n\n${BROKEN}`))).toBe("created");
    const note = [...v.files.entries()].find(([k]) => k.endsWith(".md"))![1];
    expect(note).not.toMatch(/^```embedded-html/m);
    expect(note).toContain(`\`\`\`${UNREADABLE_INFO}`);
  });
});

describe("a hand edit of a migrated note sends the server its own text", () => {
  const edit = (input: WikiNoteInput, from: string, to: string) => {
    const { markdown } = renderWikiNote(input, NOW);
    const p = planHandEdit(markdown.replace(from, to), writtenFrom(input), []);
    if (p.kind !== "ok") throw new Error(JSON.stringify(p));
    return p.edit.sections![0]!;
  };

  it("a library component: the body holds the embedded-html block, the note body what the note shows", () => {
    const s = edit(page(), "再看一句。", "再看一句，改过。");
    expect(s.body).toBe(`先看图。\n\n${EMBED}\n\n再看一句，改过。`);
    expect(s.note_body).toContain(EVOUI_HTML);
  });

  it("a bare block (one JSON line in the note, several lines on the server): the lines around it still read back exactly", () => {
    const s = edit(page(`先看图。\n\n${BARE}\n\n再看一句。\n\n${BROKEN}\n\n末尾。`), "末尾。", "末尾，改过。");
    expect(s.body).toBe(`先看图。\n\n${BARE}\n\n再看一句。\n\n${BROKEN}\n\n末尾，改过。`);
  });

  it("an edit inside a migrated block is refused, as for any interactive", () => {
    const { markdown } = renderWikiNote(page(), NOW);
    expect(planHandEdit(markdown.replace("asset: demo-z-steps\n", "asset: other\n"), writtenFrom(page()), [])).toMatchObject({ kind: "unsafe", why: "block" });
  });
});
