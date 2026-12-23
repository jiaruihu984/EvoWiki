/**
 * 个性化 · 我的记忆 (MEMORY.md, topics/*.md, AutoDream, legacy profile migration) and local view state.
 */
import { createHash } from "node:crypto";
import { WIKI_COPY } from "../copy";
import { errorText } from "../format";
import { editPinned, type PinnedEdit } from "../memory-doc";
import { MemoryLimitExceededError, type MemoryMigrationPreviewOut } from "../memory-files";
import { MEMORY_COPY as M } from "../personal-copy";
import type { PersonalUi } from "../state";
import type { WikiCore } from "./core";

const sourceId = (markdown: string): string =>
  "local-md-" + createHash("sha256").update(markdown, "utf8").digest("hex").slice(0, 48);

export class Personal {
  private memorySeq = 0;

  constructor(private readonly core: WikiCore) {}

  /** 活动记录 / 更早 / 资料 / 我的记忆: local only, no read. */
  view(patch: Partial<PersonalUi>): void {
    if (this.core.disposed) return;
    const next = { ...this.core.state.personal, ...patch };
    this.core.set({ personal: next });
  }

  /** Loads `MEMORY.md`, `topics/*.md`, AutoDream state, and migration preview including any unimported Vault profile. */
  async loadMemory(keepLoaded = true): Promise<void> {
    if (this.core.disposed) return;
    const mem = this.core.deps.memory;
    if (!mem && !this.core.deps.syncMemoryFiles) return;
    if (!this.core.deps.configured()) {
      const error = { kind: "error" as const, message: WIKI_COPY.needsSettings };
      this.core.set({ memory: error, memoryMigration: { kind: "ready", value: null } });
      return;
    }
    const seq = ++this.memorySeq;
    const live = (): boolean => !this.core.disposed && seq === this.memorySeq;
    if (!keepLoaded || this.core.state.memory.kind !== "ready") {
      this.core.set({ memory: { kind: "loading" } });
    }
    try {
      const out = await this.core.call(() =>
        this.core.deps.syncMemoryFiles ? this.core.deps.syncMemoryFiles() : mem!.listFiles({ includeContent: true }),
      );
      if (!live()) return;
      this.core.set({ memory: { kind: "ready", value: out } });
      if (!mem || (out.migrated && !this.core.deps.readLegacyProfile)) {
        this.core.set({ memoryMigration: { kind: "ready", value: null } });
        return;
      }
      await this.loadMigrationPreview(out.migrated, live);
    } catch (e) {
      if (!live()) return;
      if (!keepLoaded || this.core.state.memory.kind !== "ready") {
        this.core.set({ memory: { kind: "error", message: errorText(e) } });
      }
    }
  }

  private async loadMigrationPreview(migrated: boolean, live: () => boolean): Promise<void> {
    const mem = this.core.deps.memory;
    if (!mem) return;
    try {
      const localLegacy = await this.core.deps.readLegacyProfile?.();
      if (!live()) return;
      if (migrated && !localLegacy) {
        this.core.set({ memoryMigration: { kind: "ready", value: null } });
        return;
      }
      const id = localLegacy ? sourceId(localLegacy) : undefined;
      const preview = await this.core.call(() => mem.getMigration(id));
      if (!live()) return;
      const effective: MemoryMigrationPreviewOut | null = localLegacy && id
        ? preview.migration_status === "completed" ? null
          : { ...preview, vault_id: id, has_legacy_data: true, localPreview: localLegacy }
        : preview;
      this.core.set({ memoryMigration: { kind: "ready", value: effective } });
    } catch {
      if (live()) this.core.set({ memoryMigration: { kind: "ready", value: null } });
    }
  }

  /** Retry loading memory files and migration preview. */
  reloadMemory(): Promise<void> {
    return this.loadMemory(false);
  }

  /** Opens `MEMORY.md` or `topics/<slug>.md` in Obsidian. */
  async openMemoryFile(slug: string): Promise<void> {
    if (this.core.disposed) return;
    const open = this.core.deps.openMemoryFile;
    if (!open) return;
    try {
      await open(slug);
    } catch (e) {
      if (!this.core.disposed) this.core.deps.notice?.(errorText(e));
    }
  }

