/**
 * The written copy (Q8, revised): before the plugin creates or rewrites a page's note, it keeps the generated body it
 * is about to write under.evowiki/written/<pk>/<hash>.json (pk = the first 32 hex characters of sha256(page id): a
 * page id may hold "/" or ":"; hash = the hex of the note's evowiki_hash). The note names its copy by the hash it
 * stores, so the copy is exact whatever the server did later, and a file is never overwritten (content-addressed:
 * an existing file already holds the same body). A hand edit is read against it (hand-edit.ts).
 *
 * Local only: nothing here leaves the vault. A copy that does not parse, or whose body does not hash to its name, is
 * ignored (fail closed). A failed write is logged and reported so sync preserves local content.
 */
import { createHash } from "node:crypto";
import { normalizeBody, parseWikiFile, wikiHash } from "./format";
import { type Written, type WrittenSection, writtenFallback, writtenFrom } from "./edit-diff";
import { type HandEditPlan, planHandEdit } from "./hand-edit";
import { migrateEmbeddedHtmlBlocks } from "./migrate-embedded-html";
import type { WikiNoteInput } from "./types";

/** The vault side the written copy needs: E3a's create-only writes plus a read of a hidden (unindexed) file. */
export interface WrittenStore {
  occupied(path: string): Promise<boolean>;
  ensureFolder(path: string): Promise<void>;
  create(path: string, text: string): Promise<void>;
  /** A file's text under .evowiki/ (not indexed by Obsidian), or null when there is none. */
  readHidden(path: string): Promise<string | null>;
}

export interface WrittenScope {
  accountId?: string;
  generation?: string;
}

const WRITTEN_ROOT = ".evowiki/written";
const HASH = /^sha256:([0-9a-f]{64})$/;

const pageKey = (pageId: string): string => createHash("sha256").update(pageId, "utf8").digest("hex").slice(0, 32);

/** The copy's folder and path for a page and a note hash (`sha256:<hex>`); null for a hash of another shape. */
export function writtenPath(pageId: string, hash: string): { dir: string; path: string } | null {
  const m = HASH.exec(hash);
  if (m === null) return null;
  const dir = `${WRITTEN_ROOT}/${pageKey(pageId)}`;
  return { dir, path: `${dir}/${m[1]!}.json` };
}

function writtenPaths(pageId: string, hash: string): { dir: string; draft: string; base: string; official: string } | null {
  const m = HASH.exec(hash);
  if (m === null) return null;
  const dir = `${WRITTEN_ROOT}/${pageKey(pageId)}`;
  const hex = m[1]!;
  return { dir, draft: `${dir}/${hex}.draft.json`, base: `${dir}/${hex}.json`, official: `${dir}/${hex}.official.json` };
}

function hasTrustedFingerprints(w: Written): boolean {
  return w.layout.sections.every((s) => s.src !== undefined && Boolean(s.src.fingerprint));
}

function isTrustedOfficial(w: Written): boolean {
  return w.draft !== true && hasTrustedFingerprints(w);
}

function sameSections(a: readonly WrittenSection[], b: readonly WrittenSection[], requireExactMeta: boolean): boolean {
  if (a.length !== b.length) return false;
  for (let i = 0; i < a.length; i++) {
    const x = a[i]!, y = b[i]!;
    if (x.id !== y.id || x.from !== y.from || x.to !== y.to) return false;
    if (requireExactMeta) {
      if (x.label !== y.label || x.artifactId !== y.artifactId) return false;
    } else if (x.artifactId !== undefined && x.artifactId !== y.artifactId) {
      return false;
    }
    if (x.src === undefined) {
      if (requireExactMeta && y.src !== undefined) return false;
      continue;
    }
    if (y.src === undefined) return false;
    if (x.src.role !== y.src.role || x.src.heading !== y.src.heading || x.src.cue !== y.src.cue
      || migrateEmbeddedHtmlBlocks(x.src.body) !== migrateEmbeddedHtmlBlocks(y.src.body) || x.src.folded !== y.src.folded
      || (x.src.noteBody ?? undefined) !== (y.src.noteBody ?? undefined)) {
      return false;
    }
    if (requireExactMeta) {
      if ((x.src.fingerprint ?? undefined) !== (y.src.fingerprint ?? undefined)) return false;
    } else if (x.src.fingerprint && x.src.fingerprint !== y.src.fingerprint) {
      return false;
    }
  }
  return true;
}

function sameWritten(a: Written, b: Written): boolean {
  const bothOfficial = isTrustedOfficial(a) && isTrustedOfficial(b);
  return a.pageId === b.pageId && a.hash === b.hash && a.body === b.body
    && Boolean(a.draft) === Boolean(b.draft)
    && a.accountId === b.accountId
    && (bothOfficial || a.generation === b.generation)
    && sameSections(a.layout.sections, b.layout.sections, true);
}

