/** The mounted interactive blocks (evoui-block.ts, image-block.ts): told about a theme change (css-change) and about each asset written. */

/** One mounted block as the hub sees it. */
interface EmbedEntry {
  /** The host theme may have changed: redraw only if the values handed to the block differ. */
  themeChanged(): void;
  /** An asset file was written: redraw only if this block waits for that asset (a running interactive is left alone). */
  assetWritten(assetId: string): void;
}

export class EmbedHub {
  private readonly entries = new Set<EmbedEntry>();
  add(e: EmbedEntry): () => void { this.entries.add(e); return () => { this.entries.delete(e); }; }
  themeChanged(): void { for (const e of [...this.entries]) e.themeChanged(); }
  assetWritten(assetId: string): void { for (const e of [...this.entries]) e.assetWritten(assetId); }
}
