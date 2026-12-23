/** Constants and DOM helpers shared by the plugin class (main.ts) and its parts under bootstrap/. */
import { getLanguage } from "obsidian";
import type { ModelsOut } from "../generated/assistant";

/** Hand edit: how long after leaving an EvoWiki note it is checked for an edit (lets Obsidian's save land first). */
export const LEAVE_DELAY_MS = 2000;
/** How often the Bot is pulled while Obsidian stays open. */
export const BOT_POLL_MS = 5 * 60_000;
/** The window-focus Bot refresh runs at most this often (focus fires on every alt-tab). */
export const BOT_FOCUS_MIN_MS = 30_000;

/** Obsidian's UI language (getLanguage, Obsidian 1.8+; the manifest's minAppVersion is later). */
export function obsidianLocale(): string {
  return getLanguage();
}

/** A soft background pulse on a block (the same look as a section's jump highlight), gone in about 1.6 s. */
export function flashBlock(box: HTMLElement): void {
  box.classList.remove("evowiki-block-flash");
  void box.offsetWidth;
  box.classList.add("evowiki-block-flash");
  window.setTimeout(() => box.classList.remove("evowiki-block-flash"), 1800);
}

/** Runs `fn` on the first `selector` match under `root`, now or once a later render adds it (a section that loads first); gives up after 10 s. */
export function whenPresent(root: HTMLElement, selector: string, fn: (e: HTMLElement) => void, timeoutMs = 10_000): void {
  const now = root.querySelector<HTMLElement>(selector);
  if (now !== null) { fn(now); return; }
  const obs = new MutationObserver(() => {
    const e = root.querySelector<HTMLElement>(selector);
    if (e !== null) { obs.disconnect(); fn(e); }
  });
  obs.observe(root, { childList: true, subtree: true });
  window.setTimeout(() => obs.disconnect(), timeoutMs);
}

/** subscribers notified whenever provider keys change or models are probed/refreshed. */
const modelRefreshListeners = new Set<(out: ModelsOut) => void>();

export function onModelsRefreshed(fn: (out: ModelsOut) => void): () => void {
  modelRefreshListeners.add(fn);
  return () => { modelRefreshListeners.delete(fn); };
}

export function broadcastModelsRefreshed(out: ModelsOut): void {
  for (const fn of [...modelRefreshListeners]) fn(out);
}
