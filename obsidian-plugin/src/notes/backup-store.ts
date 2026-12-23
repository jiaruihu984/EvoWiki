import { promises } from "node:fs";
import type { App, FileSystemAdapter } from "obsidian";
import { ObsidianNoteVault } from "./note-service";

const BACKUP_ROOT = ".evowiki/backups";
/** A backup folder under the backup root: `<stamp>-<rand>`, nothing else. */
const BACKUP_DIR = /^\.evowiki\/backups\/\d{8}T\d{9}Z-[a-z0-9]+$/;

/**
 * What page-note backups use of the vault. Writing goes through the registered note-writing path (ObsidianNoteVault:
 * occupied, ensureFolder, create). Removing is bounded: one file, and one folder only while empty (never recursive).
 */
export interface BackupStore {
  occupied(path: string): Promise<boolean>;
  ensureFolder(path: string): Promise<void>;
  create(path: string, text: string): Promise<void>;
  list(path: string): Promise<{ files: string[]; folders: string[] }>;
  removeFile(path: string): Promise<void>;
  removeEmptyDir(path: string): Promise<void>;
}

/** Only direct files in our timestamp folders; removal of folders is always non-recursive. */
export async function pruneBackups(s: BackupStore, belongs: (file: string) => Promise<boolean>, keep = 20): Promise<void> {
  try {
    const mine: string[] = [];
    for (const dir of (await s.list(BACKUP_ROOT)).folders) {
      if (!BACKUP_DIR.test(dir)) continue;
      for (const file of (await s.list(dir)).files) {
        if (!file.startsWith(`${dir}/`) || file.slice(dir.length + 1).includes("/")) continue;
        if (await belongs(file)) mine.push(file);
      }
    }
    mine.sort();
    for (const file of mine.slice(0, Math.max(0, mine.length - keep))) {
      await s.removeFile(file);
      const dir = file.slice(0, file.lastIndexOf("/"));
      const left = await s.list(dir);
      if (left.files.length === 0 && left.folders.length === 0) await s.removeEmptyDir(dir);
    }
  } catch (e) {
    console.warn("EvoWiki: could not remove old backups", e);
  }
}

/**
 * The vault side of page-note backups. Writing is ObsidianNoteVault's, the registered path a page note's backup takes.
 * The only removal in the plugin besides Obsidian's trash is here: one file, and a folder only while it is empty (never recursive).
 */
export function obsidianBackupStore(app: App): BackupStore {
  const notes = new ObsidianNoteVault(app.vault);
  const a = app.vault.adapter;
  return {
    occupied: (p) => notes.occupied(p),
    ensureFolder: (p) => notes.ensureFolder(p),
    create: (p, t) => notes.create(p, t),
    list: (p) => a.list(p),
    removeFile: (p) => a.remove(p),
    // node's rmdir, which refuses a folder with anything in it: Obsidian's own rmdir with false is fs.rm without
    // recursive and fails with EISDIR on every real folder, so emptied backup folders piled up (walk)
    removeEmptyDir: (p) => promises.rmdir((a as FileSystemAdapter).getFullPath(p)),
  };
}
