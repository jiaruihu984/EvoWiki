import { describe, expect, it } from "vitest";
import { pruneBackups, type BackupStore } from "./backup-store";

function memStore(initial: string[]) {
  const files = new Set(initial);
  const dirs = new Set(initial.map((p) => p.slice(0, p.lastIndexOf("/"))));
  const removedFiles: string[] = [];
  const removedDirs: string[] = [];
  const store: BackupStore = {
    occupied: (p) => Promise.resolve(files.has(p)),
    ensureFolder: (p) => { dirs.add(p); return Promise.resolve(); },
    create: (p) => { files.add(p); dirs.add(p.slice(0, p.lastIndexOf("/"))); return Promise.resolve(); },
    list: (p) => Promise.resolve({
      files: [...files].filter((f) => f.startsWith(`${p}/`) && !f.slice(p.length + 1).includes("/")),
      folders: [...dirs].filter((d) => d.startsWith(`${p}/`) && !d.slice(p.length + 1).includes("/")),
    }),
    removeFile: (p) => { removedFiles.push(p); files.delete(p); return Promise.resolve(); },
    removeEmptyDir: (p) => { removedDirs.push(p); dirs.delete(p); return Promise.resolve(); },
  };
  return { store, files, dirs, removedFiles, removedDirs };
}

describe("pruneBackups", () => {
  it("keeps the newest N matching backups, ignores foreign folders, and removes emptied timestamp folders only", async () => {
    const m = memStore([
      ".evowiki/backups/20260101T000000001Z-aaa/page.md",
      ".evowiki/backups/20260102T000000001Z-bbb/page.md",
      ".evowiki/backups/20260102T000000001Z-bbb/other.md",
      ".evowiki/backups/20260103T000000001Z-ccc/page.md",
      ".evowiki/backups/custom-dir/page.md",
    ]);
    await pruneBackups(m.store, (f) => Promise.resolve(f.endsWith("/page.md")), 1);
    expect(m.removedFiles).toEqual([
      ".evowiki/backups/20260101T000000001Z-aaa/page.md",
      ".evowiki/backups/20260102T000000001Z-bbb/page.md",
    ]);
    expect(m.removedDirs).toEqual([".evowiki/backups/20260101T000000001Z-aaa"]);
    expect(m.files.has(".evowiki/backups/20260102T000000001Z-bbb/other.md")).toBe(true);
    expect(m.files.has(".evowiki/backups/20260103T000000001Z-ccc/page.md")).toBe(true);
    expect(m.files.has(".evowiki/backups/custom-dir/page.md")).toBe(true);
  });
});