/** Whether `candidate` may upgrade `existing` (same account, page, generation, body, section structure; no conflicting baseline). */
function canUpgrade(existing: Written, candidate: Written): boolean {
  return existing.pageId === candidate.pageId
    && existing.hash === candidate.hash
    && normalizeBody(existing.body) === normalizeBody(candidate.body)
    && existing.accountId === candidate.accountId
    && existing.generation === candidate.generation
    && sameSections(existing.layout.sections, candidate.layout.sections, false);
}

function matchesScope(w: Written, scope?: WrittenScope): boolean {
  if (scope === undefined) return true;
  if (scope.accountId !== undefined && w.accountId !== undefined && w.accountId !== scope.accountId) return false;
  if (w.draft === true && scope.generation !== undefined && w.generation !== undefined && w.generation !== scope.generation) return false;
  return true;
}

function serializeWritten(w: Written): string {
  return JSON.stringify({
    v: 1,
    page_id: w.pageId,
    hash: w.hash,
    body: w.body,
    ...(w.draft ? { draft: true } : {}),
    ...(w.accountId !== undefined ? { account_id: w.accountId } : {}),
    ...(w.generation !== undefined ? { generation: w.generation } : {}),
    layout: w.layout,
  });
}

/**
 * Keeps the copy of what is about to be written for `input`.
 * - Streaming drafts (`status === "writing"`) are stored separately and never downgrade an official baseline.
 * - Official versions upgrade a matching draft or unfingerprinted snapshot only within the same account, page,
 *   generation, and section structure.
 * - Returns false when the hidden snapshot cannot be safely persisted or an incompatible version collides on hash.
 */
export async function keepWritten(store: WrittenStore, input: WikiNoteInput): Promise<boolean> {
  try {
    const w = writtenFrom(input);
    const at = writtenPaths(w.pageId, w.hash);
    if (at === null) return false;
    const payload = serializeWritten(w);

    const officialOcc = await store.occupied(at.official);
    const baseOcc = await store.occupied(at.base);
    const draftOcc = await store.occupied(at.draft);
    const existingOfficial = officialOcc ? await readWrittenAt(store, at.official, w.pageId, w.hash, false) : null;
    const existingBase = baseOcc ? await readWrittenAt(store, at.base, w.pageId, w.hash, false) : null;
    const existingDraft = draftOcc ? await readWrittenAt(store, at.draft, w.pageId, w.hash, true) : null;

    if (w.draft === true) {
      // Late streaming draft must never downgrade an existing official snapshot (and never cross account boundaries).
      if (officialOcc) return existingOfficial !== null && existingOfficial.accountId === w.accountId;
      if (baseOcc) return existingBase !== null && existingBase.accountId === w.accountId;
      if (draftOcc) return existingDraft !== null && existingDraft.accountId === w.accountId;
      await store.ensureFolder(at.dir);
      await store.create(at.draft, payload);
      return true;
    }

    if (officialOcc) {
      if (existingOfficial === null) return false;
      if (sameWritten(existingOfficial, w)) return true;
      // Never downgrade an official baseline with an unfingerprinted write; never replace with a different official version.
      return !isTrustedOfficial(w) && existingOfficial.accountId === w.accountId && existingOfficial.generation === w.generation;
    }

    if (baseOcc) {
      if (existingBase === null) return false;
      if (sameWritten(existingBase, w)) return true;
      if (isTrustedOfficial(existingBase)) {
        // Late unfingerprinted write must not downgrade; a different official version cannot substitute.
        return !isTrustedOfficial(w) && existingBase.accountId === w.accountId && existingBase.generation === w.generation;
      }
      if (!isTrustedOfficial(w)) {
        // Both lack trusted fingerprints (legacy sync, e.g. embedded-html -> evoui): keep existing when same scope/layout.
        return existingBase.accountId === w.accountId && existingBase.generation === w.generation
          && existingBase.layout.sections.length === w.layout.sections.length
          && existingBase.layout.sections.every((s, i) => {
            const t = w.layout.sections[i]!;
            return s.id === t.id && s.from === t.from && s.to === t.to && s.src?.role === t.src?.role;
          });
      }
      if (!canUpgrade(existingBase, w)) return false;
      await store.ensureFolder(at.dir);
      await store.create(at.official, payload);
      return true;
    }

    if (draftOcc) {
      if (existingDraft === null || !canUpgrade(existingDraft, w)) return false;
    }
    await store.ensureFolder(at.dir);
    await store.create(at.base, payload);
    return true;
  } catch (e) {
    console.warn("EvoWiki: could not keep the written copy of a wiki note", e);
    return false;
  }
}

