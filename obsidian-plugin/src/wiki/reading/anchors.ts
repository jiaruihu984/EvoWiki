/** Exact rendered-text anchors. Markdown is rendered by Obsidian, including MathJax, before matching. */
export interface ReadingKey { id: string; quote: string; occurrence: number }
export interface RenderedKey { id: string; rendered: HTMLElement; occurrence: number; expectedMatches?: number }

type Unit = { node: Text; from: number; to: number; char: string } | { atom: Element; char: string };
const ATOM = ".math, mjx-container, img";
const IGNORE = ".evowiki-heading-host, .ew, button, script, style, .evowiki-points-controls, .evowiki-lecture-controls, .evowiki-lecture-ink, .evowiki-lecture-narration";
const BLOCK = /^(P|DIV|LI|BLOCKQUOTE|H[1-6]|PRE)$/;

/** MathJax allocates fresh SVG ids on every render; those ids do not describe the formula. */
function atomKey(e: Element): string {
  const tex = e.getAttribute("data-latex") ?? e.getAttribute("data-math")
    ?? e.querySelector("annotation[encoding='application/x-tex']")?.textContent;
  if (tex !== null && tex !== undefined) return `tex:${tex}`;
  // Preserve the glyph suffix: global SVG-cache formulas may differ only in that suffix.
  return e.outerHTML.replace(/MJX-\d+-/g, "MJX-");
}

function units(root: HTMLElement, atoms: Map<string, string>): { text: string; items: Unit[] } {
  const out: Unit[] = [];
  const walk = (n: Node): void => {
    if (n.nodeType === Node.TEXT_NODE) {
      const t = n as Text;
      for (let i = 0; i < t.data.length; i++) out.push({ node: t, from: i, to: i + 1, char: t.data[i]! });
    } else if (n.instanceOf(Element)) {
      if (n.matches(IGNORE)) return;
      if (n.matches(ATOM)) {
        const k = atomKey(n);
        let ch = atoms.get(k);
        if (ch === undefined) { ch = String.fromCodePoint(0xf0000 + atoms.size); atoms.set(k, ch); }
        // UTF-16 indices intentionally match String.indexOf, including emoji and atom symbols.
        for (const c of ch.split("")) out.push({ atom: n, char: c });
        return;
      }
      for (const c of [...n.childNodes]) walk(c);
      if (BLOCK.test(n.tagName)) out.push({ node: root.ownerDocument.createTextNode(" "), from: 0, to: 1, char: " " });
    }
  };
  for (const c of [...root.childNodes]) walk(c);
  const normalized: Unit[] = [];
  for (const u of out) {
    if (/\s/u.test(u.char)) {
      if (normalized.length && normalized[normalized.length - 1]!.char !== " ") normalized.push({ ...u, char: " " });
    } else normalized.push(u);
  }
  while (normalized[normalized.length - 1]?.char === " ") normalized.pop();
  return { text: normalized.map((u) => u.char).join(""), items: normalized };
}

export function matchPositions(body: string, quote: string): number[] {
  if (!quote) return [];
  const out: number[] = [];
  for (let at = body.indexOf(quote); at >= 0; at = body.indexOf(quote, at + 1)) out.push(at);
  return out;
}

function wrap(items: Unit[], id: string): void {
  const texts = new Map<Text, { from: number; to: number }>();
  const atoms = new Set<Element>();
  for (const u of items) {
    if ("atom" in u) atoms.add(u.atom);
    else if (u.node.parentNode) {
      const prev = texts.get(u.node);
      texts.set(u.node, { from: Math.min(prev?.from ?? u.from, u.from), to: Math.max(prev?.to ?? u.to, u.to) });
    }
  }
  const span = (doc: Document): HTMLSpanElement => {
    const s = doc.createElement("span");
    s.className = "evowiki-key";
    s.dataset.keyId = id;
    return s;
  };
  for (const [node, r] of texts) {
    if (r.to < node.length) node.splitText(r.to);
    const selected = r.from ? node.splitText(r.from) : node;
    const s = span(node.ownerDocument);
    selected.replaceWith(s);
    s.append(selected);
  }
  for (const atom of atoms) {
    const s = span(atom.ownerDocument);
    atom.replaceWith(s);
    s.append(atom);
  }
}

/** Wrap text runs separately: links/emphasis/math keep their original DOM and event handlers. */
export function anchorKeys(root: HTMLElement, keys: readonly RenderedKey[]): string[] {
  const anchored: string[] = [];
  for (const key of keys) {
    const selected = selectUnits(root, key);
    if (!selected) continue;
    if (selected.some((u) => ("node" in u ? u.node.parentElement : u.atom.parentElement)?.closest(".evowiki-key"))) {
      console.warn("EvoWiki: overlapping key sentence skipped", key.id);
      continue;
    }
    wrap(selected, key.id);
    anchored.push(key.id);
  }
  return anchored;
}

function selectUnits(root: HTMLElement, key: RenderedKey): Unit[] | null {
  const atoms = new Map<string, string>();
  const body = units(root, atoms), quote = units(key.rendered, atoms).text;
  const matches = matchPositions(body.text, quote), at = matches[key.occurrence];
  if (at === undefined || (key.expectedMatches !== undefined && matches.length !== key.expectedMatches)) {
    console.warn("EvoWiki: reading target could not be mapped exactly", key.id); return null;
  }
  return body.items.slice(at, at + quote.length);
}

/** Block anchors use the exact same match but keep the rendered block intact. */
export function resolveRenderedTargets(root: HTMLElement, targets: readonly RenderedKey[]): Map<string, Element[]> {
  const resolved = new Map<string, Element[]>();
  for (const target of targets) {
    const selected = selectUnits(root, target);
    if (!selected) continue;
    resolved.set(target.id, [...new Set(selected.flatMap((u) => "atom" in u ? [u.atom] : u.node.parentElement ? [u.node.parentElement] : []))]);
  }
  return resolved;
}

export function clearAnchors(root: HTMLElement): void {
  for (const s of root.querySelectorAll("span.evowiki-key")) s.replaceWith(...s.childNodes);
  root.normalize();
}
