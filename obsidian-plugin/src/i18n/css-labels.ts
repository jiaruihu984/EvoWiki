import { onLanguageChange, tr } from "./index";

/** The words styles.css draws with `content: var(--ew-lbl-…)`; the stylesheet itself carries no natural-language text. */
const LABELS: Record<string, string> = {
  "--ew-lbl-drop": "css.drop",
  "--ew-lbl-known": "css.known",
  "--ew-lbl-del": "css.deleted",
  "--ew-lbl-ins": "css.inserted",
};
const quoted = (text: string): string => `"${text.replace(/["\\]/g, "\\$&").replace(/\n/g, " ")}"`;

/** Writes the labels onto a document's `<body>` (the main window's or a popout's); a language switch rewrites them. */
export function applyCssLabels(doc: Document): () => void {
  const paint = (): void => { for (const [name, key] of Object.entries(LABELS)) doc.body.style.setProperty(name, quoted(tr(key))); };
  paint();
  const off = onLanguageChange(paint);
  return () => { off(); for (const name of Object.keys(LABELS)) doc.body.style.removeProperty(name); };
}
