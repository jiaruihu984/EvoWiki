// TODO(remove-after-v1-migration): the server writes ```evoui, and one release later every note has been
// rewritten once; then this file, its call in format.ts block(), its use in hand-edit.ts and the embedded-html fence go.
/**
 * The one-time move of a wiki note's old ```embedded-html blocks to ```evoui. Pure (no vault, no app: this module also runs
 * outside Obsidian, scripts/demo-vault).
 *
 * When it runs: it is part of the note writer (format.ts block(): what a section's text becomes in the note). So it runs on
 * exactly the path that writes generated text into a note, and nowhere else:
 * - the note's body, its evowiki_hash and its written copy (.evowiki/written, written.ts) all come from that one render, so a
 *   migrated note is never "edited": its hash is the hash of what was written;
 * - an unedited note written before this release no longer matches the render, so its next sync rewrites it like any other
 *   page update: sync.ts update() first backs it up under.evowiki/backups, then writes it only if the file is still exactly
 *   what was backed up;
 * - a note the user edited by hand is never rewritten by a sync, so the migration leaves it alone: its blocks stay
 *   ```embedded-html and keep rendering through the still-registered fence (evoui-block.ts);
 * - the server still sends embedded-html until T-16: every sync renders it to the same evoui text, so the note stays
 *   "unchanged" (no write, no backup, no loop); once the server sends evoui itself, the move does nothing.
 * Notes outside the wiki (the user's own) are never touched.
 *
 * What each block becomes (only a fence at the start of a line, exactly ```embedded-html, closed; one inside another fence
 * or left open is not touched):
 * - a library component exactly as the server writes it (deep/contracts.py embed_block: type / id / src `assets/<id>.html` /
 *   title / height): the evoui `kind: html` asset reference with the same fields (evoui/block.ts), drawn the same way;
 * - a hand-written bare block (raw HTML inside the fence, which the old block could not draw): an evoui block holding one
 *   `app` node with that HTML (evoui `app`: sandboxed, run only after 运行这个交互 since the server did not write it);
 * - a block that cannot be read either way: the same lines in a plain ```text fence whose info string says why, so the
 *   content is still there and shows as code;
 * - a block that reads but is neither (another src, keys in another order): left as it is, the fence still draws it.
 *
 * Each form maps back to exactly one original (embeddedHtmlFences lists what changed), so a hand edit sends the server its
 * own text for these blocks (hand-edit.ts readingBody).
 */
import { assetIdOfSrc, EMBED_FENCE, EVOUI_FENCE, parseEmbedBlock } from "../evoui/block";
import { FenceScanner } from "./fences";

const OPEN = new RegExp(`^\`\`\`${EMBED_FENCE}[ \\t]*$`);
const CLOSE = /^```[ \t]*$/;
/** evoui APP.html: the longest `app` html. A longer bare block is kept as text. */
const MAX_APP_HTML = 60_000;
/** The info string of a block that could not be read: one fixed note, the same in every language (the note's hash must not follow the UI language). */
export const UNREADABLE_INFO = "text embedded-html（无法解析，原样保留 / unreadable, kept as is）";

/** The app node's id: marks the block as moved from a bare embedded-html block. */
const APP_ID = "embedded-html";

/** The evoui block for a bare HTML block: one `app` node (evoui/app); `<!--` and `%%` escaped so the note writer leaves them be. */
function appBlock(html: string): string {
  const block = {
    type: "evoui", title: "网页交互 / Web interaction", question: "这段网页交互原是一个 embedded-html 块。/ This web interaction was an embedded-html block.",
    state: {}, derived: {}, body: { kind: "app", id: APP_ID, html },
    fallback: "这段网页交互在这里运行不了。/ This web interaction cannot run here.",
  };
  return JSON.stringify(block).replace(/<!--/g, "\\u003c!--").replace(/%%/g, "%\\u0025");
}

/** The evoui text for one old block's inner lines, or null when it stays as it is. */
function migrated(inner: string[]): { open: string; inner: string[] } | null {
  const text = inner.join("\n");
  const b = parseEmbedBlock(text);
  if (b !== null) {
    const asset = assetIdOfSrc(b.src);
    const canonical = ["type: embedded-html", `id: ${b.id}`, `src: ${b.src}`, `title: ${b.title}`, `height: ${String(b.height)}`];
    if (asset === null || text !== canonical.join("\n")) return null;
    return { open: `\`\`\`${EVOUI_FENCE}`, inner: [`asset: ${asset}`, "kind: html", `id: ${b.id}`, `title: ${b.title}`, `height: ${String(b.height)}`] };
  }
  const html = text.trim();
  if (html.startsWith("<") && text.length <= MAX_APP_HTML) return { open: `\`\`\`${EVOUI_FENCE}`, inner: [appBlock(text)] };
  return { open: `\`\`\`${UNREADABLE_INFO}`, inner };
}

/** Each old block of `markdown` the move changes: its exact text (fence lines included) and what it becomes. */
function moves(markdown: string): { from: string; to: string; start: number; end: number }[] {
  const lines = markdown.split("\n");
  const out: { from: string; to: string; start: number; end: number }[] = [];
  const scan = new FenceScanner();
  let open: number | null = null;
  lines.forEach((l, i) => {
    const k = scan.step(l);
    if (k === "open") open = OPEN.test(l) ? i : null;
    else if (k === "close" && open !== null) {
      const start = open;
      open = null;
      if (!CLOSE.test(l)) return;
      const m = migrated(lines.slice(start + 1, i));
      if (m !== null) out.push({ from: lines.slice(start, i + 1).join("\n"), to: [m.open, ...m.inner, "```"].join("\n"), start, end: i });
    }
  });
  return out;
}

/** `markdown` with its old embedded-html blocks moved to evoui (see above); everything else byte for byte. Idempotent. */
export function migrateEmbeddedHtmlBlocks(markdown: string): string {
  const found = moves(markdown);
  if (found.length === 0) return markdown;
  const lines = markdown.split("\n");
  for (const m of [...found].reverse()) lines.splice(m.start, m.end - m.start + 1, m.to);
  return lines.join("\n");
}

/** The old blocks of `markdown` the move changes, each as its exact text (fence lines included), in order. */
export function embeddedHtmlFences(markdown: string): string[] {
  return moves(markdown).map((m) => m.from);
}
