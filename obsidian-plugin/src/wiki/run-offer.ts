/**
 * 运行这个交互 and its reason: what stands in for a program whose source the server did not confirm. One press runs that
 * block, and that exact content runs by itself for the rest of the session (also offline, also after a note switch).
 */
import { createHash } from "node:crypto";
import { h } from "../ui/dom";
import { WIKI_COPY } from "./copy";
import { qTip } from "./q-tip";

/** How long a block waits for the server's answer before it offers to run: no longer than a local server takes. */
export const OFFER_AFTER_MS = 800;

/** Content hashes that run without asking this session: the server confirmed them, or the reader pressed 运行这个交互. */
const trusted = new Set<string>();
const hashOf = (text: string): string => createHash("sha256").update(text, "utf8").digest("hex");
export const isTrusted = (text: string): boolean => trusted.has(hashOf(text));
export const trust = (text: string): void => { trusted.add(hashOf(text)); };
/** Tests only. */
export function resetTrustForTests(): void { trusted.clear(); }

export const runOffer = (run: () => void): HTMLElement => h("div", { class: "ew evowiki-evoui-offer" }, h("button", { class: "ew-btn evowiki-evoui-run", onclick: run }, () => (WIKI_COPY.evouiRun)), qTip(() => (WIKI_COPY.evouiRunWhy), () => (WIKI_COPY.evouiRunWhyLabel)));
