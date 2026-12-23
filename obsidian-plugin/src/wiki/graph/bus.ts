/**
 * The wiki change feed and local graph / path edits invalidate the graph in 今天 and 学点新的.
 * One signal for the whole plugin; subscribers must not announce what they read themselves.
 */
const subs = new Set<(from?: unknown) => void>();

export const graphBus = {
  subscribe(fn: (from?: unknown) => void): () => void { subs.add(fn); return () => { subs.delete(fn); }; },
  /** `from`: the store that read the change itself, so it does not read it again. */
  emit(from?: unknown): void { for (const fn of [...subs]) fn(from); },
};
