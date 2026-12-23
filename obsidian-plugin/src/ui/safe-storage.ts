/** The parts of Web Storage the plugin uses. */
type KeyValueStorage = Pick<Storage, "getItem" | "setItem" | "removeItem">;

/**
 * window.localStorage that never throws. Reaching it can fail (a sandboxed or popout window, a full quota, Node >= 25's
 * own localStorage global without --localstorage-file under the tests); then this run keeps the values in memory
 * instead, so a remembered goal or a block's progress is lost on restart rather than breaking the view.
 */
export function safeLocalStorage(win: { localStorage?: Storage } | null | undefined = typeof window === "undefined" ? undefined : window): KeyValueStorage {
  const memory = new Map<string, string>();
  const real = (): Storage | null => { try { return win?.localStorage ?? null; } catch { return null; } };
  return {
    getItem(key) {
      try { const s = real(); if (s) return s.getItem(key); } catch { /* fall through to memory */ }
      return memory.get(key) ?? null;
    },
    setItem(key, value) {
      try { const s = real(); if (s) { s.setItem(key, value); return; } } catch { /* fall through to memory */ }
      memory.set(key, value);
    },
    removeItem(key) {
      memory.delete(key);
      try { real()?.removeItem(key); } catch { /* memory already cleared */ }
    },
  };
}
