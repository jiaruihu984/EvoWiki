import { type App, TFile } from "obsidian";
import type { MemoryVault } from "./memory-sync";

/** Vault port for `<notes>/memory/MEMORY.md` and `topics/<slug>.md`: creates parent folders as needed; replaces only while unchanged. */
export function obsidianMemoryVault(app: App): MemoryVault {
  const file = (path: string): TFile | null => {
    const f = app.vault.getAbstractFileByPath(path);
    return f instanceof TFile ? f : null;
  };
  return {
    read: async (path) => {
      const f = file(path);
      return f === null ? null : app.vault.read(f);
    },
    create: async (path, text) => {
      const parts = path.split("/").slice(0, -1);
      let acc = "";
      for (const seg of parts) {
        acc = acc === "" ? seg : `${acc}/${seg}`;
        if (app.vault.getAbstractFileByPath(acc) === null) await app.vault.createFolder(acc);
      }
      await app.vault.create(path, text);
    },
    replace: async (path, expected, text) => {
      const f = file(path);
      if (f === null) return false;
      let ok = false;
      await app.vault.process(f, (data) => {
        ok = data === expected;
        return ok ? text : data;
      });
      return ok;
    },
  };
}
