/**
 * The writes watcher polls GET /wiki/writes and the note change feed on one clock, independent of which
 * panel or tab is open. It makes the wiki files follow the Bot's (and the assistant's) page writes:
 *
 * - a page enters planning -> its file appears (frontmatter `evowiki-status: writing`) and the file tree shows 「正在写」;
 * - while it is planning / writing the watcher follows GET /wiki/pages/{id}/run/stream (a replay + follow that starts,
 *   consumes and opens nothing) and writes each section into the file as it lands, like the foreground stream;
 * - it is over (the stream said done / error, or the write left the live list, whichever comes first, once) -> one
 *   normal, non-partial sync of the page (`host.ended`, a read with no side effects); a read that failed is tried again
 *   on the next tick. Ends never block a tick. The watcher never writes a file the user's own stream writes.
 *
 * The poll runs every POLL_MS while something is live and every IDLE_MS otherwise (`kick()` brings the next one forward
 * after an action that may have started a write). File synchronization continues while the app is hidden and stops with `stop()`.
 * The same snapshot feeds 参数's rows (`snapshot()`), so nothing polls twice. Pages the user's own foreground stream is
 * writing are left to that stream.
 *
 * It is also the one clock of every panel that shows a page's write (the chat's cards, a goal run's writing card, 个性化's
 * rows): each `track()`s with the time it next wants a read and reads right after the watcher's, from that snapshot or,
 * for a page not in it, from its own lookup. Without a watcher (the demo) a `WritesClock` ticks the trackers alone.
 */
import type { PageChangesOut, WriteOut } from "./schema";
import type { WikiApi } from "./api";
import { streamSections } from "./stream-outline";
import type { FileOut, PageOut, SectionOut, WriteEvent } from "./schema";

export const POLL_MS = 1100;
export const IDLE_MS = 10_000;
/** A watcher read this young is used as it is by the panels that show write status (the watcher polls every POLL_MS). */
const SHARED_FRESH_MS = 2500;

/** A read of GET /wiki/writes (no ids: the live writes) and when it was made. */
export interface WritesSnapshot { at: number; writes: readonly WriteOut[] }

/**
 * The writes of `ids` from the watcher's last read, when it is fresh and every page asked for is in it; otherwise null and
 * the caller asks GET /wiki/writes?ids itself (a page that left the live list gets its final state from the server).
 */
export function sharedWritesFor(snap: WritesSnapshot | null, ids: readonly string[], now: number = Date.now()): WriteOut[] | null {
  if (snap === null || now - snap.at >= SHARED_FRESH_MS || !ids.every((id) => snap.writes.some((x) => x.page_id === id))) return null;
  return snap.writes.filter((x) => ids.includes(x.page_id));
}

const LIVE = new Set(["queued", "planning", "writing"]);
/** The kinds whose run stream is the organize events (a section rewrite has its own events and no file to create). */
const ORGANIZE_KINDS = new Set(["organize", "prefetch"]);

export interface ChangeCursor {
  load(): number | undefined;
  save(seq: number): Promise<void>;
  /** The pages that had a note in this vault, kept with the cursor across restarts. */
  hadNote?(): ReadonlySet<string>;
  /** These pages have a note now (remembered with the cursor). */
  noteSeen?(ids: Iterable<string>): void;
}

export interface NoteChanges extends ChangeCursor {
  changesSince(since: number): Promise<PageChangesOut>;
  known(): Promise<string[]>;
  dirty: Set<string>;
}

export interface WatcherHost {
  changes?: NoteChanges & { sync(id: string, valid: () => boolean): Promise<boolean> };
  wikiChanged?(): void;
  api: Pick<WikiApi, "writes" | "getPage" | "runStream">;
  /** Conn-tracked, like WikiController.call. */
  call<T>(f: () => Promise<T>): Promise<T>;
  /** Configured, online-able and not disposed: false = nothing is asked. */
  active(): boolean;
  /** The user's own organize stream is writing this page right now: the watcher leaves it alone. */
  foreground(pageId: string): boolean;
  /**
   * How that stream ended (true = done: the file holds the landed page; false = stopped or failed while the server's run may
   * go on). The watcher takes a page back when it is false.
   */
  foregroundDone?(pageId: string): boolean;
  /** The page as streamed so far: the note gets it (partial sync, status writing, tree mark). */
  streamed(pageId: string, page: PageOut, valid: () => boolean): void;
  /** The write is over: sync the landed page (non-partial). False = the read failed (tried again next tick). */
  ended(pageId: string, valid: () => boolean): Promise<boolean>;
  /** The first live set after start: files left `writing` by an earlier session whose page is not live are cleared. */
  started?(live: ReadonlySet<string>, valid: (pageId: string) => boolean): void | Promise<boolean>;
  /** The user's own stream took over this page: its queued background partial syncs are dropped. */
  drop?(pageId: string): void;
  /** The watcher has used how the foreground stream on this page ended (or the page left the live list): forget it. */
  forgetForeground?(pageId: string): void;
}

