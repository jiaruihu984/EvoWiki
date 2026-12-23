/**
 * What an interactive's fence holds, and whether a block may be drawn: the single place that turns a fence's text into a
 * block, an asset reference or an HTML interactive. Three forms, all drawn by evoui-block.ts:
 *
 *     ```evoui                      ```evoui                     ```evoui
 *     {"type":"evoui", …}           asset: <asset id>            asset: <asset id>
 *     ```                           ```                          kind: html
 *                                                                id: <interactive id>
 *                                                                title: <title>
 *                                                                height: <px>
 *                                                                ```
 *
 * The left form is what EvoWiki writes into a note (deep/evoui `block_fence`: the block JSON inline); the middle one points
 * at a stored block (`GET /wiki/assets/{id}`, meta.kind "evoui", cached as `<notes>/assets/<id>.json`); the right one points
 * at a stored HTML interactive (one of the library components, meta.kind "html", cached as `<notes>/assets/<id>.html`).
 *
 * The right form is the old ```embedded-html block (deep/contracts.py embed_block, still written by the server until it
 * moves to evoui) with the same fields, one for one: note/migrate-embedded-html.ts turns one into the other. Until then the
 * old fence is read here too (parseEmbedBlock) and drawn the same way.
 *
 * This file runs in the main window and only parses: an EvoUI block is validated and evaluated in the sandboxed frame
 * (frame/validate.ts, frame-host.ts), an HTML interactive runs in its own sandboxed frame (html-frame.ts).
 */
export const EVOUI_FENCE = "evoui";
/** The old fence of an HTML interactive (deep/contracts.py EMBED_FENCE); read until the server writes evoui only. */
export const EMBED_FENCE = "embedded-html";
/** spec.md / validate.py LIMITS.block, counted in characters of the block's JSON (the fence text is a bit longer: indentation). */
export const MAX_BLOCK_CHARS = 40_000;
/** The most fence text read at all (indented JSON of a block at its limit fits). */
const MAX_SOURCE_CHARS = 120_000;

/** deep/contracts.py: an interactive id. */
const INTERACTIVE_ID = /^[a-z0-9][a-z0-9-]{1,63}$/;
/** deep/store.py: an asset id (the file name the block's src points at). */
const ASSET_ID = /^[A-Za-z0-9_-]{1,100}$/;
/** Windows device names: `assets/con.html` and the like misbehave there, so they are never an asset file name. */
const RESERVED_NAME = /^(con|prn|aux|nul|com[1-9]|lpt[1-9])$/i;
/** An asset id that is also a safe file name on every platform. */
export const validAssetId = (id: string): boolean => ASSET_ID.test(id) && !RESERVED_NAME.test(id);
const MIN_HEIGHT = 400;
const MAX_HEIGHT = 1600;

/** An HTML interactive: its interactive id, where its file is (relative to the note), its title and its first height. */
export interface EmbedBlock { id: string; src: string; title: string; height: number }

type EvouiSource =
  | { kind: "block"; block: unknown }
  | { kind: "asset"; id: string }
  | { kind: "html"; block: EmbedBlock }
  | { kind: "invalid" };

/** One `key: value` per line (blank lines skipped, keys outside `keys` ignored); null for any other line or a repeated key. */
function keyValues(source: string, keys: ReadonlySet<string>): Map<string, string> | null {
  const got = new Map<string, string>();
  for (const raw of source.split(/\r\n?|\n/)) {
    if (raw.trim() === "") continue;
    const m = /^\s*([A-Za-z_][A-Za-z0-9_-]*)\s*:(.*)$/.exec(raw);
    if (!m) return null;
    const key = m[1]!;
    if (!keys.has(key)) continue;
    if (got.has(key)) return null;
    got.set(key, m[2]!.trim());
  }
  return got;
}

/** id / title / height checked as the old block's rules have them; null when one is missing or out of range. */
function htmlFields(got: Map<string, string>, src: string): EmbedBlock | null {
  const id = got.get("id"), title = got.get("title"), height = got.get("height");
  if (id === undefined || title === undefined || height === undefined) return null;
  if (!INTERACTIVE_ID.test(id) || !safeSrc(src) || !/^[0-9]{1,5}$/.test(height)) return null;
  const px = Number(height);
  if (px < MIN_HEIGHT || px > MAX_HEIGHT) return null;
  return { id, src, title, height: px };
}