  /** Text typed into 管理记忆: kept without a redraw, so a refresh of the sidebar does not lose it. */
  draft(key: string, text: string): void {
    const p = this.core.state.personal;
    this.core.state = { ...this.core.state, personal: { ...p, drafts: { ...p.drafts, [key]: text } } };
  }

  /** Adds, changes or deletes one entry of MEMORY.md; a deleted one can be put back from the notice. */
  async edit(edit: PinnedEdit): Promise<boolean> {
    const { core } = this;
    const save = core.deps.editMemory;
    if (core.disposed || !save) return false;
    if ("text" in edit && edit.text.trim() === "") { core.deps.notice?.(M.empty); return false; }
    const blocked = core.blocked();
    if (blocked) { core.deps.notice?.(blocked); return false; }
    if (core.state.busy !== null) return false;
    core.set({ busy: { what: "memory", abortable: false } });
    let gone = false;
    try {
      const file = await core.call(() => save((content) => {
        const next = editPinned(content, edit);
        gone = next === null;
        return next;
      }));
      if (core.disposed) return false;
      const p = core.state.personal, mem = core.state.memory;
      const drafts = { ...p.drafts };
      if (file) delete drafts[edit.kind === "add" ? "new" : edit.entry.raw];
      core.set({
        busy: null,
        ...(file ? { personal: { ...p, edit: null, drafts } } : {}),
        ...(file && mem.kind === "ready" ? { memory: { kind: "ready" as const, value: { ...mem.value,
          files: [file, ...mem.value.files.filter((f) => f.slug !== file.slug)] } } } : {}),
      });
      if (!file) {
        if (gone) { core.deps.notice?.(M.gone); await this.loadMemory(true); }
        return false;
      }
      if (edit.kind === "delete" && core.deps.noticeActions)
        core.deps.noticeActions(M.deleted, [{ label: M.undo, run: () => { void this.edit({ kind: "restore", entry: edit.entry }); } }]);
      else core.deps.notice?.(edit.kind === "delete" ? M.deleted : M.savedEntry);
      return true;
    } catch (e) {
      if (core.disposed) return false;
      core.set({ busy: null });
      core.deps.notice?.(e instanceof MemoryLimitExceededError ? M.full : errorText(e));
      return false;
    }
  }

  /** Executes one-click lossless legacy profile migration (MemoryApi.executeMigration). */
  async migrateMemory(): Promise<boolean> {
    if (this.core.disposed || this.core.deps.demo || this.core.state.migratingMemory) return false;
    const mem = this.core.deps.memory;
    if (!mem) return false;
    const blocked = this.core.blocked();
    if (blocked) { this.core.deps.notice?.(blocked); return false; }
    if (this.core.state.busy !== null) return false;
    this.core.set({ migratingMemory: true });
    try {
      const preview = this.core.state.memoryMigration.kind === "ready" ? this.core.state.memoryMigration.value : null;
      const seq = this.memorySeq;
      const legacyMarkdown = await this.core.deps.readLegacyProfile?.();
      if (this.core.disposed) return false;
      if (!preview || seq !== this.memorySeq || (legacyMarkdown ?? undefined) !== preview.localPreview) {
        this.core.set({ migratingMemory: false });
        this.core.deps.notice?.(M.migrationConflict);
        await this.loadMemory(true);
        return false;
      }
      const res = await this.core.call(() => mem.executeMigration({
        ...(legacyMarkdown ? { legacy_markdown: legacyMarkdown, vault_id: preview.vault_id } : {}),
        expected_baseline_sha: preview.target_baseline_sha,
        mode: "migrate",
      }));
      if (this.core.disposed) return false;
      this.core.set({ migratingMemory: false });
      if (res.status === "conflict") {
        this.core.deps.notice?.(M.migrationConflict);
        await this.loadMemory(true);
        return false;
      }
      this.core.deps.notice?.(M.migrationDone);
      await this.loadMemory(true);
      return true;
    } catch (e) {
      if (this.core.disposed) return false;
      this.core.set({ migratingMemory: false });
      this.core.deps.notice?.(errorText(e));
      return false;
    }
  }
}