interface Follow { ac: AbortController }

export function skeleton(f: FileOut): PageOut {
  return {
    page_id: f.page_id, next_step: null, write: null, title: f.title, folder: f.folder, parent_name: f.parent_name, trashed: f.trashed, goal: "",
    organized: true, source: null, profile: "", assumed: [], sections: [], diff: null, unresolved_conflicts: [],
    conflicts: [], budget_exceeded: false, collapsed: false, can_shelve: false, written_for: "", goal_notes: [], shelf_line: "", done: false, llm_calls: 0, writer: null,
    feedback: null, hand_edit: null, rewriting: false, source_changed: [], sources: [], page_version: "",
  };
}

/**
 * A panel that shows page writes. `due`: when it next wants a read (a `Date.now()` time; null: nothing now, e.g. while its
 * last read runs). `poll`: called once it is due, right after the watcher's read (`snap`: that read; null without one).
 * After a read, or whenever what it shows changes, it calls the feed's `wake()`.
 */
export interface WritesTracker {
  due(): number | null;
  poll(snap: WritesSnapshot | null): void;
}

/** Where a panel tracks page writes. */
export interface WritesFeed {
  /** Adds the tracker (and starts the clock); returns the remover. */
  track(t: WritesTracker): () => void;
  /** A tracker's due time changed: the next tick is brought forward when needed. */
  wake(): void;
}

/** The trackers' clock: ticks at the earliest due time; the watcher adds its own read of the live writes to each tick. */
export class WritesClock implements WritesFeed {
  private timer: number | null = null;
  private timerAt = 0;
  protected stopped = true;
  private ticking = false;
  private again = false;
  private readonly trackers = new Set<WritesTracker>();

  constructor(protected readonly now: () => number = () => Date.now()) {}

  start(): void {
    if (!this.stopped) return;
    this.stopped = false;
    this.schedule(0);
  }

  stop(): void {
    this.stopped = true;
    if (this.timer !== null) { window.clearTimeout(this.timer); this.timer = null; }
  }

  /** An action that may have started a write (approve, confirm, 看不懂, a path edit...): look now. */
  kick(): void {
    if (this.stopped) return;
    if (this.ticking) { this.again = true; return; }
    this.schedule(0);
  }

  track(t: WritesTracker): () => void {
    this.trackers.add(t);
    this.start();
    this.wake();
    return () => { this.trackers.delete(t); };
  }

  wake(): void {
    if (this.stopped || this.ticking) return;
    const due = this.earliestDue();
    if (due === null) return;
    const ms = Math.max(0, due - this.now());
    if (this.timer === null || this.timerAt > this.now() + ms) this.schedule(ms);
  }

  /** The last read of GET /wiki/writes (the live writes); none for the clock alone. */
  snapshot(): WritesSnapshot | null { return null; }

  /** The tick's own work before the trackers read; resolves to when the next one is due (ms), null = only for trackers. */
  protected beat(): Promise<number | null> { return Promise.resolve(null); }

  private earliestDue(): number | null {
    let due: number | null = null;
    for (const t of this.trackers) { const d = t.due(); if (d !== null && (due === null || d < due)) due = d; }
    return due;
  }

  protected schedule(ms: number): void {
    if (this.stopped) return;
    if (this.timer !== null) window.clearTimeout(this.timer);
    this.timerAt = this.now() + ms;
    this.timer = window.setTimeout(() => { this.timer = null; void this.tick(); }, ms);
  }

  /** When the tick's own work comes again after it threw (ms; null: only for trackers). */
  protected afterThrow(): number | null { return null; }