const isInt = (x: unknown): x is number => typeof x === "number" && Number.isInteger(x) && x >= 0;
const isRange = (x: unknown): x is { from: number; to: number } =>
  typeof x === "object" && x !== null && isInt((x as { from?: unknown }).from) && isInt((x as { to?: unknown }).to)
  && (x as { from: number }).from <= (x as { to: number }).to;

function parseWrittenText(text: string, pageId: string, hash: string, forceDraft: boolean): Written | null {
  let raw: unknown;
  try {
    raw = JSON.parse(text);
  } catch {
    return null;
  }
  if (typeof raw !== "object" || raw === null) return null;
  const o = raw as Record<string, unknown>;
  if (o.v !== 1 || o.page_id !== pageId || o.hash !== hash || typeof o.body !== "string") return null;
  if (o.draft !== undefined && typeof o.draft !== "boolean") return null;
  if (o.account_id !== undefined && typeof o.account_id !== "string") return null;
  if (o.generation !== undefined && typeof o.generation !== "string") return null;
  if (wikiHash(pageId, o.body) !== hash) return null;
  const lines = normalizeBody(o.body).split("\n").length;
  const l = o.layout as { sections?: unknown } | null;
  if (typeof l !== "object" || l === null || !Array.isArray(l.sections)) return null;
  const sections: Written["layout"]["sections"] = [];
  let end = 0;
  for (const x of l.sections as unknown[]) {
    if (!isRange(x)) return null;
    const { id, label, artifactId, src } = x as { id?: unknown; label?: unknown; artifactId?: unknown; src?: WrittenSection["src"] };
    if (typeof id !== "string" || typeof label !== "string" || x.from < end || x.from > lines) return null;
    // `src` is absent in a copy from before sources were kept: hand-edit.ts fails closed on such a section.
    sections.push({ id, label, from: x.from, to: x.to, ...(typeof artifactId === "string" ? { artifactId } : {}), src: src as WrittenSection["src"] });
    end = x.to;
  }
  const draft = forceDraft || o.draft === true;
  return {
    pageId, hash, body: o.body,
    ...(draft ? { draft: true } : {}),
    ...(typeof o.account_id === "string" ? { accountId: o.account_id } : {}),
    ...(typeof o.generation === "string" ? { generation: o.generation } : {}),
    layout: { sections },
  };
}

async function readWrittenAt(store: Pick<WrittenStore, "readHidden">, path: string, pageId: string, hash: string, forceDraft: boolean): Promise<Written | null> {
  try {
    const text = await store.readHidden(path);
    if (text === null) return null;
    return parseWrittenText(text, pageId, hash, forceDraft);
  } catch {
    return null;
  }
}

/** The copy for this page and hash, checked (shape, page, hash, the body hashing to it, ordered ranges); else null. */
export async function loadWritten(store: Pick<WrittenStore, "readHidden">, pageId: string, hash: string, scope?: WrittenScope): Promise<Written | null> {
  const at = writtenPaths(pageId, hash);
  if (at === null) return null;
  for (const [path, forceDraft] of [[at.official, false], [at.base, false], [at.draft, true]] as const) {
    let text: string | null;
    try {
      text = await store.readHidden(path);
    } catch {
      return null;
    }
    if (text === null) continue;
    const parsed = parseWrittenText(text, pageId, hash, forceDraft);
    if (parsed === null) return null;
    return matchesScope(parsed, scope) ? parsed : null;
  }
  return null;
}

/**
 * What the user changed in the note's block, read against its written copy, or, when there is none or it predates the
 * sources / official baseline it needs, against the current page's render ONLY when that render has the exact written hash.
 */
export async function handEditFor(store: Pick<WrittenStore, "readHidden">, text: string, input: WikiNoteInput): Promise<HandEditPlan> {
  const p = parseWikiFile(text);
  if (p.kind !== "one" || p.version !== 2 || p.pageId !== input.pageId || !p.edited) return { kind: "none" };
  const scope: WrittenScope = {
    ...(input.accountId !== undefined ? { accountId: input.accountId } : {}),
    ...(input.generation !== undefined ? { generation: input.generation } : {}),
  };
  const kept = await loadWritten(store, input.pageId, p.hash, scope);
  const fb = writtenFallback(input, p.hash);
  const canRecover = fb !== null && isTrustedOfficial(fb) && (kept === null || canUpgrade(kept, fb));
  const w = kept !== null && isTrustedOfficial(kept) ? kept
    : canRecover ? fb
    : kept !== null && kept.layout.sections.every((x) => x.src !== undefined) ? kept
    : fb ?? kept;
  if (w === null) return { kind: "unsafe", why: "source", label: "" };
  const requireFingerprint = w.draft === true || input.sections.some((s) => Boolean(s.fingerprint));
  return planHandEdit(text, w, input.sources ?? [], { requireFingerprint });
}
