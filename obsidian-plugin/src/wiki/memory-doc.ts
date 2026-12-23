/**
 * Canonical Markdown memory helpers (`MEMORY.md` / `topics/<slug>.md`) matching `evowiki.memory.markdown`.
 * Used by initial setup (step 3) to read/write onboarding fields strictly inside the `user_pinned` region
 * without disturbing `auto_dreamed` or other user-pinned sections, and by 个性化's list to add, change and delete one entry.
 */
export const PINNED_START = "<!-- user_pinned:start -->";
export const PINNED_END = "<!-- user_pinned:end -->";
export const AUTO_START = "<!-- auto_dreamed:start -->";
export const AUTO_END = "<!-- auto_dreamed:end -->";

const SETUP_FIELD_HEADINGS = {
  who: ["我是谁", "About me"],
  want: ["想学什么", "What I want to learn"],
  how: ["怎么学比较好", "How I learn best"],
} as const;

type SetupField = keyof typeof SETUP_FIELD_HEADINGS;
export type MemorySetupFields = Record<SetupField, string>;

const cleanBullet = (line: string): string => line.replace(/^\s*[-*+]\s+/, "").trim();

export function renderCanonicalMemoryDoc(title: string, userPinned = "", autoDreamed = ""): string {
  const pinBody = userPinned.replace(/\r\n/g, "\n").replace(/^\n+|\n+$/g, "");
  const autoBody = autoDreamed.replace(/\r\n/g, "\n").replace(/^\n+|\n+$/g, "");
  const parts: string[] = [`# ${title.trim() || "MEMORY"}`, "", PINNED_START];
  if (pinBody !== "") parts.push(pinBody);
  parts.push(PINNED_END, "", AUTO_START);
  if (autoBody !== "") parts.push(autoBody);
  parts.push(AUTO_END);
  return parts.join("\n") + "\n";
}

function extractRegion(text: string, startTok: string, endTok: string): { start: number; end: number; inner: string } | null {
  const s = text.indexOf(startTok);
  if (s === -1) return null;
  const bodyStart = s + startTok.length;
  const e = text.indexOf(endTok, bodyStart);
  if (e === -1) return null;
  return { start: bodyStart, end: e, inner: text.slice(bodyStart, e) };
}

function splitSections(body: string): { heading: string; lines: string[] }[] {
  const sections: { heading: string; lines: string[] }[] = [{ heading: "", lines: [] }];
  for (const line of body.replace(/\r\n/g, "\n").split("\n")) {
    const m = /^##\s+(.+?)\s*#*\s*$/.exec(line);
    if (m?.[1]) sections.push({ heading: m[1], lines: [] });
    else sections[sections.length - 1]!.lines.push(line);
  }
  return sections;
}

export function readMemorySetupFields(markdown: string): MemorySetupFields {
  const norm = markdown.replace(/\r\n/g, "\n");
  const pinned = extractRegion(norm, PINNED_START, PINNED_END);
  const scope = pinned ? pinned.inner : norm;
  const result: MemorySetupFields = { who: "", want: "", how: "" };
  for (const section of splitSections(scope)) {
    for (const key of Object.keys(SETUP_FIELD_HEADINGS) as SetupField[]) {
      if ((SETUP_FIELD_HEADINGS[key] as readonly string[]).includes(section.heading)) {
        result[key] = section.lines
          .filter((line) => !/^\s*<!--/.test(line))
          .map(cleanBullet)
          .filter(Boolean)
          .join("\n");
      }
    }
  }
  return result;
}