  private async tick(): Promise<void> {
    if (this.stopped || this.ticking) return;
    this.ticking = true;
    let next = this.afterThrow();
    try {
      next = await this.beat();
    } finally {
      // the trackers read on every tick, also one whose own read threw (else a due tracker would bring it back at once)
      const now = this.now();
      for (const t of [...this.trackers]) {
        const d = t.due();
        if (d === null || d > now) continue;
        try { t.poll(this.snapshot()); } catch (e) { console.warn("EvoWiki: a writes tracker failed", e); }
      }
      this.ticking = false;
      if (this.again) { this.again = false; next = 0; }
      const due = this.earliestDue();
      const forTrackers = due === null ? null : Math.max(0, due - this.now());
      const ms = next === null ? forTrackers : forTrackers === null ? next : Math.min(next, forTrackers);
      if (ms !== null) this.schedule(ms);
    }
  }
}

/**
 * The plugin's own trackers (the chat's) across wiki controllers, which come and go: they follow the current controller's
 * clock (`use`), else a clock of their own, so nothing builds a wiki controller just to follow a card's page.
 */
export class WritesRelay implements WritesFeed {
  private readonly offs = new Map<WritesTracker, () => void>();
  private readonly own = new WritesClock();
  private feed: WritesFeed = this.own;

  use(feed: WritesFeed | null): void {
    const next = feed ?? this.own;
    if (next === this.feed) return;
    this.feed = next;
    for (const [t, off] of this.offs) { off(); this.offs.set(t, next.track(t)); }
  }

  track(t: WritesTracker): () => void {
    this.offs.get(t)?.();
    this.offs.set(t, this.feed.track(t));
    return () => { this.offs.get(t)?.(); this.offs.delete(t); };
  }

  wake(): void { this.feed.wake(); }

  dispose(): void { this.own.stop(); }
}

export class WritesWatcher extends WritesClock {
  private snap: { at: number; writes: WriteOut[] } | null = null;
  private live = new Map<string, WriteOut>();
  private readonly follows = new Map<string, Follow>();
  /** Writes whose end sync is due, and those being synced right now (a tick does not wait for them). */
  private readonly pendingEnd = new Set<string>();
  private readonly ending = new Set<string>();
  /** Pages the watcher followed in their current write (only these get an end sync). */
  private readonly followed = new Set<string>();
  /** Pages whose end was dispatched or whose stream said done / error: not followed or ended again while still live. */
  private readonly finished = new Set<string>();
  /** Pages whose file got its first (skeleton) write in this write: a re-follow does not write it again. */
  private readonly created = new Set<string>();
  /** Live pages the user's own stream wrote (or writes): left alone until their write leaves the live list. */
  private readonly skipped = new Set<string>();
  private readonly identities = new Map<string, { runId: string }>();
  private generation = 0;
  private first = true;
  private recovering: Promise<void> | null = null;
  private readingChanges = false;
  /** The graph can follow a new sequence while this batch's note-file sync is still pending. */
  private seenSeq: number | undefined;
  /** Every page this session saw a note for: told apart from a page the server created since. */
  private readonly everKnown = new Set<string>();
  private readonly subs = new Set<() => void>();

  constructor(private readonly host: WatcherHost, now: () => number = () => Date.now()) { super(now); }

  override stop(): void {
    super.stop();
    this.generation++;
    this.identities.clear();
    for (const f of this.follows.values()) f.ac.abort();
    this.follows.clear();
  }

  /** The last read of GET /wiki/writes (the live writes) and when it was read; null before the first. */
  override snapshot(): WritesSnapshot | null { return this.snap; }

  /** Called after every read of GET /wiki/writes (the 知识图谱 rows paint their status from the same snapshot). */
  subscribe(fn: () => void): () => void {
    this.subs.add(fn);
    return () => { this.subs.delete(fn); };
  }

  /** One read of the live writes: the files follow it; resolves to when the next read is due (ms). */
  protected override afterThrow(): number { return IDLE_MS; }

