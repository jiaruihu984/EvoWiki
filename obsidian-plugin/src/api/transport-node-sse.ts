import * as http from "node:http";
import * as https from "node:https";
import type { StreamTransport } from "./client";
import { AbortedError, OfflineError } from "./errors";

/** The server sends `: ping` after 15 s without an event (service/sse.py): this long with no byte means the link is gone. */
export const STREAM_IDLE_MS = 60_000;

/**
 * SSE over Node http (Electron main-world Node; the reason the plugin is desktop-only). A stream that goes silent for
 * STREAM_IDLE_MS (a half-open connection after sleep or a network change) fails as offline instead of hanging.
 */
export const nodeStreamTransport: StreamTransport = {
  stream(req, onChunk) {
    return new Promise((resolve, reject) => {
      const signal = req.signal;
      const fail = (e: unknown) => reject(signal?.aborted ? new AbortedError() : new OfflineError(e));
      if (signal?.aborted) { reject(new AbortedError()); return; }
      const url = new URL(req.url);
      const mod = url.protocol === "https:" ? https : http;
      let idle: ReturnType<typeof setTimeout> | null = null;
      const arm = (): void => {
        if (idle !== null) clearTimeout(idle);
        idle = setTimeout(() => r.destroy(new Error("stream stalled")), STREAM_IDLE_MS);
      };
      const r = mod.request(url, { method: req.method, headers: { ...req.headers, Accept: "text/event-stream" } }, (res) => {
        res.setEncoding("utf8"); // decodes multi-byte characters split across chunks
        const status = res.statusCode ?? 0;
        const ok = status >= 200 && status < 300;
        let errText = "";
        let ended = false;
        res.on("data", (c: string) => { arm(); if (ok) onChunk(c); else errText += c; });
        res.on("end", () => { ended = true; resolve({ status, text: errText }); });
        res.on("error", fail);
        res.on("close", () => { if (!ended) fail(new Error("stream closed early")); });
      });
      const onAbort = () => r.destroy();
      r.on("error", fail);
      r.on("close", () => { if (idle !== null) clearTimeout(idle); signal?.removeEventListener("abort", onAbort); });
      signal?.addEventListener("abort", onAbort, { once: true });
      if (req.body !== undefined) r.write(req.body);
      r.end();
      arm();
    });
  },
};
