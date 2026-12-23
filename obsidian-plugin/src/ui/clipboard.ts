/**
 * Copies `text` to the clipboard: `navigator.clipboard` where it exists (a secure, focused context), else the old
 * `execCommand("copy")` through a hidden textarea. Resolves false when neither works (the caller says so).
 */
export async function copyText(text: string, doc: Document = activeDocument): Promise<boolean> {
  const modern = (doc.defaultView ?? window).navigator?.clipboard;
  if (modern !== undefined && typeof modern.writeText === "function") {
    try { await modern.writeText(text); return true; } catch { /* fall back below */ }
  }
  const box = doc.createElement("textarea");
  box.value = text;
  box.setAttribute("readonly", "");
  box.classList.add("ew-u-clip");
  doc.body.append(box);
  try {
    box.select();
    // the deprecated command is the only copy that works where navigator.clipboard is absent
    const legacy = doc as unknown as { execCommand?: (command: string) => boolean };
    return typeof legacy.execCommand === "function" && legacy.execCommand("copy");
  } catch { return false; }
  finally { box.remove(); }
}