const EMBED_KEYS = new Set(["type", "id", "src", "title", "height"]);

/**
 * The old ```embedded-html fence. Null — never a guessed default — when a line is not `key: value`, a key repeats or is
 * missing, `type` is not embedded-html, `id` is not an interactive id, `src` fails safeSrc, or `height` is not an integer in
 * 400–1600.
 */
export function parseEmbedBlock(source: string): EmbedBlock | null {
  const got = keyValues(source, EMBED_KEYS);
  if (got === null || got.get("type") !== EMBED_FENCE) return null;
  const src = got.get("src");
  return src === undefined ? null : htmlFields(got, src);
}

const HTML_REF_KEYS = new Set(["asset", "kind", "id", "title", "height"]);

/** JSON inline (starts with `{`), one `asset: <id>` line, or the HTML reference; anything else is invalid, never guessed. */
export function parseEvouiSource(source: string): EvouiSource {
  const text = source.trim();
  if (text.length === 0 || text.length > MAX_SOURCE_CHARS) return { kind: "invalid" };
  if (text.startsWith("{")) {
    try { return { kind: "block", block: JSON.parse(text) as unknown }; } catch { return { kind: "invalid" }; }
  }
  const lines = text.split(/\r\n?|\n/).map((l) => l.trim()).filter((l) => l !== "");
  if (lines.length === 1) {
    const m = /^asset\s*:\s*(\S+)$/.exec(lines[0]!);
    return m && validAssetId(m[1]!) ? { kind: "asset", id: m[1]! } : { kind: "invalid" };
  }
  const got = keyValues(text, HTML_REF_KEYS);
  const asset = got?.get("asset");
  if (got === null || got.get("kind") !== "html" || asset === undefined || !validAssetId(asset)) return { kind: "invalid" };
  const block = htmlFields(got, `assets/${asset}.html`);
  return block === null ? { kind: "invalid" } : { kind: "html", block };
}

/** The old fence's text as an EvouiSource: an HTML interactive, or invalid. */
export function embedSource(source: string): EvouiSource {
  const block = parseEmbedBlock(source);
  return block === null ? { kind: "invalid" } : { kind: "html", block };
}

/**
 * A relative `.html` path inside the vault: no URL scheme, no leading `/`, no `..` anywhere, no backslash, no empty or
 * `.` segment, no query / fragment / percent-escape / control character.
 */
export function safeSrc(src: string): boolean {
  if (src.length === 0 || src.length > 300) return false;
  if (!/\.html$/i.test(src)) return false;
  if (src.includes("..") || src.startsWith("/") || /^[A-Za-z][A-Za-z0-9+.-]*:/.test(src)) return false;
  // eslint-disable-next-line no-control-regex -- a vault path with a control character is refused
  if (/[\\?#%:\u0000-\u001f\u007f]/.test(src)) return false;
  return src.split("/").every((seg) => seg !== "" && seg !== ".");
}

/** The vault path of `src` relative to the note at `notePath` (its folder); null when src is not safe. */
export function resolveSrc(src: string, notePath: string): string | null {
  if (!safeSrc(src)) return null;
  const slash = notePath.lastIndexOf("/");
  return slash < 0 ? src : `${notePath.slice(0, slash)}/${src}`;
}

/** The asset id when src is exactly `assets/<asset id>.html` (what EvoWiki writes), else null. */
export function assetIdOfSrc(src: string): string | null {
  const m = /^assets\/([^/]+)\.html$/.exec(src);
  return m && validAssetId(m[1]!) ? m[1]! : null;
}

/** The block's own fallback text when it has one (clipped to the spec's limit), else null. */
export function fallbackOf(block: unknown): string | null {
  if (block === null || typeof block !== "object") return null;
  const f = (block as { fallback?: unknown }).fallback;
  return typeof f === "string" && f.trim() !== "" ? f.trim().slice(0, 1500) : null;
}
