import type { LevelOut } from "./generated/assistant";

/** Keep a supported choice. ModelSpec.default_reasoning prefers low, then the first catalog level. */
export function modelReasoning(levels: readonly LevelOut[], preferred: string | null | undefined): string {
  return (levels.find((l) => l.reasoning === preferred) ?? levels.find((l) => l.reasoning === "low") ?? levels[0]!).reasoning;
}
