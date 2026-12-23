/**
 * 运行这个交互 and its reason: what stands in for a program whose source the server did not confirm. One press runs that
 * block, and that exact content runs by itself for the rest of the session (also offline, also after a note switch).
 */
import { createHash } from "node:crypto";
import { h } from "../ui/dom";
import { WIKI_COPY } from "./copy";
import { qTip } from "./q-tip";

/** How long a block waits for the server's answer before it offers to run: no longer than a local server takes. */
const OFFER_AFTER_MS = 800;

/** Content hashes that run without asking this session: the server confirmed them, or the reader pressed 运行这个交互. */
const trusted = new Set<string>();
const hashOf = (text: string): string => createHash("sha256").update(text, "utf8").digest("hex");
export const isTrusted = (text: string): boolean => trusted.has(hashOf(text));
export const trust = (text: string): void => { trusted.add(hashOf(text)); };
/** Tests only. */
export function resetTrustForTests(): void { trusted.clear(); }

export const runOffer = (run: () => void): HTMLElement => h("div", { class: "ew evowiki-evoui-offer" }, h("button", { class: "ew-btn evowiki-evoui-run", onclick: run }, () => (WIKI_COPY.evouiRun)), qTip(() => (WIKI_COPY.evouiRunWhy), () => (WIKI_COPY.evouiRunWhyLabel)));

/**
 * The shared gate of both sandboxed frames: asks the server whether it wrote exactly `text`; a confirmed one runs, anything
 * else (no answer, a failure, an unknown source) shows the offer. `live()` false = the mount moved on: nothing more happens.
 * The offer also shows after OFFER_AFTER_MS while the server is still asked (a server just started or gone answers in
 * seconds). Returns `run`, guarded so one press or answer runs it once.
 */
export function askThenRun(o: {
  text: string; isGenerated?: (text: string) => Promise<boolean>; what: string;
  live(): boolean; run(): void; offer(run: () => void): void;
}): void {
  let pressed = false;
  const run = (): void => { if (!pressed && o.live()) { pressed = true; trust(o.text); o.run(); } };
  const offer = window.setTimeout(() => { if (!pressed && o.live()) o.offer(run); }, OFFER_AFTER_MS);
  void (o.isGenerated?.(o.text) ?? Promise.resolve(false)).catch((e: unknown) => {
    console.warn(`EvoWiki: could not ask where ${o.what} came from`, e);
    return false;
  }).then((generated) => {
    window.clearTimeout(offer);
    if (!o.live() || pressed) return;
    if (generated) run();
    else o.offer(run);
  });
}
