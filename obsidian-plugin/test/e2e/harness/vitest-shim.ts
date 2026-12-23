/**
 * The e2e bundle aliases `vitest` to this file: test/obsidian-mock.ts (reused as the browser's `obsidian` module) only
 * needs `vi.fn`, here a plain pass-through with no recording.
 */
type Fn = (...args: never[]) => unknown;
export const vi = {
  fn<T extends Fn>(impl?: T): T { return impl ?? ((() => undefined) as unknown as T); },
};
