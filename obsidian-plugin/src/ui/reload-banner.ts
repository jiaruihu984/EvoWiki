/**
 * A banner that stays until the window is reloaded (the shared notices go after a few seconds): the service was replaced
 * under the running plugin (connection.ts). One banner at most.
 */
import { tr } from "../i18n";
import { el } from "./ew";
import { noticeHost } from "./ew-notice";

let shown: HTMLElement | null = null;

export function showReloadBanner(reload: () => void = () => { activeWindow.location.reload(); }): HTMLElement {
  if (shown?.isConnected) return shown;
  const n = el("div", "notice ew-reload-banner");
  n.setAttribute("role", "alert");
  n.append(el("span", "", tr("conn.reloadBanner")));
  const b = el("button", "lk", tr("conn.reloadAction"));
  b.type = "button";
  b.onclick = reload;
  n.append(b);
  noticeHost().append(n);
  shown = n;
  return n;
}
