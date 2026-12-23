import { describe, expect, it } from "vitest";
import { safeLocalStorage } from "./safe-storage";

describe("safeLocalStorage", () => {
  it("uses the window's storage when it works", () => {
    const store = new Map<string, string>();
    const working = {
      localStorage: {
        getItem: (k: string) => store.get(k) ?? null,
        setItem: (k: string, v: string) => { store.set(k, v); },
        removeItem: (k: string) => { store.delete(k); },
      } as unknown as Storage,
    };
    const s = safeLocalStorage(working);
    s.setItem("k", "v");
    expect(working.localStorage.getItem("k")).toBe("v");
    s.removeItem("k");
    expect(s.getItem("k")).toBeNull();
  });
  it("keeps values in memory when reaching or writing storage throws", () => {
    const broken = { get localStorage(): Storage { throw new Error("SecurityError"); } };
    const s = safeLocalStorage(broken);
    s.setItem("k", "v");
    expect(s.getItem("k")).toBe("v");
    s.removeItem("k");
    expect(s.getItem("k")).toBeNull();
    const full = { localStorage: { getItem: () => null, setItem: () => { throw new Error("QuotaExceeded"); }, removeItem: () => undefined } as unknown as Storage };
    const t = safeLocalStorage(full);
    expect(() => t.setItem("a", "b")).not.toThrow();
  });
});
