/**
 * The read-and-hold pattern both graph stores share (GraphStore: the node graph; StarMapStore: 学点新的's map). Reading
 * happens only on `refresh()`; a newer read or action supersedes one still on its way (the ticket). A failed read keeps
 * what is shown (stale) or, with nothing shown, becomes the error state; subscribers hear every change.
 */
export interface LoadState {
  status: "idle" | "loading" | "ready" | "error";
  /** The last read failed but older data is still shown. */
  stale: boolean;
  offline: boolean;
}

export abstract class LoadStore<S extends LoadState> {
  protected _state: S;
  private readonly subs = new Set<() => void>();
  protected ticket = 0;
  protected disposed = false;
  protected constructor(private readonly initial: S, private readonly offlineNow: () => boolean) { this._state = initial; }

  get state(): S { return this._state; }

  subscribe(fn: () => void): () => void {
    this.subs.add(fn);
    return () => { this.subs.delete(fn); };
  }

  /** Whether `s` holds data that is shown (a failure then keeps it, stale). */
  protected abstract hasData(s: S): boolean;
  /** One read: the ready state it gives. */
  protected abstract read(): Promise<S>;

  async refresh(): Promise<void> {
    if (this.disposed) return;
    const mine = ++this.ticket;
    const prev = this._state;
    if (!this.hasData(prev)) this.set({ ...prev, status: "loading", stale: false, offline: false });
    try {
      const next = await this.read();
      if (this.disposed || mine !== this.ticket) return;
      this.set(next);
    } catch {
      if (this.disposed || mine !== this.ticket) return;
      const offline = this.offlineNow();
      if (this.hasData(prev)) this.set({ ...prev, status: "ready", stale: true, offline });
      else this.set({ ...this.initial, status: "error", offline });
    }
  }

  dispose(): void {
    this.disposed = true;
    this.subs.clear();
  }

  protected set(next: S): void {
    this._state = next;
    for (const fn of [...this.subs]) fn();
  }
}
