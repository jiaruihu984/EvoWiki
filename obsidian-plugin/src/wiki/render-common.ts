/** Small helpers shared by the render-*.ts files. No UI copy here. */
import { h } from "../ui/dom";
import { btn, el } from "../ui/ew";
import { setStatus } from "../ui/settings-rows";
import { WIKI_COPY } from "./copy";
import type { Load, WikiState } from "./state";

/** A, B, C… for option labels. */
export const letter = (i: number): string => String.fromCharCode(65 + i);

/**
 * The one offline line (offline only, else null): `.ew-muted` 未连接到服务器 + `.ew-btn.ew-link` 重试. The sidebar shows
 * it at its very top for all three tabs (wiki-renderer.ts); the 知识图谱 page shows the same line. 重试 reloads everything.
 */
export function offlineBanner(offline: boolean, retry: () => void, install?: () => string): HTMLDivElement | null {
  if (!offline) return null;
  const d = el("div", "muted");
  d.dataset.role = "offline";
  d.setAttribute("role", "status");
  const b = btn(() => (WIKI_COPY.retry), "link", retry);
  b.dataset.action = "retry-connection";
  d.append(el("span", "", () => (WIKI_COPY.notConnected)), " ", b);
  if (install) {
    // Installed from the community directory without the local service: where to get it.
    const a = el("a", "external-link", () => (WIKI_COPY.installService));
    a.dataset.action = "install-service";
    a.href = install();
    a.target = "_blank";
    a.rel = "noopener";
    d.append(" · ", a);
  }
  return d;
}

/**
 * A section's read failed: offline nothing (the sidebar's one 未连接到服务器 banner says it, and 重试 there reloads
 * everything); otherwise the one short 「未能读取，请重试」 line (`.ew-muted` + `.ew-btn.ew-link`). `action`: the 重试
 * button's data-action.
 */
export function failLine(s: WikiState, role: string, retry: () => void, action = "retry", disabled = false): HTMLDivElement | null {
  if (s.conn === "offline") return null;
  return readFailureLine(s, role, retry, action, disabled);
}

function readFailureLine(s: WikiState, role: string, retry: () => void, action = "retry", disabled = false): HTMLDivElement {
  const d = el("div", "muted");
  d.dataset.role = role;
  const b = btn(() => (WIKI_COPY.retry), "link", retry);
  b.dataset.action = action;
  b.disabled = disabled;
  if (s.conn === "offline") d.append(el("span", "", () => WIKI_COPY.notConnected), " ");
  else if (!s.configured) d.append(el("span", "", () => WIKI_COPY.needsSettings), " ");
  else d.append(el("span", "", () => WIKI_COPY.readFailedShort));
  d.append(b);
  return d;
}

/** Show this section's loading or retry line. Previously loaded values stay visible when the connection drops. */
export function settingReady<T>(box: HTMLElement, s: WikiState, data: Load<T>, role: string, retry: () => void,
  action = "retry"): data is { kind: "ready"; value: T } {
  if (data.kind === "loading" || data.kind === "idle") {
    box.append(el("div", "muted", () => WIKI_COPY.loading));
    return false;
  }
  if (s.conn === "offline" || data.kind === "error") box.append(readFailureLine(s, role, retry, action));
  return data.kind === "ready";
}

/** Language, review limit and page limit read their values from the same catalog. */
export function setCatalogStatus(line: HTMLElement, s: WikiState, text: string, retry: () => void): void {
  const catalog = s.catalog;
  if (!s.configured || catalog.kind === "idle" || catalog.kind === "loading") { setStatus(line, text); return; }
  const reason = s.conn === "offline" ? WIKI_COPY.notConnected : catalog.kind === "error" ? catalog.message : null;
  setStatus(line, reason ?? text);
  if (reason !== null) line.append(" ", btn(() => WIKI_COPY.retry, "link", retry));
}

export function errorLine(text: string | null): HTMLElement | null {
  return text === null ? null : h("div", { class: "evowiki-wiki-error" }, text);
}

export function chip(text: string, cls = ""): HTMLElement {
  return h("span", { class: cls ? `evowiki-wiki-chip ${cls}` : "evowiki-wiki-chip" }, text);
}
