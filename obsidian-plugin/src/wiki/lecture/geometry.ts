// Adapted from HarryLuoo/unfold skills/unfold/assets/lecture.js (MIT): visible target geometry.
export interface InkRect { x: number; y: number; w: number; h: number }

export function isFolded(element: HTMLElement): boolean {
  return !!element.closest(".callout.is-collapsed, details:not([open])");
}

const ATOM = ".math,mjx-container,img,svg,figure,iframe,.internal-embed,.evowiki-embed,.callout";

/** One target's visible boxes: glyph ranges for text; MathJax, figures and embeds as one indivisible box each. */
function glyphRects(target: HTMLElement): DOMRect[] {
  const rects: DOMRect[] = [];
  if (!target.isConnected || isFolded(target)) return rects;
  const walk = (node: Node): void => {
    if (node.instanceOf(HTMLElement) || node.instanceOf(SVGElement)) {
      const style = getComputedStyle(node);
      if (style.display === "none" || style.visibility === "hidden") return;
      // Display math is a full-width block: its formula (mjx-math) is the box.
      if (node.matches(ATOM)) { rects.push((node.querySelector("mjx-math") ?? node).getBoundingClientRect()); return; }
    }
    if (node.instanceOf(Text)) {
      if (!node.data.trim()) return;
      const range = node.ownerDocument.createRange();
      range.selectNodeContents(node);
      rects.push(...range.getClientRects());
      range.detach();
    } else for (const child of node.childNodes) walk(child);
  };
  walk(target);
  return rects.filter((r) => r.width > 0 && r.height > 0);
}

const union = (rs: InkRect[]): InkRect => {
  const x = Math.min(...rs.map((r) => r.x)), y = Math.min(...rs.map((r) => r.y));
  return { x, y, w: Math.max(...rs.map((r) => r.x + r.w)) - x, h: Math.max(...rs.map((r) => r.y + r.h)) - y };
};

/** Pieces whose vertical extents overlap sit on one line: one rect per line, left to right in reading order. */
function lines(rects: InkRect[]): InkRect[] {
  const out: InkRect[][] = [];
  for (const r of [...rects].sort((a, b) => a.y - b.y || a.x - b.x)) {
    const line = out.find((l) => { const u = union(l); return r.y < u.y + u.h && u.y < r.y + r.h && Math.min(r.y + r.h, u.y + u.h) - Math.max(r.y, u.y) >= Math.min(r.h, u.h) / 2; });
    if (line) line.push(r); else out.push([r]);
  }
  return out.map(union);
}

/**
 * The targets' ink geometry in the scrolling container's coordinates. `perLine` (underline, highlight): one rect per
 * visual line of each target. Otherwise (box, dot): one rect around each whole target.
 */
export function targetRects(targets: readonly HTMLElement[], container: HTMLElement, perLine = true): InkRect[] {
  const origin = container.getBoundingClientRect();
  const local = (r: DOMRect): InkRect => ({
    x: r.left - origin.left + container.scrollLeft - container.clientLeft,
    y: r.top - origin.top + container.scrollTop - container.clientTop,
    w: r.width, h: r.height,
  });
  // A target nested in another target is drawn as part of it.
  const outer = targets.filter((t) => !targets.some((o) => o !== t && o.contains(t)));
  return outer.flatMap((t) => {
    const rs = glyphRects(t).map(local);
    if (!rs.length) return [];
    return perLine ? lines(rs) : [union(rs)];
  });
}
