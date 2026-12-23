import { OfflineError } from "./api/errors";

export type ConnState = "unknown" | "online" | "offline";
/** Automatic re-pings after going offline; the last interval goes on until the server answers (a local server: a ping
 * costs nothing, and a restarted backend is picked up within half a minute). */
export const BACKOFF_MS = [2_000, 5_000, 15_000, 30_000] as const;
export interface Timers { set(fn: () => void, ms: number): unknown; clear(handle: unknown): void }
const windowTimers: Timers = { set: (fn, ms) => window.setTimeout(fn, ms), clear: (h) => window.clearTimeout(h as number) };

/** What GET /health says about the build it runs (contract C1). Hand-written: not in the generated types yet. */
interface ServerBuild { protocol_version?: number; code_version?: string }

export class ConnectionMonitor {
  private _state: ConnState = "unknown";
  private attempt = 0;
  private handle: unknown = null;
  private stopped = false;
  private readonly listeners = new Set<(s: ConnState) => void>();
  /** The build the server reported first; a later answer that differs means the service was replaced under this window. */
  private build: ServerBuild | null = null;
  private _stale = false;
  private readonly staleListeners = new Set<() => void>();

  constructor(private readonly ping: () => Promise<void | ServerBuild>, private readonly timers: Timers = windowTimers) {}

  get state(): ConnState { return this._state; }
  onChange(fn: (s: ConnState) => void): () => void { this.listeners.add(fn); return () => this.listeners.delete(fn); }

  /**
   * Wraps any server call: unreachable → offline (rethrown); any HTTP answer → online. A call that only timed out is
   * one slow request, not a lost server: a ping decides.
   */
  async track<T>(p: Promise<T>): Promise<T> {
    try { const v = await p; this.online(); return v; } catch (e) {
      if (e instanceof OfflineError) { if (e.timedOut) void this.probe(); else this.offline(); }
      else if (!(e instanceof Error && e.name === "AbortedError")) this.online();
      throw e;
    }
  }

  /** Whether the service now runs another build than the one this plugin window met first (a reload is needed). */
  get stale(): boolean { return this._stale; }
  onStale(fn: () => void): () => void { this.staleListeners.add(fn); return () => this.staleListeners.delete(fn); }
  /** A health answer: the first one is remembered; a changed protocol_version / code_version marks the window stale (once). */
  sawBuild(b: ServerBuild | void): void {
    if (!b || (b.protocol_version === undefined && b.code_version === undefined)) return;
    if (this.build === null) { this.build = b; return; }
    if (this._stale) return;
    if ((b.protocol_version ?? this.build.protocol_version) !== this.build.protocol_version
      || (b.code_version ?? this.build.code_version) !== this.build.code_version) {
      this._stale = true;
      for (const fn of [...this.staleListeners]) fn();
    }
  }

  async retryNow(): Promise<void> { this.cancel(); this.attempt = 0; await this.probe(); }
  stop(): void { this.stopped = true; this.cancel(); }

  private online(): void { this.cancel(); this.attempt = 0; this.set("online"); }
  private offline(): void { this.set("offline"); this.schedule(); }
  private set(s: ConnState): void { if (s === this._state) return; this._state = s; for (const l of this.listeners) l(s); }
  private cancel(): void { if (this.handle !== null) { this.timers.clear(this.handle); this.handle = null; } }
  private schedule(): void {
    if (this.stopped || this.handle !== null) return;
    const ms = BACKOFF_MS[Math.min(this.attempt++, BACKOFF_MS.length - 1)]!;
    this.handle = this.timers.set(() => { this.handle = null; void this.probe(); }, ms);
  }
  private async probe(): Promise<void> {
    if (this.stopped) return;
    try { this.sawBuild(await this.ping()); this.online(); } catch (e) { if (e instanceof OfflineError) this.offline(); else this.online(); }
  }
}