  protected override async beat(): Promise<number> {
    if (!this.host.active()) return POLL_MS;
    const generation = this.generation;
    let out: WriteOut[];
    try { out = await this.host.call(() => this.host.api.writes()); } catch (e) {
      console.warn("EvoWiki: could not read the page writes", e);
      return IDLE_MS;
    }
    if (this.stopped || generation !== this.generation) return IDLE_MS;
    {
      const cur = new Map(out.filter((w) => LIVE.has(w.state)).map((w) => [w.page_id, w] as const));
      this.snap = { at: this.now(), writes: out };
      for (const fn of [...this.subs]) {
        try { fn(); } catch (e) { console.warn("EvoWiki: a writes subscriber failed", e); }
      }
      for (const [id, w] of cur) {
        if (w.run_id === null) throw new Error("Live page write has no run identity");
        if (!this.identities.has(id) || this.identities.get(id)!.runId !== w.run_id) {
          this.follows.get(id)?.ac.abort();
          this.follows.delete(id);
          this.pendingEnd.delete(id); this.ending.delete(id);
          this.followed.delete(id); this.finished.delete(id);
          this.created.delete(id); this.skipped.delete(id);
          this.host.drop?.(id);
          if (this.identities.has(id)) this.host.forgetForeground?.(id);
          this.identities.set(id, { runId: w.run_id });
        }
      }
      for (const id of this.live.keys()) if (!cur.has(id)) this.left(id);
      this.live = cur;
      // The server can finish before a disconnected foreground stream releases ownership. Keep its end pending
      // until the stream's outcome is known instead of forgetting the page when it first leaves the live list.
      for (const id of this.skipped) if (!cur.has(id) && !this.host.foreground(id)) this.left(id);
      if (this.first && this.recovering === null) {
        const valid = (id: string): boolean => !this.stopped && this.generation === generation && !this.live.has(id) && !this.host.foreground(id);
        this.recovering = Promise.resolve().then(async () => this.host.started?.(new Set(cur.keys()), valid))
          .then((ok) => { if (this.generation !== generation) return; if (ok !== false) this.first = false; else this.schedule(POLL_MS); },
            (e: unknown) => { console.warn("EvoWiki: could not recover unfinished file syncs", e); this.schedule(POLL_MS); })
          .finally(() => { this.recovering = null; });
      }
      for (const [id, w] of cur) {
        // 停止 or a failed foreground stream while the server's run goes on: the watcher takes the page back
        if (this.skipped.has(id) && !this.host.foreground(id) && this.host.foregroundDone?.(id) === false) {
          this.skipped.delete(id);
          this.host.forgetForeground?.(id);
        }
        if (this.host.foreground(id)) this.takenOver(id);
        else if ((w.state === "planning" || w.state === "writing") && ORGANIZE_KINDS.has(w.kind ?? "organize") && !this.follows.has(id)
          && !this.finished.has(id) && !this.skipped.has(id)) void this.follow(id);
      }
      this.runEnds();
      // A busy foreground action can delay a note read. Keep following live streams meanwhile.
      if (this.host.changes && !this.readingChanges) {
        this.readingChanges = true;
        void this.syncChanges(this.host.changes, generation)
          .catch((e: unknown) => console.warn("EvoWiki: could not sync changed pages", e))
          .finally(() => { this.readingChanges = false; });
      }
      return cur.size > 0 || this.skipped.size > 0 || this.pendingEnd.size > 0 || this.ending.size > 0 ? POLL_MS : IDLE_MS;
    }
  }

  private async syncChanges(feed: NonNullable<WatcherHost["changes"]>, generation: number): Promise<void> {
    const active = (): boolean => !this.stopped && generation === this.generation && this.host.active();
    const since = feed.load();
    const batch = await this.host.call(() => feed.changesSince(since ?? 0));
    if (!active()) return;
    const previous = this.seenSeq ?? since ?? 0;
    this.seenSeq = batch.seq;
    if (batch.seq !== previous) this.host.wikiChanged?.();
    // Recovery may remove an empty, half-written note. Let it finish before listing or syncing its file.
    if (this.recovering) await this.recovering;
    if (!active()) return;
    const full = since === undefined || batch.truncated;
    if (full || batch.pages.length || feed.dirty.size) {
      const known = new Set(await feed.known());
      // A changed page with no note: one that never had a note here was created on the server (its note must be
      // written); one whose note was here and is gone was deleted by the user (not written back). "Here" outlives the
      // session: the pages that had a note are kept with the cursor, so a restart does not bring a deleted note back.
      const had = feed.hadNote?.();
      const fresh = new Set<string>();
      if (since !== undefined) for (const id of batch.pages) if (!known.has(id) && !this.everKnown.has(id) && had?.has(id) !== true) fresh.add(id);
      for (const id of known) this.everKnown.add(id);
      feed.noteSeen?.(known);
      for (const id of feed.dirty) if (!known.has(id)) feed.dirty.delete(id);
      const ids = full ? new Set([...known, ...fresh]) : new Set([...batch.pages, ...feed.dirty]);
      let ok = true;
      for (const id of ids) {
        if (!active()) return;
        const owned = (): boolean => this.follows.has(id) || this.host.foreground(id);
        if (!known.has(id) && !fresh.has(id)) continue;
        // a page being written (followed / foreground) is left alone, but the cursor must not pass it: its end sync may not have landed
        if (owned()) { if (!full) ok = false; continue; }
        // An end read already underway might predate this event. Retry after it settles.
        if (this.pendingEnd.has(id)) { ok = false; continue; }
        const run = this.identities.get(id);
        const valid = (): boolean => active() && !owned() && this.identities.get(id) === run;
        if (!(await feed.sync(id, valid)) || !valid()) ok = false;
      }
      if (!ok) return;
    }
    if (active() && since !== batch.seq) await feed.save(batch.seq);
  }