export function writeMemorySetupFields(existingMarkdown: string | null, fields: MemorySetupFields, language: "zh" | "en"): string {
  const norm = (existingMarkdown ?? "").replace(/\r\n/g, "\n");
  const pinned = extractRegion(norm, PINNED_START, PINNED_END);
  const baseBody = pinned ? pinned.inner.replace(/^\n+|\n+$/g, "") : "";
  const sections = splitSections(baseBody);
  const previous = readMemorySetupFields(norm);

  for (const key of Object.keys(SETUP_FIELD_HEADINGS) as SetupField[]) {
    if (fields[key] === previous[key]) continue;
    let section = sections.find((part) => (SETUP_FIELD_HEADINGS[key] as readonly string[]).includes(part.heading));
    const nextLines = fields[key].split("\n").map(cleanBullet).filter(Boolean).map((line) => `- ${line}`);
    if (!section) {
      if (nextLines.length === 0) continue;
      section = { heading: SETUP_FIELD_HEADINGS[key][language === "zh" ? 0 : 1], lines: nextLines };
      sections.push(section);
    } else {
      section.lines = nextLines;
    }
  }

  const renderedPinned = sections
    .map((sec) => {
      const nonEmptyLines = sec.lines.filter((l) => l.trim() !== "");
      if (sec.heading === "") return nonEmptyLines.join("\n").trim();
      if (nonEmptyLines.length === 0) return "";
      return `## ${sec.heading}\n${nonEmptyLines.join("\n")}`;
    })
    .filter(Boolean)
    .join("\n\n");

  if (pinned) {
    const replacement = renderedPinned !== "" ? `\n${renderedPinned}\n` : "\n";
    return norm.slice(0, pinned.start) + replacement + norm.slice(pinned.end);
  }
  const auto = extractRegion(norm, AUTO_START, AUTO_END);
  const autoBody = auto ? auto.inner : "";
  const headingMatch = /^#\s+(.+)$/m.exec(norm);
  const title = headingMatch?.[1]?.trim() || (language === "zh" ? "全局记忆" : "Memory");
  return renderCanonicalMemoryDoc(title, renderedPinned, autoBody);
}

const SID_TAG = /\s*<!--\s*sid:[^>]*-->/g;
const BULLET = /^\s*(?:[-*+]|\d+[.)])\s+/;

/** One remembered entry of the `user_pinned` region: `raw` = its lines as written, `at` = its first line in the region. */
export interface PinnedEntry { at: number; raw: string; text: string }
export type PinnedEdit =
  | { kind: "add"; text: string }
  | { kind: "change"; entry: PinnedEntry; text: string }
  | { kind: "delete"; entry: PinnedEntry }
  | { kind: "restore"; entry: PinnedEntry };

export function pinnedEntries(markdown: string): PinnedEntry[] {
  const region = extractRegion(markdown.replace(/\r\n/g, "\n"), PINNED_START, PINNED_END);
  const out: PinnedEntry[] = [];
  let open: PinnedEntry | null = null;
  (region?.inner ?? "").split("\n").forEach((line, at) => {
    if (line.trim() === "" || /^\s*(#{1,6}\s|<!--)/.test(line)) { open = null; return; }
    if (open !== null && !BULLET.test(line) && /^\s/.test(line)) open.raw += `\n${line}`;
    else out.push(open = { at, raw: line, text: "" });
  });
  for (const e of out) e.text = e.raw.replace(SID_TAG, "").split("\n").map((l) => l.replace(BULLET, "").trim()).join(" ").trim();
  return out;
}

/** The document with one entry edited, everything else as written; null = the entry is no longer there. */
export function editPinned(markdown: string, edit: PinnedEdit): string | null {
  const norm = markdown.replace(/\r\n/g, "\n");
  const region = extractRegion(norm, PINNED_START, PINNED_END);
  // One line, and never a region marker of its own.
  const clean = (text: string): string => text.replace(/<!--|-->/g, "").replace(/\s+/g, " ").trim();
  if (region === null) {
    if (edit.kind !== "add") return null;
    const title = /^#\s.*(?:\n|$)/.exec(norm)?.[0] ?? "";
    return `${title}${title.endsWith("\n") || title === "" ? "" : "\n"}\n${PINNED_START}\n- ${clean(edit.text)}\n${PINNED_END}\n${norm.slice(title.length)}`;
  }
  const lines = region.inner.split("\n");
  if (edit.kind === "add" || edit.kind === "restore") {
    const end = lines.length - (lines[lines.length - 1] === "" ? 1 : 0);
    const added = edit.kind === "add" ? `- ${clean(edit.text)}` : edit.entry.raw;
    lines.splice(edit.kind === "add" ? Math.max(1, end) : Math.min(Math.max(1, end), edit.entry.at), 0, added);
    if (lines[lines.length - 1] !== "") lines.push("");
  } else {
    const { at, raw } = edit.entry;
    const same = pinnedEntries(norm).filter((e) => e.raw === raw).sort((a, b) => Math.abs(a.at - at) - Math.abs(b.at - at))[0];
    if (!same) return null;
    const lead = BULLET.exec(raw)?.[0] ?? "";
    const next = edit.kind === "change" ? [lead + clean(edit.text) + (raw.match(SID_TAG) ?? []).join("")] : [];
    lines.splice(same.at, raw.split("\n").length, ...next);
  }
  return norm.slice(0, region.start) + lines.join("\n") + norm.slice(region.end);
}
