import type { PageOut, SectionOut } from "./schema";

/** Until commit the server grades only the previous outline's checks. */
export function streamSections(page: PageOut, sections: SectionOut[], first: boolean): SectionOut[] {
  if (first) return sections;
  const prose = sections.filter((s) => s.role !== "check");
  const ids = new Set(prose.map((s) => s.id));
  return [...prose, ...page.sections.filter((s) => s.role === "check" && !ids.has(s.id))];
}