  /** The write left the live list: a followed one gets its end sync once (unless the stream's done already got it). */
  private left(id: string): void {
    const f = this.follows.get(id);
    if (f !== undefined) { f.ac.abort(); this.follows.delete(id); }
    // a foreground stream that did not finish the page leaves its file to the watcher's end sync
    const abandoned = this.skipped.has(id) && !this.host.foreground(id) && this.host.foregroundDone?.(id) === false;
    if ((this.followed.has(id) && !this.finished.has(id) && !this.skipped.has(id)) || abandoned) this.pendingEnd.add(id);
    this.followed.delete(id);
    this.created.delete(id);
    if (!this.host.foreground(id)) { this.skipped.delete(id); this.host.forgetForeground?.(id); }
    // `finished` goes with the page once nothing about its end is outstanding
    if (!this.pendingEnd.has(id) && !this.ending.has(id)) this.finished.delete(id);
  }

  /** The user's own stream writes this page: the follow stops, its queued syncs go, and nothing of the watcher's touches the file. */
  private takenOver(id: string): void {
    this.skipped.add(id);
    const f = this.follows.get(id);
    if (f !== undefined) { f.ac.abort(); this.follows.delete(id); }
    this.pendingEnd.delete(id);
    this.followed.delete(id);
    this.host.drop?.(id);
  }

  /** Starts the end sync of every page due (not waited for: a busy foreground write must not stall the poll). */
  private runEnds(): void {
    for (const id of [...this.pendingEnd]) {
      if (this.ending.has(id)) continue;
      this.ending.add(id);
      const identity = this.identities.get(id);
      const valid = (): boolean => !this.stopped && this.identities.get(id) === identity && !this.host.foreground(id);
      void this.host.ended(id, valid).then((ok) => ok, (e: unknown) => { console.warn("EvoWiki: could not finish a page's file", e); return false; })
        .then((ok) => {
          if (this.identities.get(id) !== identity) return;
          this.ending.delete(id);
          if (!valid()) return;
          if (!ok) return;                                   // a failed read stays pending: the next tick tries again
          this.pendingEnd.delete(id);
          if (this.live.has(id)) this.finished.add(id); else this.finished.delete(id);
        });
    }
  }

