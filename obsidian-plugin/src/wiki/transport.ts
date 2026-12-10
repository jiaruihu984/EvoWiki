import { requestUrl } from "obsidian";
import { OfflineError } from "../api/errors";
import { SLOW_READ_TIMEOUT_MS, type WikiHttp, type WikiHttpRequest } from "./api";

const READ_TIMEOUT_MS = 20_000;

/**
 * How long the caller waits (null: no limit): the request's own `timeoutMs`, else 20 s for a read and no limit for a
 * write. A write that took longer than expected may still land, so failing it early would invite a duplicate write.
 */
function timeoutMs(req: WikiHttpRequest): number | null {
  if (req.timeoutMs !== undefined) return req.timeoutMs;
  if (req.method !== "GET") return null;
  return req.binary ? SLOW_READ_TIMEOUT_MS : READ_TIMEOUT_MS;
}

/**
 * The plugin's one HTTP transport (the account, wiki, assistant, 用量 and goal clients all use it; streams go through
 * nodeStreamTransport). requestUrl runs outside the renderer's CORS checks (the service has no CORS middleware). Any
 * method, a string or ArrayBuffer body with its content type (multipart upload), and the response bytes when the request
 * asks for them.
 */
export const obsidianWikiHttp: WikiHttp = {
  async request(req) {
    let timer: ReturnType<typeof setTimeout> | undefined;
    try {
      const ms = timeoutMs(req);
      const sent = requestUrl({ url: req.url, method: req.method, headers: req.headers, body: req.body,
        ...(req.contentType === undefined ? {} : { contentType: req.contentType }), throw: false });
      // requestUrl has no AbortSignal. Bound the caller's wait; only the winning result reaches the UI.
      const r = ms === null ? await sent : await Promise.race([sent, new Promise<never>((_, reject) => {
        timer = setTimeout(() => reject(new DOMException("Request timed out", "TimeoutError")), ms);
      })]);
      if (!req.binary) return { status: r.status, text: r.text };
      const ok = r.status >= 200 && r.status < 300;
      return ok ? { status: r.status, text: "", bytes: r.arrayBuffer } : { status: r.status, text: r.text };
    } catch (e) {
      throw new OfflineError(e);
    } finally {
      clearTimeout(timer);
    }
  },
};
