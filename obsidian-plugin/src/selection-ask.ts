/** The heading a selection sits under, for the editor menu's 问陪读助手 quote (main.ts does the Obsidian wiring). */

interface HeadingLike { heading: string; position: { start: { line: number } } }

/** The last heading at or above `line` (0-based); null when there is none or its text is blank (never ""). */
export function headingAt(headings: readonly HeadingLike[] | undefined, line: number): string | null {
  let under: HeadingLike | undefined;
  for (const h of headings ?? []) if (h.position.start.line <= line) under = h;
  return under !== undefined && under.heading.trim() !== "" ? under.heading : null;
}

/**
 * The words of `sel` (the document's selection) in a note's Reading view and the heading they sit under; null when it is not in `root`
 * (a click in the sidebar). Obsidian marks a rendered heading with its text in `data-heading`.
 */
export function readingSelection(root: HTMLElement, sel: Selection | null): { text: string; heading: string | null } | null {
  if (sel === null || sel.rangeCount === 0) return null;
  const range = sel.getRangeAt(0);
  if (!root.contains(range.startContainer) || !root.contains(range.endContainer)) return null;
  let heading: string | null = null;
  for (const h of Array.from(root.querySelectorAll<HTMLElement>("[data-heading]"))) {
    if (range.comparePoint(h, 0) > 0) break;
    heading = h.dataset.heading ?? null;
  }
  return { text: sel.toString(), heading: heading !== null && heading.trim() !== "" ? heading : null };
}