  /** Follows the page's run stream and writes the sections into the file as they land. */
  private async follow(pageId: string): Promise<void> {
    // Registered before anything is awaited: a slow read cannot start a second follow.
    const identity = this.identities.get(pageId)!;
    const ac = new AbortController();
    let finished = false;
    const valid = (): boolean => !this.stopped && !ac.signal.aborted && !finished && this.identities.get(pageId) === identity && !this.finished.has(pageId) && !this.host.foreground(pageId);
    const f: Follow = { ac };
    this.follows.set(pageId, f);
    this.followed.add(pageId);
    const drop = (): void => { if (this.follows.get(pageId) === f) this.follows.delete(pageId); };
    // An early failure: the next tick tries again. Only this follow's own flag is cleared (a stale, aborted follow must not
    // clear a newer one's), and only while nothing was streamed in this write: a partly streamed file keeps its end sync.
    const quit = (): void => {
      const mine = this.follows.get(pageId) === f;
      drop();
      if (mine && !this.created.has(pageId)) this.followed.delete(pageId);
    };
    let page: PageOut;
    try { page = await this.host.call(() => this.host.api.getPage(pageId)); } catch (e) {
      console.warn("EvoWiki: could not read the page being written", e);
      quit();
      return;
    }
    if (!valid() || !this.live.has(pageId)) {
      quit();
      return;
    }
    if (page.write?.state === "failed" || page.write?.state === "stopped") {
      drop();
      this.finished.add(pageId);
      this.pendingEnd.add(pageId);
      this.kick();
      return;
    }
    // The read-only GET contains a first write's committed draft. Replay must catch up before
    // replacing it, including when the stream reconnects in the middle of the same write.
    const isFirstWrite = !page.organized || page.write?.draft === true;
    const pending = new Set(page.write?.draft ? page.sections.filter((s) => s.role !== "check" && (s.body || s.cue || s.note_body)).map((s) => s.id) : []);
    if (!this.created.has(pageId) || pending.size > 0) {
      this.created.add(pageId);
      this.host.streamed(pageId, isFirstWrite ? shown(page, pending, false) : page, valid);
    }
    const state = { streaming: new Map<string, { cue: string; body: string; heading: string | null }>(), written: new Set<string>() };
    const on = (e: WriteEvent): void => {
      if (ac.signal.aborted || this.identities.get(pageId) !== identity || this.stopped) return;
      if (this.host.foreground(pageId)) { this.takenOver(pageId); return; }
      switch (e.event) {
        case "outline": {
          const d = e.data;
          page = { ...page, organized: true, sections: streamSections(page, d.sections, isFirstWrite), profile: d.profile, assumed: d.assumed, source: d.source };
          state.streaming.clear();
          state.written.clear();
          if (pending.size === 0) this.host.streamed(pageId, shown(page, state.written, !isFirstWrite), valid);
          return;
        }
        case "section_added": {
          const rest = page.sections.filter((x) => x.id !== e.data.section.id);
          const after = e.data.after;
          const found = after === null ? 0 : rest.findIndex((x) => x.id === after) + 1;
          const i = after !== null && found === 0 ? rest.length : found;
          page = { ...page, sections: [...rest.slice(0, i), e.data.section, ...rest.slice(i)] };
          return;
        }
        case "section_delta":
          state.streaming.set(e.data.section_id, { cue: e.data.cue, body: e.data.body, heading: e.data.heading ?? null });
          return;
        case "section_done": {
          const sid = e.data.section_id;
          const st = state.streaming.get(sid);
          page = { ...page, sections: page.sections.map((x): SectionOut => (x.id !== sid ? x : {
            ...x, ...(st ? { cue: st.cue, body: st.body, ...(st.heading !== null ? { heading: st.heading } : {}) } : {}),
            ...(e.data.cached ? { changed: "cached" as const } : {}),
          })) };
          state.streaming.delete(sid);
          state.written.add(sid);
          pending.delete(sid);
          if (pending.size === 0) this.host.streamed(pageId, shown(page, state.written, !isFirstWrite), valid);
          return;
        }
        case "done":
        case "error":
          finished = true;
          return;
        default:
          return;
      }
    };
    try {
      await this.host.call(() => this.host.api.runStream(pageId, identity.runId, on, { signal: ac.signal }));
    } catch (e) {
      if (ac.signal.aborted) return;
      // 404: the run is over already (or the page has none); the end-of-write sync below decides what the file is.
      if (!(typeof e === "object" && e !== null && (e as { status?: number }).status === 404)) {
        console.warn("EvoWiki: could not follow a page write", e);
        drop();
        return;                                                            // still live: the next tick follows again
      }
      finished = true;
    }
    drop();
    if (ac.signal.aborted || this.identities.get(pageId) !== identity || this.stopped) return;
    if (finished && !this.finished.has(pageId)) { this.finished.add(pageId); this.pendingEnd.add(pageId); this.kick(); }
  }
}

/** The page as the foreground stream shows the note: the sections written so far plus the check sections, in page order. */
function shown(page: PageOut, written: ReadonlySet<string>, includeChecks: boolean): PageOut {
  return { ...page, sections: page.sections.filter((x) => x.role === "check" ? includeChecks : written.has(x.id)) };
}
